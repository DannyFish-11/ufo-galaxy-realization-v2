"""core/voice_duplex_adapters.py —— 各家双工 provider 的帧格式适配

从 ``core/voice_duplex_session.py`` 拆出来的第二件独立的事(第一件是
``voice_duplex_capability.py``)。理由和上次一样,而且这次是被文件大小门禁逼出来的:
加了阶跃适配器与视频上行之后,那个文件从 1229 行涨到 1379 行,越过了基线。

**拆这一刀是有依据的,不是随便找个地方切。** 被拆走的这一整段原本就顶着一句
「全部是纯函数,不碰网络,可完整单测」—— 它和会话那半边的关注点本来就不同:
这边只回答"这一帧长什么样",那边回答"连接怎么维持、事件怎么派发"。

为什么不是把基线调高
--------------------
``scripts/check_file_complexity.py`` 给的两条出路是「拆分」或「``--update-baseline``
重记基线」。这个文件上一次涨到基线边上时,选的就是拆(拆出了
``voice_duplex_capability.py``,那个模块的 docstring 里写着"顺便让那个文件回到
复杂度基线内")。同一个文件、同一种涨法,没有理由这次改用抬基线 —— 那道门拦的
正是"每次多一点点"。

依赖方向
--------
本模块**不在运行期 import ``voice_duplex_session``**。适配器只读 ``DuplexSessionConfig``
的几个字段,所以那个类型只在 ``TYPE_CHECKING`` 下引入。反向(session → adapters)是
真的运行期依赖。这样才没有循环导入。

兼容
----
``DuplexEventType`` / ``DuplexEvent`` / ``ProtocolAdapter`` / 三个适配器 /
``get_adapter`` 仍然可以从 ``core.voice_duplex_session`` 导入 —— 那边做了再导出。
仓内既有的 import 一行都不用改。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注,运行期不导入(否则循环)
    from core.voice_duplex_session import DuplexSessionConfig

logger = logging.getLogger("Galaxy.VoiceDuplexAdapters")

__all__ = [
    "DuplexEvent",
    "DuplexEventType",
    "GeminiLiveAdapter",
    "LocalTalkAdapter",
    "OpenAIRealtimeAdapter",
    "ProtocolAdapter",
    "QwenRealtimeAdapter",
    "StepRealtimeAdapter",
    "get_adapter",
]


class DuplexEventType(str, Enum):
    """下行事件类型(provider 无关)。"""

    SESSION_OPEN = "session_open"
    USER_SPEECH_STARTED = "user_speech_started"  # 服务端 VAD 判定用户开口
    USER_SPEECH_STOPPED = "user_speech_stopped"
    PARTIAL_TRANSCRIPT = "partial_transcript"
    FINAL_TRANSCRIPT = "final_transcript"
    ASSISTANT_TEXT_DELTA = "assistant_text_delta"
    ASSISTANT_AUDIO_DELTA = "assistant_audio_delta"
    RESPONSE_STARTED = "response_started"  # 只在会话内部用,不往外给
    RESPONSE_DONE = "response_done"
    #: 模型要调一个工具(通话里「把这件事交给智能体」之类)。``tool_*`` 三个字段有值。
    TOOL_CALL = "tool_call"
    ERROR = "error"
    SESSION_CLOSED = "session_closed"


@dataclass
class DuplexEvent:
    """一条下行事件。``raw`` 保留原始帧,便于排查 provider 侧的意外字段。"""

    type: DuplexEventType
    text: str = ""
    audio_b64: str = ""
    error: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    tool_args: Dict[str, Any] = field(default_factory=dict)
    #: 到这条事件为止,对方开始过几段回答(会话在读到时填)。人插话时靠它分清「被打断的那句」和「新的回答」。
    answer: int = 0
    #: 只在 ``USER_SPEECH_STARTED`` 上有意义:对方已经判定为打断、那一句不再继续(Gemini)。
    interrupted: bool = False
    ts: float = field(default_factory=time.time)
    raw: Optional[Dict[str, Any]] = field(default=None, repr=False)


def _tool_args(raw: Any) -> Dict[str, Any]:
    """工具参数:OpenAI 给 JSON 字符串,Gemini 给对象。解不开就原样放在 ``_raw`` 里,不丢。"""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"_raw": raw}
    return {}


# ── 协议适配:不碰网络,可完整单测 ────────────────────────────


class ProtocolAdapter:
    """provider 帧格式适配器。

    已实现:``OpenAIRealtimeAdapter``、``QwenRealtimeAdapter``、``GeminiLiveAdapter``、``StepRealtimeAdapter``。
    新增 provider 时要在 ``_ADAPTERS`` 里登记 —— 未登记的名字显式抛错,绝不静默退回
    默认实现。
    """

    name = "abstract"
    #: 这家收、发的 PCM16 采样率。**各家不同,也常常收发不同** —— 按错的率送上去,对方听到的是变速变调的人声。
    input_rate = 24000
    output_rate = 24000
    #: 画面最长边。
    image_edge = 1568
    #: 断线重连时接着上次说(Gemini 会下发句柄);没有就是空串。
    resume_handle = ""
    #: 这家的会话能不能声明工具、调工具。不能的话通话照样能聊,只是没法把事交给智能体去做。
    supports_tools = False
    #: 建连后最多等它认下会话配置多久(秒)。
    confirm_s = 3.0
    #: 会不会把人说的话写成文字发回来。不会的由 ``core.voice_duplex_transcript`` 自己听写。
    transcribes_user = True

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        raise NotImplementedError

    def tool_result_frames(self, call_id: str, name: str, output: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把一次工具调用的结果交回模型。"""
        raise NotImplementedError

    def note_frames(self, text: str) -> List[Dict[str, Any]]:
        """插进对话的一条**系统消息**(不是用户说的),并让模型接着开口 —— 后台做完的事靠它说给人听。"""
        raise NotImplementedError

    def decode_all(self, msg: Dict[str, Any]) -> List[DuplexEvent]:
        """一帧可能带不止一件事(Gemini 一帧里可以有几个工具调用)。默认就是 :meth:`decode` 的那一件。"""
        ev = self.decode(msg)
        return [ev] if ev is not None else []

    def audio_frame(self, pcm16: bytes) -> Dict[str, Any]:
        raise NotImplementedError

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        """视频上行一帧。**返回 None 表示这家没有视频上行**,不是"出错了"。

        为什么默认返回 None 而不是 ``raise NotImplementedError``:各家双工接口在
        "收不收视频"这件事上真的不一样,而调用方(设备端摄像头)是**同一条**。
        让它变成一个可以问的事实(``supports_video_uplink()``),调用方就能在开采集前
        先问一句;抛异常则会把"这家不支持"和"这帧发失败了"混成同一种现象。
        """
        return None

    def fit_picture(self, data: bytes, mime: str) -> Optional[Tuple[bytes, str]]:
        """把这一张改成这家肯收的样子;现在还不能发就返回 None。默认什么都收。"""
        return data, mime

    def text_frame(self, text: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def interrupt_frame(self) -> Optional[Dict[str, Any]]:
        """让服务端停下当前回答。返回 None = 这家没有这种帧。"""
        raise NotImplementedError

    def decode(self, msg: Dict[str, Any]) -> Optional[DuplexEvent]:
        raise NotImplementedError

    def headers(self, cfg: DuplexSessionConfig) -> Dict[str, str]:
        raise NotImplementedError


class OpenAIRealtimeAdapter(ProtocolAdapter):
    """OpenAI Realtime(``wss://api.openai.com/v1/realtime``)的帧格式(正式版)。

    测试版(``OpenAI-Beta: realtime=v1`` 头 + 平铺的 ``session``)2026-05 已停用:再发那个头,对方回
    ``beta_api_shape_disabled`` 并断开。字段以官方 SDK 的 ``openai/types/realtime`` 为准。

    平铺的旧形状还有别家在用(阶跃、多数自建的兼容服务),所以留在 :meth:`_flat_session`;下行两套事件名都认。
    """

    name = "openai_realtime"
    supports_tools = True
    _frames_with_audio = False

    def headers(self, cfg: DuplexSessionConfig) -> Dict[str, str]:
        return {"Authorization": f"Bearer {cfg.api_key}"}

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        self.transcribes_user = not cfg.self_hosted  # 自建的各不相同:先当它不给,给了就以它的为准
        self._frames_with_audio = bool(cfg.self_hosted)
        if cfg.self_hosted:
            frame = self._flat_session(cfg)
            # 不说清楚的话,vLLM-Omni 当 16000 收:人声慢一半、低沉,它听不懂
            frame["session"]["sample_rate_hz"] = self.input_rate
            return frame
        pcm = {"type": "audio/pcm", "rate": 24000}
        session: Dict[str, Any] = {
            "type": "realtime",
            "output_modalities": ["audio"],  # 声音自带文字稿;正式版不能同时要 text 和 audio
            "audio": {
                "input": {
                    "format": pcm,
                    "transcription": {"model": "whisper-1"},
                    # 回合边界由服务端判,本地不攒够几秒再发
                    "turn_detection": {"type": "server_vad", "silence_duration_ms": int(cfg.silence_ms)},
                },
                "output": {"format": pcm, "voice": cfg.voice},
            },
        }
        return self._with_words_and_tools(session, cfg)

    def _flat_session(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        session: Dict[str, Any] = {
            "modalities": ["text", "audio"],
            "voice": cfg.voice,
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "input_audio_transcription": {"model": "whisper-1"},
            # 服务端 VAD:双工下回合边界由服务端判。本地不再"攒够 3 秒再转写"——
            # 那正是回合制延迟的来源。
            "turn_detection": {
                "type": "server_vad",
                "silence_duration_ms": int(cfg.silence_ms),
            },
        }
        return self._with_words_and_tools(session, cfg)

    @staticmethod
    def _with_words_and_tools(session: Dict[str, Any], cfg: DuplexSessionConfig) -> Dict[str, Any]:
        if cfg.instructions:
            session["instructions"] = cfg.instructions
        if cfg.tools:
            session["tools"] = [
                {
                    "type": "function",
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t["parameters"],
                }
                for t in cfg.tools
            ]
            session["tool_choice"] = "auto"
        return {"type": "session.update", "session": session}

    def tool_result_frames(self, call_id: str, name: str, output: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 交回结果之后要 response.create,模型才会接着说(「好,我去弄」);否则它停在那里等
        return [
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(output, ensure_ascii=False),
                },
            },
            {"type": "response.create"},
        ]

    def note_frames(self, text: str) -> List[Dict[str, Any]]:
        return [
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "system", "content": [{"type": "input_text", "text": text}]},
            },
            {"type": "response.create"},
        ]

    def audio_frame(self, pcm16: bytes) -> Dict[str, Any]:
        return {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm16).decode("ascii"),
        }

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        """一张画面 = 对话里的一条图片消息(正式版的 ``input_image``)。不带 ``response.create``:画面是陪着话一起来的。"""
        data = base64.b64encode(jpeg).decode("ascii")
        if self._frames_with_audio:  # 自建的全模态服务(vLLM-Omni):画面随声音那条通道走,不收 input_image
            return {"type": "input_audio_buffer.append", "video_frames": [data]}
        url = f"data:{mime};base64,{data}"
        return {
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": url}]},
        }

    def text_frame(self, text: str) -> List[Dict[str, Any]]:
        return [
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            },
            {"type": "response.create"},
        ]

    def interrupt_frame(self) -> Dict[str, Any]:
        """双工下的 barge-in:让服务端**停止当前回复**,而不是本地掐断播放。

        回合制的 ``interrupt_speech()`` 只是停掉本地播放器,模型那边还在继续生成
        (token 照烧、上下文照涨)。双工下必须让服务端也停。
        """
        return {"type": "response.cancel"}

    _MAP = {
        "session.created": DuplexEventType.SESSION_OPEN,
        "session.updated": DuplexEventType.SESSION_OPEN,
        "input_audio_buffer.speech_started": DuplexEventType.USER_SPEECH_STARTED,
        "input_audio_buffer.speech_stopped": DuplexEventType.USER_SPEECH_STOPPED,
        "response.created": DuplexEventType.RESPONSE_STARTED,
        "response.done": DuplexEventType.RESPONSE_DONE,
        # 没听清 = 那一声没有文字;不给出去的话,等着这句话的一方会一直等
        "conversation.item.input_audio_transcription.failed": DuplexEventType.FINAL_TRANSCRIPT,
    }

    #: 正式版与旧形状的两套名字
    _TEXT_DELTAS = (
        "response.output_audio_transcript.delta",
        "response.output_text.delta",
        "response.audio_transcript.delta",
        "response.text.delta",
    )

    def decode(self, msg: Dict[str, Any]) -> Optional[DuplexEvent]:
        """把一帧服务端消息翻成 ``DuplexEvent``;不认识的帧返回 None(而不是报错)。

        provider 会不断加新事件类型,对未知帧报错会让会话动不动就断。未知帧只在
        debug 级别记一笔。
        """
        t = str(msg.get("type") or "")
        if not t:
            return None

        if t in ("response.output_audio.delta", "response.audio.delta"):
            delta = str(msg.get("delta") or "")
            return DuplexEvent(DuplexEventType.ASSISTANT_AUDIO_DELTA, audio_b64=delta, raw=msg)
        if t in self._TEXT_DELTAS:
            delta = str(msg.get("delta") or "")
            return DuplexEvent(DuplexEventType.ASSISTANT_TEXT_DELTA, text=delta, raw=msg)
        if t == "conversation.item.input_audio_transcription.delta":
            return DuplexEvent(DuplexEventType.PARTIAL_TRANSCRIPT, text=str(msg.get("delta") or ""), raw=msg)
        if t == "conversation.item.input_audio_transcription.completed":
            return DuplexEvent(DuplexEventType.FINAL_TRANSCRIPT, text=str(msg.get("transcript") or ""), raw=msg)
        if t == "error":
            err = msg.get("error") or {}
            detail = err.get("message") if isinstance(err, dict) else str(err)
            return DuplexEvent(DuplexEventType.ERROR, error=str(detail or "unknown"), raw=msg)
        if t == "response.output_item.done":
            # 工具调用以「输出项做完」为准:它带着 name、call_id 与完整参数(早期版本的
            # response.function_call_arguments.done 不带 name)。只认这一处,不会一次调用解出两件
            item = msg.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                return DuplexEvent(
                    DuplexEventType.TOOL_CALL,
                    tool_call_id=str(item.get("call_id") or ""),
                    tool_name=str(item.get("name") or ""),
                    tool_args=_tool_args(item.get("arguments")),
                    raw=msg,
                )
            return None

        mapped = self._MAP.get(t)
        if mapped is not None:
            return DuplexEvent(mapped, raw=msg)
        logger.debug("双工会话:未识别的服务端帧类型 %s(已忽略)", t)
        return None


def _gemini_schema(schema: Any) -> Any:
    """JSON Schema → Gemini 的 Schema:``type`` 用枚举名的大写形式(``OBJECT`` / ``STRING``)。

    协议缓冲的 JSON 映射一定认枚举名;小写能不能过要看服务端宽不宽松,不赌这个。
    """
    if isinstance(schema, dict):
        out = {k: _gemini_schema(v) for k, v in schema.items()}
        if isinstance(out.get("type"), str):
            out["type"] = out["type"].upper()
        return out
    if isinstance(schema, list):
        return [_gemini_schema(v) for v in schema]
    return schema


class GeminiLiveAdapter(ProtocolAdapter):
    """Gemini Live(``BidiGenerateContent``)的帧格式。

    与 OpenAI Realtime 的差别不只是字段名,是**结构不同**:

    - 配置不叫 ``session.update`` 而是连接后的**第一帧** ``setup``,且必须先发完它再发
      任何音频 —— 顺序错了服务端会直接断开;
    - 音频、画面、文字上行分别走 ``realtimeInput.audio`` / ``.video`` / ``.text``,采样率写在 mime 里
      (``audio/pcm;rate=16000``);原来共用的 ``mediaChunks[]`` 官方已标弃用;
    - 人说的话分片下发、没有「这句完了」的标志(``inputTranscription``):攒到模型开口再当一句给出去,
      否则每一片都会被当成一句新的话。所以这个适配器**有状态**,一条会话一个;
    - 下行是 ``serverContent.modelTurn.parts[]`` 的**混合数组** —— 同一个 parts 里既可能
      是 ``inlineData``(音频)也可能是 ``text``,得逐个 part 分派,而不是一个 part 一种事件;
    - 回合边界由 ``serverContent.turnComplete`` / ``interrupted`` 标志给出,不是独立的
      事件类型。

    鉴权也不同:Gemini 走 URL 上的 ``?key=``,没有 Authorization 头。
    """

    name = "gemini_live"
    supports_tools = True
    input_rate = 16000
    image_edge = 1024

    def __init__(self) -> None:
        self._heard = ""

    def headers(self, cfg: DuplexSessionConfig) -> Dict[str, str]:
        # key 在 URL query 里(见 from_env 组 URL 的地方),不走请求头
        return {}

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        setup: Dict[str, Any] = {
            "model": f"models/{cfg.model}" if not cfg.model.startswith("models/") else cfg.model,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": cfg.voice}}},
            },
        }
        # 两边说的话都要文字:人说的给智能体旁听、进对话记录,它说的做字幕。原生语音型号不开就只有声音
        setup["inputAudioTranscription"] = {}
        setup["outputAudioTranscription"] = {}
        # 不压缩上下文的话一条会话只有十几分钟;断了重连时带上句柄接着说
        setup["contextWindowCompression"] = {"slidingWindow": {}}
        setup["sessionResumption"] = {"handle": cfg.resume_handle} if cfg.resume_handle else {}
        if cfg.instructions:
            setup["systemInstruction"] = {"parts": [{"text": cfg.instructions}]}
        if cfg.tools:
            setup["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t.get("description", ""),
                            "parameters": _gemini_schema(t["parameters"]),
                        }
                        for t in cfg.tools
                    ]
                }
            ]
        return {"setup": setup}

    def tool_result_frames(self, call_id: str, name: str, output: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 同步回结果:各型号都支持。异步(NON_BLOCKING / scheduling)只有部分型号认,有的型号
        # 收到 scheduling 字段反而断开会话 —— 「后台做完再说」靠之后插一条消息,不靠它
        return [{"toolResponse": {"functionResponses": [{"id": call_id, "name": name, "response": dict(output)}]}}]

    def note_frames(self, text: str) -> List[Dict[str, Any]]:
        return self.text_frame(text)

    def decode_all(self, msg: Dict[str, Any]) -> List[DuplexEvent]:
        """一帧里能同时有人说的话、声音、字幕和「说完了」—— 每一样都要,按先后给出去。"""
        resume = msg.get("sessionResumptionUpdate")
        if isinstance(resume, dict):
            if resume.get("resumable") and resume.get("newHandle"):
                self.resume_handle = str(resume["newHandle"])
            return []
        tc = msg.get("toolCall")
        if isinstance(tc, dict):
            return self._heard_whole() + [
                DuplexEvent(
                    DuplexEventType.TOOL_CALL,
                    tool_call_id=str(call.get("id") or ""),
                    tool_name=str(call.get("name") or ""),
                    tool_args=_tool_args(call.get("args")),
                    raw=msg,
                )
                for call in tc.get("functionCalls") or []
                if isinstance(call, dict)
            ]
        if isinstance(msg.get("toolCallCancellation"), dict):
            # 我们对每次调用都立刻回了结果,真正的活在智能体那边跑,不跟着这一路取消
            logger.debug("Gemini Live:工具调用被服务端取消(已忽略): %s", msg["toolCallCancellation"])
            return []
        sc = msg.get("serverContent")
        if not isinstance(sc, dict):
            ev = self._control(msg)
            return [ev] if ev is not None else []
        return self._content(sc, msg)

    def _heard_whole(self) -> List[DuplexEvent]:
        text, self._heard = self._heard.strip(), ""
        return [DuplexEvent(DuplexEventType.FINAL_TRANSCRIPT, text=text)] if text else []

    def _content(self, sc: Dict[str, Any], msg: Dict[str, Any]) -> List[DuplexEvent]:
        out: List[DuplexEvent] = []
        said = (sc.get("inputTranscription") or {}).get("text")
        if said:
            self._heard += str(said)
            out.append(DuplexEvent(DuplexEventType.PARTIAL_TRANSCRIPT, text=str(said), raw=msg))
        if sc.get("interrupted"):
            out.append(DuplexEvent(DuplexEventType.USER_SPEECH_STARTED, interrupted=True, raw=msg))
        reply: List[DuplexEvent] = []
        for part in (sc.get("modelTurn") or {}).get("parts") or []:
            if not isinstance(part, dict) or part.get("thought"):
                continue  # 思考过程不是说给人听的
            data = (part.get("inlineData") or {}).get("data")
            if data:
                reply.append(DuplexEvent(DuplexEventType.ASSISTANT_AUDIO_DELTA, audio_b64=str(data), raw=msg))
            elif part.get("text"):
                reply.append(DuplexEvent(DuplexEventType.ASSISTANT_TEXT_DELTA, text=str(part["text"]), raw=msg))
        caption = (sc.get("outputTranscription") or {}).get("text")
        if caption:
            reply.append(DuplexEvent(DuplexEventType.ASSISTANT_TEXT_DELTA, text=str(caption), raw=msg))
        if sc.get("turnComplete"):
            reply.append(DuplexEvent(DuplexEventType.RESPONSE_DONE, raw=msg))
        if reply:
            out += self._heard_whole()  # 它开口了 = 人那句说完了
        return out + reply

    @staticmethod
    def _live(kind: str, data: bytes, mime: str) -> Dict[str, Any]:
        return {"realtimeInput": {kind: {"mimeType": mime, "data": base64.b64encode(data).decode("ascii")}}}

    def audio_frame(self, pcm16: bytes) -> Dict[str, Any]:
        return self._live("audio", pcm16, f"audio/pcm;rate={self.input_rate}")

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        """帧率由**调用方**控制:节流要看采集侧的负载与配额,不在帧格式层拍一个数字。"""
        return self._live("video", jpeg, mime)

    def text_frame(self, text: str) -> List[Dict[str, Any]]:
        # 对话中途的文字走 realtimeInput.text;clientContent 在 3.x 的型号上只用来放开场前的历史
        return [{"realtimeInput": {"text": text}}]

    def interrupt_frame(self) -> Optional[Dict[str, Any]]:
        """没有「停下」这种帧:人一开口它自己就停。按「停」时由会话把这一句剩下的丢掉。"""
        return None

    def decode(self, msg: Dict[str, Any]) -> Optional[DuplexEvent]:
        events = self.decode_all(msg)
        return events[0] if events else None

    def _control(self, msg: Dict[str, Any]) -> Optional[DuplexEvent]:
        if msg.get("setupComplete") is not None:
            return DuplexEvent(DuplexEventType.SESSION_OPEN, raw=msg)
        err = msg.get("error")
        if err:
            detail = err.get("message") if isinstance(err, dict) else str(err)
            return DuplexEvent(DuplexEventType.ERROR, error=str(detail or "unknown"), raw=msg)
        logger.debug("Gemini Live:未识别的服务端帧(已忽略): %s", list(msg)[:3])
        return None


class StepRealtimeAdapter(OpenAIRealtimeAdapter):
    """阶跃星辰(StepFun)Realtime 的帧格式。

    **为什么是继承而不是新写一份。** 阶跃这条 WS 面与 OpenAI Realtime 同构 ——
    官方的 Step-Realtime-Console 用的就是一份改过的 OpenAI SDK,端点形式也一样
    (``wss://api.stepfun.com/v1/realtime?model=<id>``)。既然帧格式相同,再抄一份
    ``session.update`` / ``input_audio_buffer.append`` / ``response.audio.delta``
    的映射,得到的是两份会各自漂移的实现。真正不同的只有下面这三处,就只改这三处。

    一、``session`` 用**平铺的旧形状**(官方文档的示例至今如此),OpenAI 自己已换成嵌套的正式版。

    二、``voice`` **必填**。官方文档把它列为必需参数(示例值 ``qingchunshaonv``、
    ``wenrounansheng``)。默认值从 registry 的 ``default_realtime_voice`` 取,
    ``from_env`` 保证它不会是空串。

    三、**不发 ``input_audio_transcription``**。OpenAI 那份在这里钉的是
    ``{"model": "whisper-1"}`` —— whisper-1 是 OpenAI 自己的模型名,阶跃认不认它我
    没有依据。往一个别家的 session 里塞一个我没核实过的模型名,失败方向是坏的:
    要么整个 session.update 被拒、要么被静默忽略,而**上行转写本来就不是双工的必需品**
    (回合边界由服务端 VAD 判,``conversation.item.input_audio_transcription.*``
    这一路只是给字幕用的)。所以宁可不要这项,也不要拿它去赌。

    ## 没核实到的部分,写在这里而不是假装知道

    这次能打开的一手来源只有官方 ``Step-Realtime-Console`` 仓库;
    ``platform.stepfun.com`` / ``platform.stepfun.ai`` / arxiv 在本环境都被出网代理
    挡住了。所以:

    * **事件名**没有逐条对照过官方文档 —— 是从"用的是改过的 OpenAI SDK"推的。
      若阶跃某个事件名不同,表现是 ``decode()`` 把它当未知帧忽略(debug 一行),
      会话不会断 —— 这个失败方向是安全的(见 ``OpenAIRealtimeAdapter.decode``)。
    * **型号 id** 以登记表为准(官方定价页与接口文档列出的正式名)。
    """

    name = "step_realtime"
    #: 四、**不声明工具**。阶跃的 realtime 收不收 ``tools``、工具调用的事件长什么样,
    #: 和第三条一样没有可核实的一手资料;往 session 里塞没核实过的字段,失败方向是整个会话被拒。
    #: 所以阶跃上的通话照样能聊,只是不能把事交给智能体去做(通话那边会照实这么说)。
    supports_tools = False
    transcribes_user = False  # 见第三条:没去要,就自己听写

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        return None  # 官方文档里没有画面上行

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        frame = self._flat_session(cfg)
        session = frame["session"]
        session.pop("input_audio_transcription", None)  # 见类 docstring 第三条
        session.pop("tools", None)  # 见 supports_tools 那条
        session.pop("tool_choice", None)
        if not session.get("voice"):
            # voice 必填。走到这里说明 cfg.voice 是空的 —— 与其发一个必然被拒的帧,
            # 不如在这里就说清楚缺什么。
            raise ValueError(
                "阶跃 realtime 要求必须指定 voice(如 qingchunshaonv / wenrounansheng);"
                "设 GALAXY_REALTIME_VOICE,或检查 PROVIDER_REGISTRY 里 step 的 "
                "default_realtime_voice"
            )
        return frame


class QwenRealtimeAdapter(OpenAIRealtimeAdapter):
    """阿里 Qwen-Omni 实时(``wss://dashscope.aliyuncs.com/api-ws/v1/realtime``)的帧格式。

    样子像 OpenAI,比它窄。字段以阿里自己的两份代码为准(dashscope SDK 2.1.8、AgentScope 2.0.13):

    * ``session`` 平铺,但声音格式写在 ``audio.input/output.format`` 里;收 16 kHz、发 24 kHz;
    * 工具要多包一层 ``function``;调用以 ``response.function_call_arguments.done`` 为准,名字可能只在
      前一帧 ``response.output_item.added`` 里;
    * **不收文字消息**:对话里能插的只有工具结果。要它开口说一件事(做完的回报、智能体要问的),写进那一次
      ``response.create`` 的 ``instructions`` —— 它会顶掉会话的说明,所以连会话的说明一起带上;
    * 画面走 ``input_image_buffer.append``:只收 JPEG,转成 base64 不能超过 256 KB,而且要先有过声音。
    """

    name = "qwen_realtime"
    input_rate = 16000
    output_rate = 24000
    #: 官方建议 480p / 720p。
    image_edge = 1280
    _IMAGE_MAX = 190 * 1024  # 转成 base64 约 253 KB

    def __init__(self) -> None:
        self._instructions = ""
        self._names: Dict[str, str] = {}
        self._heard_sound = False

    def session_update(self, cfg: DuplexSessionConfig) -> Dict[str, Any]:
        self._instructions = cfg.instructions
        speaker: Dict[str, Any] = {"format": {"type": "pcm", "sample_rate": self.output_rate}}
        session: Dict[str, Any] = {
            "modalities": ["text", "audio"],
            "audio": {"input": {"format": {"type": "pcm", "sample_rate": self.input_rate}}, "output": speaker},
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            # 按意思判断说没说完:「嗯」和背景里的响动不会打断它
            "turn_detection": {"type": "semantic_vad", "threshold": 0.5, "silence_duration_ms": int(cfg.silence_ms)},
        }
        # 音色 3.8 起写在 audio.output 里,之前的在最外层
        (speaker if cfg.model.startswith("qwen3.8-") else session)["voice"] = cfg.voice
        if cfg.instructions:
            session["instructions"] = cfg.instructions
        if cfg.tools:
            session["tools"] = [
                {
                    "type": "function",
                    "function": {k: t.get(k, "") for k in ("name", "description", "parameters")},
                }
                for t in cfg.tools
            ]
        return {"type": "session.update", "session": session}

    def audio_frame(self, pcm16: bytes) -> Dict[str, Any]:
        self._heard_sound = True
        return super().audio_frame(pcm16)

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        return {"type": "input_image_buffer.append", "image": base64.b64encode(jpeg).decode("ascii")}

    def fit_picture(self, data: bytes, mime: str) -> Optional[Tuple[bytes, str]]:
        if not self._heard_sound:
            return None
        if mime == "image/jpeg" and len(data) <= self._IMAGE_MAX:
            return data, mime
        from PIL import Image

        img = Image.open(io.BytesIO(data)).convert("RGB")
        while True:  # 先降画质,再不行就缩小
            for quality in (75, 60, 45):
                out = io.BytesIO()
                img.save(out, "JPEG", quality=quality)
                if out.tell() <= self._IMAGE_MAX:
                    return out.getvalue(), "image/jpeg"
            img = img.resize((max(1, img.width * 3 // 4), max(1, img.height * 3 // 4)))

    def _say(self, about: str) -> List[Dict[str, Any]]:
        words = f"{self._instructions}\n\n{about}".strip()
        return [{"type": "response.create", "response": {"instructions": words}}]

    def note_frames(self, text: str) -> List[Dict[str, Any]]:
        return self._say(f"现在就开口说这件事:\n{text}")

    def text_frame(self, text: str) -> List[Dict[str, Any]]:
        return self._say(f"用户刚打字说:\n{text}\n现在回答他。")

    def decode(self, msg: Dict[str, Any]) -> Optional[DuplexEvent]:
        kind, item = msg.get("type"), msg.get("item")
        if kind == "response.output_item.added" and isinstance(item, dict) and item.get("type") == "function_call":
            self._names[str(item.get("call_id") or "")] = str(item.get("name") or "")
            return None
        if kind == "response.output_item.done":
            return None
        if kind == "response.function_call_arguments.done":
            call_id = str(msg.get("call_id") or "")
            return DuplexEvent(
                DuplexEventType.TOOL_CALL,
                tool_call_id=call_id,
                tool_name=str(msg.get("name") or self._names.pop(call_id, "")),
                tool_args=_tool_args(msg.get("arguments")),
                raw=msg,
            )
        return super().decode(msg)


class LocalTalkAdapter(ProtocolAdapter):
    """本机自己拼的实时对话(``core.voice_local_talk``):不过网络,没有帧,只说明收发什么。"""

    name = "local_talk"
    input_rate = 16000
    image_edge = 1024

    def video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        return {"type": "picture"}  # 收画面


#: 已实现的适配器。新增 provider 时在这里登记 —— 未登记的显式抛错,
#: **绝不**静默退回某个默认实现(那会让用户以为在用 A、实际发的是 B 的帧)。
_ADAPTERS = {
    OpenAIRealtimeAdapter.name: OpenAIRealtimeAdapter,
    GeminiLiveAdapter.name: GeminiLiveAdapter,
    StepRealtimeAdapter.name: StepRealtimeAdapter,
    QwenRealtimeAdapter.name: QwenRealtimeAdapter,
    LocalTalkAdapter.name: LocalTalkAdapter,
}


def get_adapter(name: str = "openai_realtime") -> ProtocolAdapter:
    cls = _ADAPTERS.get(name)
    if cls is None:
        raise ValueError(f"未实现的双工 provider 适配器: {name}(已实现: {', '.join(sorted(_ADAPTERS))})")
    return cls()
