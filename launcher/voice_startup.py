"""启动器里「对它说话它会答」这一段:开起来、等多久、没好怎么说、模型没下下来过几分钟再试。

放在独立文件里是因为 ``launcher/services.py`` 有行数预算(和 ``launcher/tailnet_startup.py`` 一样)。
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional, Tuple

logger = logging.getLogger("Galaxy")

#: 启动时为语音等多久;还没好就往下走,好了再补一行
_WAIT_S = 4.0


class VoiceStartup:
    """``GalaxyUnified`` 的语音部分。"""

    _voice_input_disabled_reason = ""

    async def begin_voice(self) -> Tuple[str, str, None, Optional[str]]:
        """开起来,返回启动画面上那一行。第一次要下两百多兆的听写模型:不等它,好了再补一行。"""
        voice = asyncio.create_task(self.start_voice_interaction())
        await asyncio.wait([voice], timeout=_WAIT_S)
        if voice.done():
            return self._voice_line(voice)

        def _ready(done: "asyncio.Task[bool]") -> None:
            if not done.cancelled():
                from launcher.ui import afterwards

                said, status, _, todo = self._voice_line(done)
                afterwards("语音", status, said, todo)

        voice.add_done_callback(_ready)
        return "听写模型在后台准备,好了自动开", "doing", None, None

    async def start_voice_interaction(self) -> bool:
        """启动语音交互闭环：听麦克风 → ASR → 主回路(驱动三态 + 出回复) → TTS 朗读。

        这是"对它说话它会回应、且三态随对话变化"的关键——此前 VoiceLoop 从未被拉起,
        所以唤醒后说话毫无反应。现在把它接到 DesktopPresenceRuntime.handle_request:
        说话 → LIMINAL(思考动画) → 出回复 → MANIFEST(表达动画) → 朗读 → SILENT。

        缺语音依赖(faster-whisper / edge-tts / sounddevice)时优雅降级,不影响其余启动。
        GALAXY_VOICE=0 可关闭。
        """
        from core import voice_ears

        async def _start() -> Tuple[bool, str]:
            return await self.start_voice_interaction(), self._voice_input_disabled_reason

        voice_ears.starter = _start  # 面板上按一下「说话」,语音还没起来就由这里起
        if not voice_ears.wanted():
            self._voice_input_disabled_reason = "GALAXY_VOICE=0(已手动关闭)"
            return False
        self._voice_input_disabled_reason = ""
        # 麦克风采集依赖 sounddevice/PortAudio。它不就位时 AudioCaptureService.start()
        # 会【静默跳过】、mic 永不打开,而此前本函数照样 return True → 摘要谎报"语音交互
        # 已开启"(所有者反馈"对它说话没反应、不知为何")。这里显式探测并如实报因。
        try:
            from core.multimodal.audio_ingest import _SOUNDDEVICE_AVAILABLE as _sd_ok
        except Exception:
            _sd_ok = False
        if not _sd_ok:
            self._voice_input_disabled_reason = (
                "麦克风采集不可用:sounddevice/PortAudio 未就绪 —— 对它说话不会有反应。"
                "Linux 装 libportaudio2 portaudio19-dev;Windows 试 "
                "pip install --force-reinstall sounddevice"
            )
            logger.warning(
                "\n%s\n⚠️  语音输入未启用:麦克风采集依赖 sounddevice/PortAudio 未就绪。\n    %s\n%s",
                "=" * 66,
                self._voice_input_disabled_reason,
                "=" * 66,
            )
            return False
        try:
            from core.voice_loop import VoiceLoop

            class _VoiceGalaxyAdapter:
                """把 ASR 文本接进主回路:process(text) → handle_request(驱动三态 + 返回回复)。"""

                async def process(self, text: str, source: str = "voice"):
                    try:
                        from core.conversation_mainline import mainline_session_id
                        from core.desktop_presence_runtime import get_desktop_presence_runtime

                        return await get_desktop_presence_runtime().handle_request(
                            message=text,
                            source=source,
                            session_id=mainline_session_id(create=True) or "voice",  # 记进对话主线:面板读的就是它
                            user_id="voice",
                            entry_mode="local",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("语音→主回路处理失败: %s", exc)
                        return {"response": ""}

            loop = VoiceLoop(
                _VoiceGalaxyAdapter(),
                model_size=os.environ.get("GALAXY_WHISPER_MODEL", "base"),
                speak_responses=False,  # 朗读由 handle_request 经 speech_output 集中处理,避免双声
            )
            await loop.start()
            return True
        except ImportError as exc:  # noqa: BLE001
            # 语音输入静默失效最常见的原因。醒目告知 + 给可直接照做的命令,
            # 而不是淹没在启动日志里的一行 warning(所有者反馈"对它说话没反应、不知为何")。
            self._voice_input_disabled_reason = f"缺 ASR 依赖({exc});运行 pip install faster-whisper 后重启"
            logger.warning(
                "\n%s\n⚠️  语音输入未启用 —— 对它说话不会有反应。\n"
                "    缺 ASR 依赖:%s\n"
                "    装上后重启即开启(麦克风/TTS 通常已随默认依赖装好):\n"
                "        pip install faster-whisper\n%s",
                "=" * 66,
                exc,
                "=" * 66,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            _exc_s = str(exc)
            if any(k in _exc_s for k in ("Hub", "locate the files", "snapshot folder", "internet")):
                self._voice_input_disabled_reason = "识别模型这次没下下来(下载源连不上),后台隔几分钟再试,下好自动开启"
                logger.warning("语音交互未启动(Whisper 模型下载失败，检查网络或设置代理): %s", exc)
                self._retry_voice_later()
            else:
                self._voice_input_disabled_reason = f"运行时错误:{exc}"
                logger.warning("语音交互未启动(运行时错误，GALAXY_VOICE=0 可关闭): %s", exc)
            return False

    def _voice_line(self, done: "asyncio.Task[bool]") -> Tuple[str, str, None, Optional[str]]:
        """语音那一行:(一句话, 状态, 明细, 怎么办)。"""
        from core import voice_ears
        from launcher import later

        reason = repr(done.exception()) if done.exception() else getattr(self, "_voice_input_disabled_reason", None)
        if not done.exception() and done.result():
            return "开着,直接对它说话就行", "ok", None, None
        if later.installing():
            return "在后台装,装好自动接上", "doing", None, None
        if getattr(self, "_voice_retry_task", None) is not None:
            return "听写模型没下下来,隔几分钟自动再试", "doing", None, None
        if not voice_ears.wanted():
            return "关着,在面板上按一下空格就能说话", "info", None, None
        return "没开起来", "warn", None, reason

    def _retry_voice_later(self, every_s: float = 180.0, tries: int = 10) -> None:
        """识别模型没下下来时,后台隔几分钟再试,下好就把语音交互开起来 —— 不用重启。

        所有者真机日志:下载源一次探测没通,语音交互整场「未启用」,只能重启才有第二次机会。
        每次先强制重探下载源(``pick_endpoint(force=True)``,不吃 5 分钟的负缓存),通了才去加载。
        """
        if getattr(self, "_voice_retry_task", None) is not None:
            return

        async def _again() -> None:
            import asyncio as _aio

            from core.hf_endpoint import pick_endpoint

            start_again = self.start_voice_interaction
            for _ in range(tries):
                await _aio.sleep(every_s)
                if not await _aio.to_thread(pick_endpoint, force=True):
                    continue
                if await start_again():
                    from launcher.ui import afterwards

                    afterwards("语音", "ok", "开着,直接对它说话就行")
                    return
            logger.warning("语音交互:识别模型 %d 次都没下下来,这次运行不再自动重试", tries)

        try:
            import asyncio as _aio

            self._voice_retry_task = _aio.get_running_loop().create_task(_again())
        except RuntimeError:  # 没有正在跑的事件循环(同步调用的测试):不排
            self._voice_retry_task = None
