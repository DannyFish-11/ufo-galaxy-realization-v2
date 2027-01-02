"""
core.voice_loop — 语音闭环协调器
==================================
完整的语音交互闭环：
    麦克风 → ASR → Galaxy处理 → TTS → 播放

依赖:
    pip install faster-whisper edge-tts sounddevice numpy

使用方式::

    import asyncio
    from core.voice_loop import VoiceLoop

    # galaxy_client 是处理文本并返回响应的 Galaxy 客户端
    voice_loop = VoiceLoop(galaxy_client)
    await voice_loop.start()  # 开始监听麦克风
    # 用户说话 → 自动识别 → Galaxy处理 → 语音回复
    # ...
    await voice_loop.stop()   # 停止监听
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("Galaxy.VoiceLoop")


#: 实时语音断了先换回一问一答,隔这么久各再试一次能不能换回去。
_BACK_TO_REALTIME_S = (10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 600.0)


class VoiceLoop:
    """语音交互闭环协调器。

    完整的语音交互流程：
        1. 麦克风录音 (AudioCaptureService)
        2. ASR语音识别 (WhisperASR) → 文字
        3. Galaxy处理 → 文字响应
        4. TTS语音合成 (EdgeTTSEngine) → 音频
        5. 播放音频

    使用方式::

        voice_loop = VoiceLoop(galaxy_client)
        await voice_loop.start()  # 开始监听
        # 用户说话 → 自动识别 → Galaxy处理 → 语音回复
        await voice_loop.stop()
    """

    def __init__(
        self,
        galaxy_client: Any,
        model_size: Optional[str] = None,
        voice: str = "zh-CN-XiaoxiaoNeural",
        language: str = "zh",
        sample_rate: int = 16000,
        chunk_duration_ms: int = 100,
        speak_responses: bool = True,
    ) -> None:
        """初始化语音闭环。

        Args:
            galaxy_client: Galaxy 客户端实例，需要实现 ``process(text, source)`` 方法。
            model_size: Whisper 模型大小 (tiny/base/small/medium/large)。
            voice: TTS 声音 ID。
            language: ASR 语言代码 (默认 "zh" 中文)。
            sample_rate: 音频采样率 (Hz)。
            chunk_duration_ms: 音频块时长 (毫秒)。
            speak_responses: 是否由本回路自行 TTS 朗读回复。集成进 Galaxy 时设 False——
                朗读已由 handle_request 经 core.speech_output 集中处理，避免一句念两遍。
        """
        self.galaxy = galaxy_client
        self.model_size = model_size
        self.voice = voice
        self.language = language
        self.sample_rate = sample_rate
        self.chunk_duration_ms = chunk_duration_ms
        self.speak_responses = speak_responses

        self.asr: Optional[Any] = None
        self.tts: Optional[Any] = None
        self.capture: Optional[Any] = None
        self._running: bool = False
        self._voice_input_handler: Optional[Callable[[str], asyncio.Future]] = None
        # 语义回合合并(GPT-Live 借鉴):悬垂片段暂存,等下一片段并进同一回合。
        self._pending_text: str = ""
        self._turn_seq: int = 0
        # 委托模式:后台任务句柄(防 GC;stop 时取消)。
        self._bg_tasks: set = set()
        # 双工模式(未启用时为 None):一场实时对话,见 core.voice_duplex_dialog
        self._duplex: Optional[Any] = None
        self._ending: Optional[asyncio.Future] = None  # 实时对话自己结束后的善后
        self._duplex_loop: Optional[asyncio.AbstractEventLoop] = None
        self._home: Optional[asyncio.AbstractEventLoop] = None  # 起在哪个事件循环上
        self._rechoosing: Optional[asyncio.Lock] = None

    async def start(self) -> None:
        """启动语音闭环。

        初始化 ASR、TTS 和音频捕获服务，开始监听麦克风。
        """
        if self._running:
            logger.warning("VoiceLoop already running")
            return

        # Lazy imports to avoid hard dependencies at module load time
        try:
            from core.asr import WhisperASR  # noqa: F401 — 回合制要用,先确认装了
            from core.multimodal.audio_capture_service import (
                AudioCaptureConfig,
                AudioCaptureService,
            )
            from core.tts import EdgeTTSEngine  # noqa: F401
        except ImportError as exc:
            # 语音(麦克风)是可选功能；依赖缺失时明确记录错误并给出修复命令
            err_msg = str(exc)
            if "faster-whisper" in err_msg or "faster_whisper" in err_msg:
                logger.error("语音依赖缺失: faster-whisper 未安装. " "运行: pip install faster-whisper 后重启")
            elif "sounddevice" in err_msg:
                logger.error("语音依赖缺失: sounddevice 未安装. " "运行: pip install sounddevice 后重启")
            elif "edge-tts" in err_msg or "edge_tts" in err_msg:
                logger.error("语音依赖缺失: edge-tts 未安装. " "运行: pip install edge-tts 后重启")
            else:
                logger.error("语音依赖缺失: %s. 运行: pip install faster-whisper", exc)
            raise

        logger.info("Starting VoiceLoop...")

        # 回复要念出来：引擎在旁边的线程里先选好（import 一串库、探测算力），第一句话到时已经在手上
        from core.speech_output import warm_speech_engine

        warm_speech_engine()

        # 上次选的档位若由全模态模型自己听和说,先接上它的服务(没起来就在后台等,这里最多两秒)
        from core.native_modal import follow, resume_for_saved_tier

        await asyncio.to_thread(resume_for_saved_tier)
        self._home = asyncio.get_running_loop()
        follow(self._omni_changed)

        # 0. 双工优先:开关打开且会话建得起来 → 走持续上下行链路,不再初始化
        #    ASR/TTS(那是回合制的部件)。建不起来则如实退回回合制,原因已在
        #    open_duplex_session 里记过日志。
        if await self._try_start_duplex(AudioCaptureConfig, AudioCaptureService):
            return
        await self._start_turn_based()

    async def _start_turn_based(self) -> None:
        """回合制:听完一句 → 转写 → 处理 → 念出来。"""
        from core.asr import WhisperASR
        from core.multimodal.audio_capture_service import AudioCaptureConfig, AudioCaptureService
        from core.tts import EdgeTTSEngine

        # 1. 初始化 ASR —— 在工作线程里。它要探下载源、import torch、首次还要下 145MB 的模型再载入:
        #    放在事件循环里做的话,这几秒到几十秒里所有接口一起停住(所有者真机日志:一批请求同时
        #    以 3 秒 / 5 秒完成,感知帧一条 9.8 秒)。
        if self.asr is None:  # 从实时对话换回来时模型还在,不用再载一遍
            self.asr = await asyncio.to_thread(WhisperASR, model_size=self.model_size)
        logger.info("ASR initialized: %s", self.asr)

        # 2. 初始化 TTS
        self.tts = EdgeTTSEngine(voice=self.voice)
        logger.info("TTS initialized: %s", self.tts)

        # 3. 初始化音频捕获服务
        capture_config = AudioCaptureConfig(
            sample_rate=self.sample_rate,
            chunk_duration_ms=self.chunk_duration_ms,
        )
        self.capture = AudioCaptureService(config=capture_config)

        # 4. 注册 ASR 回调
        self.capture.add_whisper_callback(self.asr, language=self.language)

        # 5. 注册语音输入处理回调
        self.capture.on_voice_input = self._on_voice_input
        self.capture.on_talking_over = self._on_talking_over

        # 6. 启动捕获
        await self._open_ears(self.capture)
        self._running = True
        logger.info("VoiceLoop started — listening for voice input")

    # ── 双工路径 ──────────────────────────────────────────────────────────

    async def _try_start_duplex(self, AudioCaptureConfig, AudioCaptureService) -> bool:  # noqa: N803
        """尝试用双工会话取代回合制链路。返回是否真的启动了双工。

        为什么是"取代"而不是"并存":同一个麦克风的音频不能既攒着等 Whisper 整段转写、
        又实时流给 realtime 服务端 —— 两条路都要独占回合边界的判定权。所以这里二选一。

        上行刻意复用 ``AudioCaptureService``:AEC 挂在 ``AudioIngestPipeline._process_chunk``
        里,走这条路上行的音频**已经过回声消除**。双工比回合制更需要这一点 —— 回合制下
        AI 说话时采到的回声最终会被丢掉,双工下那些字节会实时进模型,不消回声等于让模型
        一直听见自己在说话。
        """
        try:
            from core.voice_call_agent import CallAgent, call_agent_enabled, configure_call_session
            from core.voice_duplex_session import (
                duplex_enabled,
                open_realtime,
                pcm16_from_float,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("双工模块不可用,走回合制: %s", exc)
            return False

        if not duplex_enabled():
            return False
        # 边说边做:实时模型负责说,智能体旁听、要做的事接过去做,做完把回报插回会话(core.voice_call_agent)
        session = await open_realtime(lambda cfg: configure_call_session(cfg, device_id=""))
        if session is None:
            return False

        # 把这条实时通路接回统一主体:三态持续在场(A1)、中心可叫停(A2)、
        # 轮次进同一份会话记忆(A3)。接线失败不影响双工本身 —— 见
        # core.duplex_presence_bridge 的模块说明。
        from core.conversation_mainline import mainline_session_id
        from core.duplex_presence_bridge import DuplexPresenceBridge
        from core.voice_duplex_dialog import DuplexDialog

        async def _reopen(old: Any) -> Any:
            """断了接回来:说明里带上刚聊过的(见 configure_call_session),对方给了句柄就接着那条说。"""

            def _again(cfg: Any) -> None:
                if cfg.provider == old.config.provider:
                    cfg.resume_handle = old.adapter.resume_handle
                configure_call_session(cfg, device_id="")

            return await open_realtime(_again)

        # 轮次记进**当前对话主线** —— 面板读的就是这一条,面板关了再开,双工里说过的
        # 话也在。此前缺省是每开一次自建一条 duplex-<时间戳>:话记下了,但记在一个
        # 面板永远不会去读的地方。没有主线(还没聊过)时留空,走原来那条自建的路。
        bridge = DuplexPresenceBridge(
            session,
            source="voice_duplex",
            conversation_session_id=mainline_session_id(),
            on_interrupt=self._duplex_stop_current,
        )
        agent = CallAgent("", "desktop", session, source="voice_duplex") if call_agent_enabled() else None
        dialog = DuplexDialog(session, reopen=_reopen, on_end=self._duplex_ended, bridge=bridge, agent=agent)
        self._duplex = dialog
        await dialog.start()

        # 上行:复用采集服务(因此复用 AEC),把每块样本转成 PCM16 发上去
        capture = AudioCaptureService(
            config=AudioCaptureConfig(
                sample_rate=self.sample_rate,
                chunk_duration_ms=self.chunk_duration_ms,
            )
        )

        def _uplink(state, _quality) -> None:
            try:
                pcm = pcm16_from_float(state.samples)
                if not pcm:
                    return
                loop = self._duplex_loop
                if loop is None:
                    return
                # 采集回调跑在采集线程/事件循环回调里,发送是 async → 跨线程安全调度
                asyncio.run_coroutine_threadsafe(dialog.send_audio(pcm), loop)
            except Exception as exc:  # noqa: BLE001 — 上行单块失败不能影响采集
                logger.debug("双工上行单块失败(跳过): %s", exc)

        self._duplex_loop = asyncio.get_running_loop()
        capture.add_asr_callback(_uplink)
        capture.words_heard = lambda: dialog.words_heard
        self.capture = capture
        await self._open_ears(capture)

        self._running = True
        logger.info("VoiceLoop 已以【双工】模式启动(持续上行 + 持续下行)")
        return True

    # ── 听不听他说话 ──────────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._running

    async def _open_ears(self, capture: Any) -> None:
        """他要它听才开麦克风(``core.voice_ears``)。对话那头照样起着:关着麦克风它也能开口。"""
        from core import voice_ears

        voice_ears.opened(self, capture.is_available)
        if voice_ears.wanted():
            await capture.start()

    async def listen(self, on: bool) -> None:
        """开始听 / 不听了。不听了也把正说着的那句听完、答完。"""
        from core import voice_ears

        if self.capture is None:
            return
        if on:
            await self._open_ears(self.capture)
            return
        await self.capture.stop()
        self.capture.end_sentence()
        voice_ears.closed()

    def _omni_changed(self) -> None:
        """全模态服务接上或断开了(后台线程里来的):一问一答和边听边说之间该换就换。"""
        if self._running and self._home is not None and not self._home.is_closed():
            asyncio.run_coroutine_threadsafe(self._rechoose(), self._home)

    async def _rechoose(self) -> None:
        from core.multimodal.audio_capture_service import AudioCaptureConfig, AudioCaptureService
        from core.voice_duplex_session import DuplexSessionConfig, duplex_enabled

        self._rechoosing = self._rechoosing or asyncio.Lock()
        async with self._rechoosing:
            cfg = await asyncio.to_thread(lambda: DuplexSessionConfig.from_env() if duplex_enabled() else None)
            using = self._duplex.session.config.url if self._duplex is not None else ""
            if not self._running or (cfg.url if cfg else "") == using:
                return
            if not using:  # 一问一答 → 实时:先接通再放下旧的,接不通就什么都没变
                old = self.capture
                if await self._try_start_duplex(AudioCaptureConfig, AudioCaptureService) and old is not None:
                    await old.stop()
                return
            await self.stop()
            if cfg is None or not await self._try_start_duplex(AudioCaptureConfig, AudioCaptureService):
                await self._start_turn_based()

    async def _duplex_stop_current(self) -> None:
        """人按了「停」:让正在说的这一句停下,会话留着。

        由 ``DesktopPresenceRuntime.stop_current_activity`` 经常驻在场的打断钩子调来。
        """
        if self._duplex is not None:
            await self._duplex.stop_speaking()

    def _duplex_ended(self, halted: bool) -> None:
        """实时对话自己结束了:被中心叫停就整个收摊(麦克风也关);接不回去就换回合制接着听。"""
        self._ending = asyncio.ensure_future(self.stop() if halted else self._fall_back())

    async def _fall_back(self) -> None:
        await self.stop()
        try:
            await self._start_turn_based()
        except Exception as exc:  # noqa: BLE001 — 没人在等这个任务,不记下来就没人知道
            logger.error("实时语音断了,回合制语音也没起来: %s", exc)
            return
        again = asyncio.ensure_future(self._back_to_realtime())
        self._bg_tasks.add(again)
        again.add_done_callback(self._bg_tasks.discard)

    async def _back_to_realtime(self) -> None:
        for wait_s in _BACK_TO_REALTIME_S:
            await asyncio.sleep(wait_s)
            if not self._running or self._duplex is not None:
                return
            await self._rechoose()

    @staticmethod
    def _stop_for(text: str) -> bool:
        """它正在念的时候人出了声:真要说话就停下来;只是应一声就接着念,返回 True(这一声不用再处理)。"""
        try:
            from core.speech_output import interrupt_speech, is_speaking
            from core.voice_dialog_policy import (
                BARGE_IN_BACKCHANNEL,
                backchannel_tolerance_enabled,
                get_dialog_policy,
            )

            if not is_speaking():
                return False
            if backchannel_tolerance_enabled() and get_dialog_policy().classify_barge_in(text) == BARGE_IN_BACKCHANNEL:
                # 不把这声"嗯"当成一个用户回合送进大脑 —— 那会让 AI 对一句语义空的应答另起一段回复。
                logger.info("应答(非打断),继续朗读: %s", text[:20])
                return True
            interrupt_speech()
            logger.info("Barge-in: 用户开口，打断 AI 朗读")
        except Exception as _exc:  # noqa: BLE001
            logger.debug("barge-in 跳过(非致命): %s", _exc)
        return False

    def _on_talking_over(self, text: str) -> bool:
        """它正在念、人还没说完:先看听到的这半句。是它自己的声音绕回来的 → 返回 True,这段丢掉。"""
        from core.voice_echo_guard import VERDICT_SELF_ECHO, classify_asr_text

        if classify_asr_text(text)[0] == VERDICT_SELF_ECHO:
            return True
        self._stop_for(text)
        return False

    async def _on_voice_input(self, text: str) -> None:
        """处理语音识别结果。

        流程:
            1. 发送给 Galaxy 处理
            2. TTS 合成并播放响应

        Args:
            text: ASR 识别出的文字。
        """
        if not self._running:
            return

        logger.info("Voice input: %s", text)

        # ── 反自激励门(必须在 barge-in 之前)──────────────────────────────
        # 扬声器放出去的 TTS 会被同一间屋子的麦克风重新采回来、被 VAD 判成"有人在
        # 说话"、被 Whisper 转写成文字流到这里。若不在此拦住,下面两件事都会发生:
        #   1. barge-in 把 AI 自己的朗读掐断(它把自己的回声当成"用户开口了");
        #   2. AI 自己说的话被当作用户输入送进大脑 → 对自己作答 → 自言自语闭环。
        # 判的是"这段文字是不是我刚说过的话"而不是"此刻是否在朗读",所以真正的
        # barge-in(用户说的是别的内容)完全不受影响。见 core.voice_echo_guard。
        try:
            from core.voice_echo_guard import VERDICT_SELF_ECHO, classify_asr_text

            verdict, score, reason = classify_asr_text(text)
            if verdict == VERDICT_SELF_ECHO:
                logger.info(
                    "反自激励:丢弃 AI 自己的回声(重合=%.2f, %s): %s",
                    score,
                    reason,
                    text[:40],
                )
                return  # 不打断、不处理——它本来就是我们自己在说话
        except Exception as _exc:  # noqa: BLE001 — 门失灵绝不能让助手变聋
            logger.warning("反自激励门不可用,按用户输入继续处理: %s", _exc)

        # ── barge-in:朗读期间用户出声,分"应答"与"真打断"两种处理 ──────────
        # 原先是"ASR 一出词就掐断"。但人在听别人说话时会一直出声("嗯""对""好""哦")
        # —— 那是积极倾听,不是抢话。全当打断的结果是 AI 每讲两句就被"嗯"一声掐断,
        # 对话根本进行不下去。所以:应答 → 继续说、且不送大脑;真打断 → 立刻掐断。
        if self._stop_for(text):
            return

        # ── 对话政策(GPT-Live 借鉴,政策集中在 core.voice_dialog_policy)──
        from core.voice_dialog_policy import delegation_enabled, get_dialog_policy

        policy = get_dialog_policy()

        # hold("等一下别说话"):安静等着,只认恢复口令或窗口到期;期间不处理、不出声。
        if policy.is_holding():
            if policy.check_resume_command(text):
                policy.release_hold()
                logger.info("hold 解除(用户口令): %s", text)
                if len(text.strip()) <= 10:
                    return  # 纯恢复口令("好了/继续")静默消化,不当内容送大脑
            else:
                logger.info("hold 中,忽略语音输入: %s", text[:40])
                return
        elif policy.check_hold_command(text):
            policy.hold()
            return  # 按 GPT-Live 行为:安静等着,不答话

        # 语义回合判定:悬垂结尾(连接词/逗号)→ 等一拍并入下一片段,不抢话。
        text = await self._resolve_turn(text)
        if text is None:
            return  # 已并入更新的回合,由后到的调用处理

        # A 融合:把语音对话实时推给面板"实时上下文"。此前只有默认【关闭】的
        # (已删除的旧 voice_conversation_bridge 曾调 emit_conversation)真正默认【开启】、
        # 驱动三态与朗读的正是本 VoiceLoop——它此前从不推送,导致默认配置下面板的
        # 语音实时显示永远是空的(PresencePanel 的"语音"标签形同虚设)。这里在本
        # (唯一默认活跃的)语音闭环里补上推送,让面板与语音真正一体。容错、永不抛出。
        try:
            from core.lumiv_websocket_bridge import emit_conversation

            emit_conversation("user", text, source="voice")
        except Exception as _exc:  # noqa: BLE001
            logger.debug("emit_conversation(user) 跳过(非致命): %s", _exc)

        # 委托模式(对话节奏 ⊥ 推理深度):heavy 回合立即口头致谢,重活丢后台跑,
        # 期间按节奏出捧哏;结果回来经既有链路(集中朗读/面板推送)自然回到对话。
        # quick 回合走原同步路径——闲聊不需要"我去查"的仪式感。
        if delegation_enabled() and policy.classify_turn(text) == "heavy":
            ack = policy.ack_phrase()
            try:
                from core.speech_output import speak_response

                speak_response(ack, source="voice")
            except Exception as _exc:  # noqa: BLE001
                logger.debug("委托致谢朗读跳过(非致命): %s", _exc)
            try:
                from core.lumiv_websocket_bridge import emit_conversation

                emit_conversation("ai", ack, source="voice")
            except Exception as _exc:  # noqa: BLE001
                logger.debug("emit_conversation(ack) 跳过(非致命): %s", _exc)
            task = asyncio.ensure_future(self._process_and_reply(text))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            bc = asyncio.ensure_future(self._backchannel_while(task))
            self._bg_tasks.add(bc)
            bc.add_done_callback(self._bg_tasks.discard)
            return

        await self._process_and_reply(text)

    async def _resolve_turn(self, text: str) -> Optional[str]:
        """语义回合合并:悬垂片段暂存、等一拍;新片段到来即接管合并。

        返回最终成句的回合文本;返回 None 表示本片段已并入更新的回合。
        """
        from core.voice_dialog_policy import end_of_turn_wait

        self._turn_seq += 1
        my_seq = self._turn_seq
        if self._pending_text:
            # 与暂存的悬垂片段合并成同一回合
            text = f"{self._pending_text} {text}".strip()
            self._pending_text = ""
        try:
            wait = end_of_turn_wait(text)
        except Exception as _exc:  # noqa: BLE001 — 政策失败不影响主链
            logger.debug("end_of_turn_wait 失败,按说完处理: %s", _exc)
            wait = 0.0
        if wait <= 0:
            return text
        self._pending_text = text
        logger.debug("回合疑似未说完,等待 %.1fs 并句: %s", wait, text[-20:])
        await asyncio.sleep(wait)
        if self._turn_seq != my_seq:
            return None  # 新片段已接管(合并发生在后到调用里)
        self._pending_text = ""
        return text

    async def _process_and_reply(self, text: str) -> None:
        """把一个成句回合交给 Galaxy 处理并回话(原 _on_voice_input 主体)。"""
        try:
            # 1. 发送给 Galaxy 处理
            if asyncio.iscoroutinefunction(self.galaxy.process):
                result = await self.galaxy.process(text, source="voice")
            else:
                result = self.galaxy.process(text, source="voice")

            response = ""
            if isinstance(result, dict):
                response = result.get("response", "")
            elif isinstance(result, str):
                response = result

            if not response:
                logger.debug("Empty response from Galaxy, skipping TTS")
                return

            logger.info("Galaxy response: %s", response[:100])

            # A 融合:AI 的语音回复也推给面板"实时上下文"。
            try:
                from core.lumiv_websocket_bridge import emit_conversation

                emit_conversation("ai", response, source="voice")
            except Exception as _exc:  # noqa: BLE001
                logger.debug("emit_conversation(ai) 跳过(非致命): %s", _exc)

            # 2. TTS 合成并播放(仅当本回路负责朗读;集成进 Galaxy 时由 handle_request 集中朗读,
            #    此处 speak_responses=False,避免同一句念两遍)。
            if self.tts is not None and self.speak_responses:
                await self.tts.synthesize_and_play(response)
                logger.info("TTS playback completed")

        except Exception as exc:
            logger.error("Voice input processing error: %s", exc)

    async def _backchannel_while(self, task: "asyncio.Future") -> None:
        """后台任务运行期间按政策节奏出捧哏(首次 ~5s,之后 ~12s,最多 2 次)。

        hold 中/AI 正在朗读时跳过本拍,绝不叠声。
        """
        import time as _time

        from core.voice_dialog_policy import get_dialog_policy

        policy = get_dialog_policy()
        start = _time.monotonic()
        emitted = 0
        try:
            while not task.done():
                await asyncio.sleep(0.5)
                if task.done():
                    break
                if policy.is_holding():
                    continue
                if not policy.should_backchannel(_time.monotonic() - start, emitted):
                    continue
                try:
                    from core.speech_output import is_speaking, speak_response

                    if is_speaking():
                        continue  # 不压着正在播的话
                    speak_response(policy.backchannel_phrase(), source="voice")
                    emitted += 1
                except Exception as _exc:  # noqa: BLE001
                    logger.debug("捧哏跳过(非致命): %s", _exc)
        except asyncio.CancelledError:  # stop() 取消属正常路径
            pass

    async def stop(self) -> None:
        """停止语音闭环。

        停止音频捕获服务并清理资源。
        """
        self._running = False

        # 取消委托/捧哏后台任务(生命周期对称,不留孤儿)
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()

        if self.capture is not None:
            try:
                await self.capture.stop()
            except Exception as exc:
                logger.debug("Error stopping capture: %s", exc)

        # 双工资源的生命周期必须与回路对称:漏掉这里会留一条活着的 WebSocket 连接和
        # 一条打开的音频输出流 —— 前者继续计费/占额度,后者占着音频设备不放。
        dialog, self._duplex = self._duplex, None
        if dialog is not None:
            try:
                await dialog.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("关闭双工对话失败(忽略): %s", exc)

        self._duplex_loop = None
        from core import voice_ears

        voice_ears.closed()
        logger.info("VoiceLoop stopped")

    async def say(self, text: str) -> None:
        """直接让系统说一段话（不经过ASR）。

        Args:
            text: 要说的文字。
        """
        if self.tts is None:
            logger.warning("TTS not initialized, cannot speak")
            return

        logger.info("Saying: %s", text[:100])
        await self.tts.synthesize_and_play(text)

    async def process_once(self, audio_np, sample_rate: int = 16000) -> Dict[str, Any]:
        """处理单次音频输入（非流式）。

        适用于批量处理预录音频，而非实时麦克风输入。

        Args:
            audio_np: 音频numpy数组。
            sample_rate: 音频采样率。

        Returns:
            处理结果字典，包含 ``asr_text``、``response``、``audio_path``。
        """
        result: Dict[str, Any] = {
            "asr_text": "",
            "response": "",
            "audio_path": None,
            "success": False,
        }

        try:
            # 1. 听 —— 走 modality_bridge 这个"听的收口":B 档原生后端激活时先让全模态
            #    模型自己听懂,拿不到再回落 ASR。
            #
            #    ASR 的构造放进 fallback 里惰性执行:原生这条路走通时,Whisper 模型根本
            #    不必加载(那是几百 MB 的权重和可观的启动时间)。
            def _asr_fallback(pcm, sr, lang):
                if self.asr is None:
                    from core.asr import WhisperASR

                    self.asr = WhisperASR(model_size=self.model_size)
                return self.asr.transcribe(pcm, sample_rate=sr, language=lang)

            from core.modality_bridge import transcribe_pcm

            text = transcribe_pcm(
                audio_np,
                sample_rate=sample_rate,
                language=self.language,
                fallback=_asr_fallback,
            )
            result["asr_text"] = text
            logger.info("ASR: %s", text)

            if not text:
                result["note"] = "No speech detected"
                return result

            # 2. Galaxy 处理
            if asyncio.iscoroutinefunction(self.galaxy.process):
                gal_result = await self.galaxy.process(text, source="voice")
            else:
                gal_result = self.galaxy.process(text, source="voice")

            response = ""
            if isinstance(gal_result, dict):
                response = gal_result.get("response", "")
            elif isinstance(gal_result, str):
                response = gal_result
            result["response"] = response

            # 3. TTS
            if response and self.tts is None:
                from core.tts import EdgeTTSEngine

                self.tts = EdgeTTSEngine(voice=self.voice)

            if response and self.tts is not None:
                audio_path = await self.tts.synthesize(response)
                result["audio_path"] = audio_path

            result["success"] = True

        except Exception as exc:
            logger.error("Process once error: %s", exc)
            result["error"] = str(exc)

        return result

    @property
    def is_running(self) -> bool:
        """语音闭环是否正在运行。"""
        return self._running

    def __repr__(self) -> str:
        return (
            f"VoiceLoop(running={self._running}, "
            f"model_size={self.model_size}, voice={self.voice}, "
            f"language={self.language})"
        )
