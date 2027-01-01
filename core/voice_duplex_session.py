"""core/voice_duplex_session.py —— 双工语音会话(持续上行 + 持续下行)。

这一层解决什么
--------------
现有语音链路是**回合制**的:麦克风攒够一段 → Whisper 整段转写 → 大脑生成整段回复 →
TTS 整段合成播放。每一步都要等上一步结束,所以"同一时刻边说边听"在架构上就不可能 ——
不是调参问题,是拓扑问题。

双工会话把这条链路换成**一条持续开着的连接**:音频不断往上走,音频/文字不断往下来,
两个方向互不阻塞。用户说到一半模型就能开始应答,模型说到一半用户插话也能立刻被听见。

三层的分工(与已落地的两层是叠加关系,不是替代)
------------------------------------------------
* ``acoustic_echo_canceller`` —— 信号层:把扬声器的声音从麦克风里减掉。**双工比回合制
  更需要它**:回合制下 AI 说话时麦克风的内容最终会被丢掉,双工下那些字节会实时上行进
  模型,不做 AEC 等于让模型一直听见自己在说话。
* ``voice_echo_guard`` —— 文本层:兜住 AEC 消不掉的非线性残余回声。
* 本模块 —— 传输/编排层:让"同时"这件事在拓扑上成为可能。

诚实边界
--------
* **默认关闭**(``GALAXY_VOICE_DUPLEX=0``)。它需要一个支持 realtime 的 provider 与
  对应的 key;默认打开会让所有没配 key 的部署直接失去语音功能。这是刻意的保守默认,
  不是"没接上"—— 接线在 ``VoiceLoop.start()`` 里,开关一开就走这条路(见
  ``tests/test_voice_duplex_session.py::TestVoiceLoopWiring``)。
* **真实 provider 连接在本仓库的测试环境里无法验证**(没有 key、没有出网)。可验证的是
  协议编解码(抽成纯函数)、会话状态机、以及跑在**本地真 WebSocket 服务端**上的完整
  会话流程 —— 那不是 mock,是真的建连、真的收发帧。
* 适配器在 ``core/voice_duplex_adapters.py``:OpenAI Realtime、阿里 Qwen-Omni、阶跃、Gemini Live
  (``BidiGenerateContent``)。Gemini 与其余几家不只是
  字段名不同,是**结构不同** —— 配置帧的位置与时机、音频上行的载体、下行 parts 的混合
  数组、回合边界的表达、鉴权方式(Gemini 的 key 在 URL query 里)全都不一样,所以是两份
  实现而不是参数化的一份。未登记的 provider 名显式抛错,**绝不**静默退回某个默认实现。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

logger = logging.getLogger("Galaxy.VoiceDuplex")

_BACKGROUND_TASKS: set = set()

#: 下行事件队列上限。满了丢**最旧**的,阻塞上行会直接毁掉实时性。模型生成得比说得快 ——
#: 一段长回答的几百块声音会一下子全到,上限要装得下,不然话说到一半就缺字。
_EVENT_QUEUE_MAX = 8192

# 统一走 core.config_flags —— 这里原先是 5 份逐字相同的本地 _flag 副本,
# 其中一个真 bug(空值把开关打开)因此要修 5 遍。详见该模块 docstring。
from core.config_flags import flag as _flag  # noqa: E402  (保留 _flag 名字以免动全部调用点)
from core.config_flags import num as _num  # noqa: E402
from core.local_brain_policy import local_only  # noqa: E402

#: 本地全模态 server 上 realtime 端点的路径。默认取 OpenAI 兼容的惯例 ``/v1/realtime``
#: —— 本仓库接的本地服务(ollama、oneapi、hf_local)清一色是 OpenAI 兼容的 ``/v1``,
#: MiniCPM-o 官方 server 若也照这个惯例就能直接用。**不确定就让它去试**:路径不对时
#: 连接会失败,而失败是安全的(见 ``native_realtime_url`` 的说明)。
_NATIVE_REALTIME_PATH_DEFAULT = "/v1/realtime"

#: 兜底的实时型号 / Live 接口版本。**只在 PROVIDER_REGISTRY 取不到时才用**。
#:
#: 这两个值曾经是直接写死在 _resolve() 里的,后果是:它们不在 PROVIDER_REGISTRY 里,
#: 而 scripts/verify_provider_apis.py 的"上游认账型号 vs registry 型号"比对只看
#: registry —— 于是双工型号成了唯一没有漂移守卫的一条线,直到线上连不上才会发现。
#: 现在以 registry 为准,这里只作为 import 失败时的最后一道兜底(宁可用旧值连一次,
#: 也不要因为取不到配置就让整条语音链路直接不可用)。
_REALTIME_FALLBACK_MODEL = {
    "openai": "gpt-realtime-2.1",
    "google": "gemini-4-live",
    "step": "stepaudio-3-realtime",
    "qwen": "qwen3.8-omni-flash-realtime",
}
_REALTIME_FALLBACK_API_VERSION = "v1beta"


def _registry_spec(provider_name: str) -> Dict[str, Any]:
    """从 PROVIDER_REGISTRY 取某家的 spec;取不到返回空 dict(调用方走兜底)。"""
    try:
        from core.multi_llm_router import PROVIDER_REGISTRY

        for spec in PROVIDER_REGISTRY:
            if spec.get("name") == provider_name:
                return spec
    except Exception as exc:  # pragma: no cover - 仅在 registry 不可用时触发
        logger.debug("读取 PROVIDER_REGISTRY 失败,实时型号走兜底: %s", type(exc).__name__)
    return {}


def _registry_realtime_model(provider_name: str) -> str:
    """该家的默认实时(双工)型号。"""
    spec = _registry_spec(provider_name)
    return str(spec.get("default_realtime_model") or _REALTIME_FALLBACK_MODEL.get(provider_name, ""))


def _registry_realtime_voice(provider_name: str, fallback: str) -> str:
    """该家的默认音色。阶跃的 realtime **必须**带 voice,所以这个值不能是空串。"""
    spec = _registry_spec(provider_name)
    return str(spec.get("default_realtime_voice") or fallback)


def _registry_realtime_api_version(provider_name: str) -> str:
    """Live API 的接口版本(仅 Gemini 用)。"""
    spec = _registry_spec(provider_name)
    return str(spec.get("realtime_api_version") or _REALTIME_FALLBACK_API_VERSION)


@dataclass(frozen=True)
class _Cloud:
    """云端的一家:在 PROVIDER_REGISTRY 里叫什么、钥匙在哪、没指定音色时用哪个、默认地址。"""

    registry: str
    keys: tuple
    voice: str
    #: 带 ``{model}``;Gemini 的钥匙在地址里,另带 ``{key}`` 和 ``{version}``。
    url: str


#: 云端实时语音(按分钟计费):面板里选了哪家才用哪家,填过它家的钥匙不算选了。
_CLOUDS: Dict[str, _Cloud] = {
    "openai_realtime": _Cloud("openai", ("OPENAI_API_KEY",), "alloy", "wss://api.openai.com/v1/realtime?model={model}"),
    "qwen_realtime": _Cloud(
        "qwen",
        ("QWEN_API_KEY", "DASHSCOPE_API_KEY"),
        "Tina",
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={model}",
    ),
    "gemini_live": _Cloud(
        "google",
        ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        "Puck",
        "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.{version}.GenerativeService."
        "BidiGenerateContent?key={key}",
    ),
    "step_realtime": _Cloud(
        "step", ("STEP_API_KEY",), "linjiajiejie", "wss://api.stepfun.com/v1/realtime?model={model}"
    ),
}


def _with_model(url: str, model: str) -> str:
    """自己填的阿里地址(业务空间专属的、新加坡的)通常不带型号,而它只认地址里的型号:补上。"""
    if not url or "model=" in url:
        return url
    return f"{url}{'&' if '?' in url else '?'}model={model}"


def _native_audio_on() -> bool:
    """B 档原生听/说是否已就绪。收口读 ``core.modality_capability``,不各处自己读环境变量。"""
    try:
        from core.modality_capability import _native_audio_serving_enabled as _gate

        return bool(_gate())
    except Exception:  # noqa: BLE001
        return _flag("GALAXY_NATIVE_AUDIO", False)


def native_realtime_url() -> str:
    """由本地全模态 server 的地址推导出 realtime 的 ws 地址;推不出返回 ""。

    为什么是"推导 + 去试",而不是等人确认协议
    ----------------------------------------
    本机跑着的全模态服务(地址在 ``GALAXY_MINICPM_SERVER_URL``,默认
    ``http://localhost:32550``)由人自己起。它到底有没有
    OpenAI 兼容的 realtime 端点,只有那台机器上才知道 —— 在这里猜没有意义,**编造帧
    协议更是错的**。

    但"不确定"不等于"什么都不能做":这条链路上的失败是**安全且已被处理**的 ——
    ``open_duplex_session()`` 连不上会返回 None,``voice_loop`` 收到 None 就回落回合制,
    而回合制现在听/说都走原生(见 ``core.modality_bridge.transcribe_pcm`` 与
    ``speech_output`` 的原生后端)。所以最坏情况是"没拿到流式,但仍然全原生",不是坏掉。

    于是这里的做法是:**自动去试一次**。试通了就是真流式双工,试不通就安静退回原生回合
    制,并在日志里说清下一步怎么办。两种服务器都覆盖到了,一行协议也没有编。

    可调:

    * ``GALAXY_NATIVE_REALTIME_PATH`` —— 路径不是 ``/v1/realtime`` 时改这里;
    * ``GALAXY_REALTIME_URL`` —— 整个地址自己给(优先级最高,本函数就不参与了);
    * 若该 server 用的是**自己的帧格式**而非 OpenAI 兼容,那就不是改地址能解决的,需要
      按 ``ProtocolAdapter`` 再写一个适配器(6 个方法,不碰传输层)。
    """
    try:
        from core.native_modal import _server_url  # 复用同一个地址来源,避免两处漂移

        base = (_server_url() or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("取本地 server 地址失败: %s", exc)
        return ""
    if not base:
        return ""
    path = (os.getenv("GALAXY_NATIVE_REALTIME_PATH") or _NATIVE_REALTIME_PATH_DEFAULT).strip()
    if not path.startswith("/"):
        path = "/" + path
    scheme_map = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}
    try:
        from urllib.parse import urlsplit

        from core.url_redaction import normalise_base_url

        # 必须先补 scheme 再 urlsplit。原先这里写的是 `parts.netloc or parts.path`,想着
        # 「允许 localhost:32550 这种没有 scheme 的写法」—— 那是错的:
        #
        #   urlsplit("localhost:32550")  → scheme='localhost'  netloc=''  path='32550'
        #
        # 于是主机名整个丢掉,推出来的是 ws://32550/v1/realtime。而 192.168.1.7:9000 因为
        # 点分数字不是合法 scheme,反倒落进 path 里侥幸可用 —— 同一类输入两种行为,坏掉的
        # 恰好是最常见的那种写法。这个地址是用户在面板里手填的,填不带 scheme 很正常。
        parts = urlsplit(normalise_base_url(base))
        if not parts.netloc:
            return ""
        scheme = scheme_map.get((parts.scheme or "http").lower(), "ws")
        return f"{scheme}://{parts.netloc}{path}"
    except Exception as exc:  # noqa: BLE001
        logger.debug("推导本地 realtime 地址失败: %s", exc)
        return ""


def _answers(url: str, timeout: float = 0.5) -> bool:
    """这个地址上现在有没有服务在应答(只试 TCP 能不能连上,不发任何协议帧)。"""
    import socket
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
        with socket.create_connection((parts.hostname or "", port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


# 脱敏助手已移到 core/url_redaction.py —— 它不是语音特有的:nats_bus / credential_vault
# 同样需要(那两处的 URL 才是真·唯一鉴权通道)。让它们 import 语音模块显然不对,而各自
# 再抄一份就会重演"复制粘贴的助手修一处修不到其它处"(本仓库刚因 5 份逐字相同的 _flag()
# 吃过一次亏)。这里保留同名再导出,既有调用点与测试一行不用改。
from core.url_redaction import safe_endpoint  # noqa: E402,F401


def is_local_endpoint(url: str) -> bool:
    """这个 realtime 端点是不是**本机/本网**的服务(因而不需要云端 API key)。

    为什么需要这个判断
    ------------------
    ``from_env()`` 原先无条件要求 key,拿不到就返回 None 并告警"缺少 API key"。但本地
    服务根本没有 key 这个概念 —— 本机的全模态服务(默认 ``localhost:32550``)在跑时:

        GALAXY_REALTIME_URL=ws://localhost:32550/...   # 指向本地
        GALAXY_NATIVE_AUDIO=1                          # 原生听/说已就绪
        (没有云端 key)

    旧逻辑一律判"缺 key → 退回回合制",于是**本地服务配好了也起不来**,而且日志把人引去
    配云端 key —— 那是完全无关的一件事。这是纯逻辑错误,与任何 provider 的协议无关。

    判据取"回环 / 私网 / .local",也就是"这台机器或这个局域网里的服务"。刻意**不**用
    "只要显式设了 URL 就免 key":那样会把指向云端的自定义 URL 也放过去,拿空 key 建连换
    一个 401,反而更难查。
    """
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url).hostname or "").strip().lower()
    except Exception as exc:  # noqa: BLE001 —— URL 畸形不该让调用方崩
        logger.debug("解析 realtime URL 失败(按非本地处理): %s", exc)
        return False
    if not host:
        return False
    if host in ("localhost", "::1") or host.endswith(".local"):
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback or ipaddress.ip_address(host).is_private
    except ValueError:
        return False  # 不是 IP 字面量,又不在上面的名字里 → 当作远端


#: 「自动开启了计费链路」这句话只说一次。放模块级而不是每次调用都打：
#: duplex_enabled() 在语音循环启动路径上会被问好几次，每次刷一条就成了噪音，
#: 而噪音等于没说。
_metered_notice_said = False


def _notice_metered_once(cap: Any) -> None:
    """在用按量计费的链路时，如实说一次。"""
    global _metered_notice_said
    if _metered_notice_said:
        return
    _metered_notice_said = True
    logger.warning(
        "双工语音用的是面板里选的云端实时语音(%s)——按分钟计费。不想花这个钱就把「全双工语音服务商」改回自动。",
        getattr(cap, "source", "cloud_realtime"),
    )


def duplex_enabled() -> bool:
    """双工语音是否启用 —— 三态：显式开 / 显式关 / **未设置时按档位能力自动判定**。

    原先固定读 env 且默认关，于是装了能力也用不上。判据在
    :mod:`core.voice_duplex_capability`，这里不复述。显式开时**不再问能力**：
    用户明说要试就去试，连不上由 ``from_env``/``connect`` 各自记原因并回落回合制。

    自动只用不花钱的(本机的全模态服务、本机自己拼的)；云端实时语音按分钟计费，面板里选了才用，
    用的时候 ``_notice_metered_once`` 在日志里说一次。不想要双工就设 ``GALAXY_VOICE_DUPLEX=0``。
    """
    raw = (os.environ.get("GALAXY_VOICE_DUPLEX") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    # 延迟导入:能力模块反过来要用本模块的 DuplexSessionConfig / is_local_endpoint。
    from core.voice_duplex_capability import duplex_capability

    cap = duplex_capability()
    if cap.available and cap.metered:
        _notice_metered_once(cap)
    return bool(cap.available)


def ducking_enabled() -> bool:
    """用户开口时是否压低音量(而不是立刻掐断)。双工路径默认开启。

    默认开启的理由:立刻掐断在用户只是"嗯"了一声时是错的,而压音是**非承诺性**的 ——
    先压低(低延迟、听感自然),等最终转写到了再决定是真打断还是继续说。
    """
    return _flag("GALAXY_VOICE_DUCKING", "1")


def duck_gain() -> float:
    """压音时的增益(0~1)。默认 0.25(约 −12 dB):明显压下去但仍听得见。

    走 ``config_flags.num`` —— 它做的正是这里原先手写的三件事:空值视同未设置、非法值
    告警并退回默认、按 lo/hi 夹紧。这是那次「合并 7 份重复助手」漏掉的第 8 份:当时收敛了
    5 个 ``_flag`` 和 2 个 ``_num``,这一个因为不叫 ``_num`` 而躲过了搜索。
    """
    return _num("GALAXY_VOICE_DUCK_GAIN", 0.25, lo=0.0, hi=1.0)


@dataclass
class DuplexSessionConfig:
    """双工会话参数。

    ``api_key`` 刻意**不**带默认值也不从这里读环境变量 —— 由 ``from_env`` 统一负责,
    避免出现"某处忘了传 key 就静默用了空字符串去建连"。
    """

    url: str
    api_key: str
    #: 默认实时型号。**从 PROVIDER_REGISTRY 现取**,不写死字面量。
    #:
    #: 这里原先硬写着 ``"gpt-4o-realtime-preview"``,而 registry 里 OpenAI 的
    #: ``default_realtime_model`` 早已是 ``"gpt-realtime"``,_REALTIME_FALLBACK_MODEL
    #: 里的兜底也是 ``"gpt-realtime"`` —— 三处口径两个值。
    #:
    #: 它一直没出事,只因为 ``from_env()`` 每条分支都显式传 model,这个默认值在生产
    #: 路径上从来没被取到过。但那是**碰巧**:任何人直接
    #: ``DuplexSessionConfig(url=…, api_key=…)`` 建一个配置(测试、脚本、将来某条新
    #: 调用路径),拿到的就是一个 registry 不认账的型号,而
    #: ``scripts/verify_provider_apis.py`` 的漂移守卫只比对 registry,照样发现不了。
    #:
    #: 用 default_factory 现取而不是模块级常量:registry 是唯一权威,改那边这边自动跟。
    model: str = field(default_factory=lambda: _registry_realtime_model("openai"))
    voice: str = "alloy"
    sample_rate: int = 16000
    instructions: str = ""
    #: 服务端 VAD 的静音判定阈值(毫秒)。双工下回合边界由服务端判,不再靠本地攒够时长。
    silence_ms: int = 500

    #: provider 名(决定用哪个 ProtocolAdapter)
    provider: str = "openai_realtime"

    #: 声明给模型的工具(``{"name", "description", "parameters": JSON Schema}``)。空 = 不声明。
    #: 只有手表通话、且接口会调工具时才填(见 ``core.voice_call_agent``);其余由智能体旁听。
    tools: List[Dict[str, Any]] = field(default_factory=list)

    #: 断线重连时带上,接着上次说(见 ``ProtocolAdapter.resume_handle``)。
    resume_handle: str = ""
    #: 对面是自建的兼容服务(说的是平铺的旧形状),不是 OpenAI 官方。None = 看地址是不是本机 / 内网。
    self_hosted: Optional[bool] = None

    def __post_init__(self) -> None:
        if self.self_hosted is None:
            self.self_hosted = is_local_endpoint(self.url)

    @classmethod
    def from_env(cls, *, probe: bool = False, omni: bool = True) -> Optional["DuplexSessionConfig"]:
        """从配置构造;缺 key 或缺 url 时返回 None 并**说明缺什么**。

        返回 None 而不是抛异常:双工默认关闭,缺配置是预期情形而非错误。但原因要能
        从日志里看到 —— 否则"开了开关却没生效"完全无从排查。

        ``probe=True`` 把解释性日志降到 debug:能力探针拿本函数问"能不能建连",那种
        场合下"缺 key"是在问问题而不是出故障,按 WARNING 报既吵又不准确。

        用哪家由 ``GALAXY_REALTIME_PROVIDER`` 定;没定就只用不花钱的:本机的全模态服务在应答就用它
        (``omni=False`` = 刚试过,没连上),否则用本机自己拼的(``core.voice_local_talk``)。
        填过某家的通用钥匙不算选了它 —— 那多半是给智能体做事用的,实时语音按分钟计费,不能顺带就开了。

        密钥为什么不用 ``os.getenv``
        ----------------------------
        原先这里是 ``os.getenv("GALAXY_REALTIME_API_KEY") or os.getenv("OPENAI_API_KEY")``,
        有两个真问题:

        1. **只覆盖第三层。** 本仓库解析云端 key 的权威顺序是
           面板/Dashboard → CredentialVault → 环境变量;裸 ``os.getenv`` 跳过前两层。
           ``GALAXY_SECRET_BACKEND=vault`` 时 key 只在 vault 里,双工层会直接瞎掉,
           而系统其余部分照常工作 —— 这种"只有一处瞎了"最难排查。
        2. **不过滤占位符。** ``main.py`` 启动时会把 ``.env``(含
           ``your_openai_api_key_here`` 这种未编辑模板)灌进 ``os.environ``。于是双工层
           把模板文字当真 key,拿去连 ``wss://api.openai.com/v1/realtime``,换来一个
           401 —— 而正确行为是认出"这不是真 key",安静退回回合制。路由器一直是过滤的
           (``PLACEHOLDER_PREFIXES``),只有这里漏了。

        现在统一走 ``core.secret_resolution.resolve_secret()``,与路由器同序、共用同一份
        占位符判据。**非密钥项**(provider/url/model/voice)仍读环境变量:它们不是
        secret,面板保存后会经 ``main.py`` 注回 ``os.environ``,没有 vault 那一层。
        """
        from core.secret_resolution import resolve_secret

        _say = logger.debug if probe else logger.info
        _warn = logger.debug if probe else logger.warning

        # configured_url 是**用户配的那个值本身**,下面永远不会被重新赋值。
        # url 会:Gemini 那一家的地址里带着 key。所以凡是要**打日志**的地方一律用 configured_url,
        # 绝不用 url —— 详见下面本地分支处的说明。
        configured_url = (os.getenv("GALAXY_REALTIME_URL") or "").strip()
        own_key = resolve_secret("GALAXY_REALTIME_API_KEY")
        chosen = (os.getenv("GALAXY_REALTIME_PROVIDER") or "").strip()
        if local_only() and not (configured_url and is_local_endpoint(configured_url)):
            return cls._free(omni=omni and chosen != "local_talk", say=_say, warn=_warn)
        if chosen and chosen not in _CLOUDS:
            get_adapter(chosen)  # 不认识的名字照旧明说,不悄悄换成别家
        if chosen == "local_talk" or not (chosen or own_key or configured_url):
            return cls._free(omni=omni and not chosen, say=_say, warn=_warn)
        # 实时语音专用的钥匙、自己填的地址,也算选了;说不出是哪家,按 OpenAI 算
        provider = chosen or "openai_realtime"
        cloud = _CLOUDS[provider]
        # 专用键优先于通用键:专门给双工配的那把先用,没配才退回该家的通用 key。
        key = own_key or resolve_secret(*cloud.keys)
        model = (os.getenv("GALAXY_REALTIME_MODEL") or "").strip() or _registry_realtime_model(cloud.registry)
        voice = (os.getenv("GALAXY_REALTIME_VOICE") or "").strip() or _registry_realtime_voice(
            cloud.registry, cloud.voice
        )
        missing = f"GALAXY_REALTIME_API_KEY 或 {cloud.keys[0]}"
        url = configured_url
        if provider == "qwen_realtime":
            url = _with_model(url, model)
        if not url and (key or "{key}" not in cloud.url):
            version = _registry_realtime_api_version(cloud.registry)
            url = cloud.url.format(model=model, key=key, version=version)

        if not key and is_local_endpoint(url):
            # 本地服务不需要 key。这条路径正是给本机的全模态服务(默认 localhost:32550)用的。
            #
            # 这里打的是 configured_url 而**不是** url,两层理由:
            #
            # 1. 数据流上 url 是被 key 污染过的(Gemini 分支 ?key={key}),而
            #    configured_url 只来自用户配的那个环境变量,从不由 key 拼成。我上一版写的是
            #    safe_endpoint(url) —— 以为脱敏函数就够了,CodeQL 照报(alert 1026)。它是
            #    对的:静态分析没有理由相信一个函数把密钥清干净了,把 secret 喂进一个"返回值
            #    会被打印"的函数,这条边只会更明显。这个道理我在 scripts/verify_provider_apis.py
            #    的注释里已经写过一遍,这次又犯了同一个错。正确做法是**让被打印的值根本不来自
            #    key**,而不是指望脱敏。
            # 2. 能走到这条分支就说明 url 来自 configured_url:key 为空时 Gemini 那支不会
            #    现拼(它要求 `not url and key`),OpenAI 那支拼出来的是 api.openai.com、不是
            #    本地地址。所以这两个值在此处本来就相等,用 configured_url 反而更直接。
            #
            # 仍然过 safe_endpoint:只留 scheme://host:port。运行期的实际风险是用户把
            # GALAXY_REALTIME_URL 设成 ws://gateway/rt?token=… 这种形式,那是真会泄的。
            _say(
                "双工语音:realtime 端点是本地服务(%s),无需 API key。",
                safe_endpoint(configured_url),
            )
            return cls(url=url, api_key="", model=model, voice=voice, provider=provider)

        if not key:
            # 区分"没填"与"填的是占位符" —— 后者用户以为自己配好了,不说清会白查很久。
            from core.secret_resolution import describe_source

            sources = {n: describe_source(n) for n in ("GALAXY_REALTIME_API_KEY", missing.split(" 或 ")[-1])}
            if "placeholder" in sources.values():
                _warn(
                    "双工语音:API key 是【未编辑的占位符模板】(%s),不是真密钥;"
                    "本次退回回合制语音链路。请在面板「模型」tab 填入真实 key。",
                    sources,
                )
            else:
                _warn("双工语音:缺少 API key(%s),本次退回回合制语音链路。", missing)
            return None
        return cls(url=url, api_key=key, model=model, voice=voice, provider=provider)

    @classmethod
    def _free(cls, *, omni: bool, say: Any, warn: Any) -> Optional["DuplexSessionConfig"]:
        """不花钱的那两种,先挑在应答的全模态服务。它说的是 OpenAI 兼容的 realtime 协议(见 native_realtime_url)。"""
        from core.voice_local_talk import local_config, why_not
        from core.voice_omni_talk import omni_config

        if omni and (own := omni_config()):
            return own
        derived = native_realtime_url() if omni and _native_audio_on() else ""
        missing = why_not()
        if derived and (missing or _answers(derived)):  # 自己拼的拼不起来时,没应答也去试一次:试不通是安全的
            say("双工语音:用本机的全模态服务(%s),不需要 key。", safe_endpoint(derived))
            voice = (os.getenv("GALAXY_REALTIME_VOICE") or "").strip() or _registry_realtime_voice("openai", "alloy")
            model = (os.getenv("GALAXY_REALTIME_MODEL") or "").strip() or _registry_realtime_model("openai")
            return cls(url=derived, api_key="", model=model, voice=voice)
        if missing:
            warn("双工语音:%s,本次用回合制语音。也可以在面板里选一家云端实时语音(按分钟计费)。", missing)
            return None
        return local_config()


# ── 协议适配(已拆到 core/voice_duplex_adapters.py)──────────────────────────
#
# 这里保留再导出,是为了让仓内既有的
# ``from core.voice_duplex_session import DuplexEvent / get_adapter / …`` 一行都不用改。
# 拆分的理由见那个模块的 docstring。
from core.voice_duplex_adapters import (  # noqa: E402,F401  (E402:贴着上面那段说明;F401:这**就是**再导出)
    _ADAPTERS,
    DuplexEvent,
    DuplexEventType,
    GeminiLiveAdapter,
    OpenAIRealtimeAdapter,
    ProtocolAdapter,
    QwenRealtimeAdapter,
    StepRealtimeAdapter,
    get_adapter,
)

#: 本模块对外的名字,含上面那批再导出的。写出来,静态检查与 ``import *`` 才知道
#: 它们是**有意**留在这里的,而不是忘了删的死导入。
__all__ = [
    "DuplexEvent",
    "DuplexEventType",
    "DuplexSession",
    "DuplexSessionConfig",
    "GeminiLiveAdapter",
    "OpenAIRealtimeAdapter",
    "PcmPlayer",
    "ProtocolAdapter",
    "QwenRealtimeAdapter",
    "StepRealtimeAdapter",
    "duplex_enabled",
    "get_adapter",
    "open_duplex_session",
    "open_realtime",
]

# ── 会话 ─────────────────────────────────────────────────────────────────────


class DuplexSession:
    """一条持续开着的双工语音会话。

    用法::

        sess = DuplexSession(cfg)
        await sess.connect()
        await sess.send_audio(pcm16_bytes)      # 可以一直调,不阻塞下行
        async for ev in sess.events():
            ...
        await sess.close()

    上行与下行是**两个独立的协程**:下行有一个常驻读循环把帧解码后塞进队列,上行直接
    发送。这样"边说边听"在实现上才真的成立 —— 如果上行要等下行读完一帧,那还是回合制。
    """

    def __init__(self, config: DuplexSessionConfig, adapter: Optional[ProtocolAdapter] = None) -> None:
        self.config = config
        # 适配器按 config.provider 选 —— 写死默认值会让 GALAXY_REALTIME_PROVIDER
        # 形同虚设:用户以为在用 Gemini,实际发的是 OpenAI 的帧。
        self.adapter = adapter or get_adapter(config.provider)
        self._ws: Any = None
        self._reader: Optional[asyncio.Task] = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=_EVENT_QUEUE_MAX)
        self._connected = False
        self._closing = False
        # 观测
        self.frames_sent = 0
        self.frames_received = 0
        self.events_emitted = 0
        self.events_dropped = 0
        self.bytes_uplinked = 0
        #: 上行的**画面**帧数。与 bytes_uplinked 分开计:一条会话同时走音频和视频时,
        #: "发了多少字节"回答不了"画面到底有没有在送"。
        self.frames_uplinked = 0
        self.last_error = ""
        self._resample = _Resampler(config.sample_rate, self.input_rate)
        self._answered = asyncio.Event()  # 对方认了配置 / 报错 / 断开,三者先到的那个
        self._refused = False  # 配置没被接受
        #: 对方正在生成一段回答。没在生成时发「停下」只会换回一条报错。
        self.responding = False
        self.answers = 0  # 对方开始过几段回答
        self._dropped = 0  # 叫停的是第几段:它已经在路上的剩余部分不要了
        self._ears: Any = None  # 对面不给人那句话的文字时,自己听写(core.voice_duplex_transcript)

    @property
    def input_rate(self) -> int:
        return int(self.adapter.input_rate)

    @property
    def output_rate(self) -> int:
        """下行音频的采样率 —— 播放器要按它开,不是按麦克风的。"""
        return int(self.adapter.output_rate)

    @property
    def closed_by_us(self) -> bool:
        return self._closing

    # ── 生命周期 ──────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        """建连、下发会话配置、等对方认。返回是否成功;失败时如实记录原因,不抛出。

        「连上了」不等于「能用」:key 没额度、型号不对、协议过期,都是连上之后才回一条报错再断开。
        那时已经按双工启动了,回合制就没机会接手 —— 对它说话从此没有反应。所以等到对方确认才算成功。
        """
        if self._connected:
            return True
        try:
            import websockets
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"websockets_missing: {exc}"
            logger.warning("双工会话不可用(缺 websockets): %s", exc)
            return False
        try:
            self._ws = await websockets.connect(
                self.config.url,
                additional_headers=self.adapter.headers(self.config),
                max_size=16 * 1024 * 1024,
            )
            await self._send_json(self.adapter.session_update(self.config))
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"connect_failed: {exc}"
            logger.warning("双工会话建连失败,退回回合制语音: %s", exc)
            await self._hard_close()
            return False

        self._connected = True
        self._closing = False
        self._reader = asyncio.ensure_future(self._read_loop())
        _BACKGROUND_TASKS.add(self._reader)
        self._reader.add_done_callback(_BACKGROUND_TASKS.discard)
        try:
            await asyncio.wait_for(self._answered.wait(), timeout=self.adapter.confirm_s)
        except asyncio.TimeoutError:  # 有的自建服务不回确认:连接还在就照用
            logger.info("双工:%s 没有回会话确认,连接还在,照用", self.adapter.name)
        if not self._connected or self._refused:
            logger.warning("双工会话没谈成,退回回合制语音: %s", self.last_error or "对方断开")
            await self.close()
            return False
        if not self.adapter.transcribes_user:
            from core.voice_duplex_transcript import OwnEars

            self._ears = OwnEars(self.config.sample_rate, self._emit)
        logger.info("双工语音会话已建立(%s, model=%s)", self.adapter.name, self.config.model)
        return True

    async def close(self) -> None:
        """关闭会话。幂等、永不抛出。"""
        self._closing = True
        self._connected = False
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._ears is not None:
            self._ears.close()
        await self._hard_close()
        await self._emit(DuplexEvent(DuplexEventType.SESSION_CLOSED))

    async def _hard_close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            await ws.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("关闭双工连接失败(忽略): %s", exc)

    @property
    def connected(self) -> bool:
        return self._connected

    # ── 上行 ──────────────────────────────────────────────────────────────

    async def _send_json(self, payload: Dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            self.frames_sent += 1
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"send_failed: {exc}"
            logger.debug("双工上行发送失败: %s", exc)
            return False

    async def send_audio(self, pcm16: bytes) -> bool:
        """上行一块 16-bit PCM。

        调用方**应当**送已经过 AEC 的音频:双工下这些字节会实时进模型,不做回声消除
        等于让模型一直听见自己在说话(比回合制更严重 —— 回合制下那段音频最终会被丢掉)。
        """
        if not pcm16 or not self._connected:
            return False
        ok = await self._send_json(self.adapter.audio_frame(self._resample(pcm16)))
        if ok:
            self.bytes_uplinked += len(pcm16)
            if self._ears is not None:
                self._ears.hear(pcm16)
        return ok

    def supports_video_uplink(self) -> bool:
        """这条会话的 provider 收不收视频帧。

        **先问再采**:摄像头采集是有代价的(功耗、带宽、隐私提示),在一条根本不收视频的
        会话上开采集,是白烧电还打一次不必要的权限弹窗。所以把它做成一个能提前问的事实,
        而不是"发了才知道被丢掉"。
        """
        return self.adapter.video_frame(b"\x00") is not None

    async def send_video_frame(self, jpeg: bytes, mime: str = "image/jpeg") -> bool:
        """上行一帧画面(JPEG)。

        返回 False 有**两种**原因,都会写进 ``last_error``,不会静默:

        * ``video_unsupported_by_<provider>`` —— 这家双工接口不收画面。Gemini Live 收
          (``realtimeInput.video``),OpenAI Realtime 收(对话里的 ``input_image``);阶跃的文档里没有。
        * 会话没连上 / 发送失败 —— 与 ``send_audio`` 同路。

        帧率、分辨率、编码由调用方决定。这里只管把一帧送出去。
        """
        if not jpeg:
            return False
        if not self._connected:
            return False
        if not self.supports_video_uplink():
            self.last_error = f"video_unsupported_by_{self.adapter.name}"
            logger.debug("双工会话:%s 不支持视频上行,该帧未发送", self.adapter.name)
            return False
        fitted = await asyncio.to_thread(self.adapter.fit_picture, jpeg, mime)
        if fitted is None:
            return False
        ok = await self._send_json(self.adapter.video_frame(*fitted))
        if ok:
            self.frames_uplinked += 1
        return ok

    async def send_text(self, text: str) -> bool:
        """上行一段文字(供面板/键盘输入与语音共用同一条会话)。"""
        if not text or not self._connected:
            return False
        ok = True
        for frame in self.adapter.text_frame(text):
            ok = await self._send_json(frame) and ok
        return ok

    @property
    def supports_tools(self) -> bool:
        return bool(self.adapter.supports_tools)

    async def send_tool_result(self, call_id: str, name: str, output: Dict[str, Any]) -> bool:
        """把一次工具调用的结果交回模型(它据此接着说)。"""
        if not self._connected:
            return False
        ok = True
        for frame in self.adapter.tool_result_frames(call_id, name, output):
            ok = await self._send_json(frame) and ok
        return ok

    async def send_note(self, text: str) -> bool:
        """往对话里插一条系统消息并让模型开口 —— 后台做完的事、智能体要问人的话都走这里。"""
        if not text or not self._connected:
            return False
        ok = True
        for frame in self.adapter.note_frames(text):
            ok = await self._send_json(frame) and ok
        return ok

    async def interrupt(self, answer: Optional[int] = None) -> bool:
        """barge-in:让**服务端**停止当前回复(给了 ``answer`` 就只停那一段;它已经换成新的回答了就不动)。

        与回合制的 ``interrupt_speech()`` 有本质区别:那个只停本地播放器,模型那边还在
        继续生成(token 照烧、上下文照涨)。双工下必须让服务端也停。
        """
        if not self._connected or not self.is_answering(self.answers if answer is None else answer):
            return False
        self._dropped = self.answers
        frame = self.adapter.interrupt_frame()
        return await self._send_json(frame) if frame is not None else True

    def is_answering(self, answer: int) -> bool:
        """第 ``answer`` 段回答是不是还在生成。"""
        return self.responding and self.answers == answer

    def _begin(self) -> None:
        if not self.responding:
            self.responding = True
            self.answers += 1

    def _keep(self, ev: DuplexEvent) -> bool:
        """跟踪「对方在不在回答」;叫停之后那一句剩下的部分返回 False(不要了)。"""
        kind = ev.type
        if kind in (DuplexEventType.ASSISTANT_AUDIO_DELTA, DuplexEventType.ASSISTANT_TEXT_DELTA):
            self._begin()
            ev.answer = self.answers
            return self.answers != self._dropped
        ev.answer = self.answers
        if kind is DuplexEventType.RESPONSE_STARTED:
            self._begin()
            return False
        if kind is DuplexEventType.RESPONSE_DONE or ev.interrupted:
            self.responding = False
        elif kind is DuplexEventType.ERROR:
            self._refused = self._refused or not self._answered.is_set()
            self._answered.set()
        elif kind is DuplexEventType.SESSION_OPEN and (ev.raw or {}).get("type") != "session.created":
            self._answered.set()  # session.created 是一连上就有的,不代表配置被接受
        return True

    # ── 下行 ──────────────────────────────────────────────────────────────

    async def _emit(self, ev: DuplexEvent) -> None:
        """把事件塞进队列。满了丢**最旧**的 —— 过期音频块没有价值,而阻塞上行会毁掉
        实时性。丢弃有计数,不静默。"""
        try:
            self._queue.put_nowait(ev)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
                self.events_dropped += 1
                self._queue.put_nowait(ev)
            except Exception:  # noqa: BLE001
                self.events_dropped += 1
                return
        self.events_emitted += 1

    async def _read_loop(self) -> None:
        """常驻下行读循环:收帧 → 解码 → 入队。与上行完全解耦。"""
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                self.frames_received += 1
                try:
                    msg = json.loads(raw)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("双工下行帧不是合法 JSON(忽略): %s", exc)
                    continue
                if not isinstance(msg, dict):
                    continue
                for ev in self.adapter.decode_all(msg):
                    if not self._keep(ev) or self._ears is not None and not self._ears.keep(ev):
                        continue
                    if ev.type is DuplexEventType.ERROR:
                        self.last_error = ev.error
                        logger.warning("双工会话服务端报错: %s", ev.error)
                    # 把 AI 说出口的文字登记进反自激励门 —— 双工下同样需要:AEC 消不掉
                    # 非线性残余回声,残余转写出来后仍要能判出"这是我自己说的"。
                    if ev.type is DuplexEventType.ASSISTANT_TEXT_DELTA and ev.text:
                        self._note_spoken(ev.text)
                    await self._emit(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not self._closing:
                self.last_error = f"read_loop: {exc}"
                logger.warning("双工下行读循环异常结束: %s", exc)
        finally:
            self._connected = False
            self._answered.set()
            if not self._closing:
                # 服务端**正常**关闭连接时,上面的 async for 会安静地结束、不抛异常。
                # 若这里什么都不做,后果是完全静默的:上行的 send_audio 从此每次返回
                # False(没人看返回值),用户的声音再也传不上去;而下行消费方还在
                # await 一个永远不会再有事件的队列上,任务就此挂死。症状是"助手突然
                # 不理人了",日志里一点线索都没有。
                #
                # 所以:升 WARNING,并**补发** SESSION_CLOSED —— 消费方靠它退出循环。
                self.last_error = self.last_error or "server_closed_connection"
                logger.warning(
                    "双工会话已断开(服务端关闭连接),语音上行已失效。"
                    "已发出 SESSION_CLOSED;调用方应重建会话或退回回合制。"
                )
                try:
                    await self._emit(DuplexEvent(DuplexEventType.SESSION_CLOSED))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("补发 SESSION_CLOSED 失败(忽略): %s", exc)

    @staticmethod
    def _note_spoken(text: str) -> None:
        try:
            from core.voice_echo_guard import note_utterance

            note_utterance(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("双工:登记已说出口文本失败(非致命): %s", exc)

    async def events(self) -> AsyncIterator[DuplexEvent]:
        """异步迭代下行事件,直到会话关闭。"""
        while True:
            ev = await self._queue.get()
            yield ev
            if ev.type is DuplexEventType.SESSION_CLOSED:
                return

    async def next_event(self, timeout: Optional[float] = None) -> Optional[DuplexEvent]:
        """取一条事件;超时返回 None。供不想用异步迭代的调用方。"""
        try:
            if timeout is None:
                return await self._queue.get()
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    # ── 观测 ──────────────────────────────────────────────────────────────

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self._connected,
            "adapter": self.adapter.name,
            "model": self.config.model,
            "frames_sent": self.frames_sent,
            "frames_received": self.frames_received,
            "events_emitted": self.events_emitted,
            "events_dropped": self.events_dropped,
            "bytes_uplinked": self.bytes_uplinked,
            "video_frames_uplinked": self.frames_uplinked,
            "video_uplink_supported": self.supports_video_uplink(),
            "queue_depth": self._queue.qsize(),
            "last_error": self.last_error or None,
        }


async def open_duplex_session(
    config: Optional[DuplexSessionConfig] = None,
    adapter: Optional[ProtocolAdapter] = None,
) -> Optional[DuplexSession]:
    """按环境配置建立一条双工会话;不可用时返回 None(调用方退回回合制)。

    返回 None 的每种情形都有日志:开关没开、缺 key、建连失败 —— 否则"开了开关却没生效"
    完全无从排查。
    """
    if config is None:
        if not duplex_enabled():
            logger.debug("双工语音未启用(GALAXY_VOICE_DUPLEX 未开),走回合制链路")
            return None
        config = DuplexSessionConfig.from_env()
        if config is None:
            return None
    if config.provider in ("local_talk", "omni_talk"):
        from core.voice_local_talk import LocalTalk
        from core.voice_omni_talk import OmniTalk

        sess: DuplexSession = (LocalTalk if config.provider == "local_talk" else OmniTalk)(config)
    else:
        sess = DuplexSession(config, adapter=adapter)
    if not await sess.connect():
        return None
    return sess


async def open_realtime(prepare: Callable[[DuplexSessionConfig], Any]) -> Optional[DuplexSession]:
    """按配置连上。``prepare`` 给配置加上说明和工具。没指定用哪家时,本机的全模态服务连不上就换本机自己拼的。"""
    cfg = DuplexSessionConfig.from_env()
    if cfg is None:
        return None
    prepare(cfg)
    session = await open_duplex_session(cfg)
    if session is not None or cfg.provider == "local_talk":
        return session
    if not local_only() and any(os.getenv(k) for k in ("GALAXY_REALTIME_PROVIDER", "GALAXY_REALTIME_URL")):
        return None  # 指定了就不悄悄换
    cfg = DuplexSessionConfig.from_env(omni=False)
    if cfg is None or cfg.provider != "local_talk":
        return None
    prepare(cfg)
    return await open_duplex_session(cfg)


def pcm16_from_float(samples: Any) -> bytes:
    """float32/float64 [-1,1] → 16-bit PCM 字节(上行格式)。

    限幅后再转,不做自动增益:溢出翻转会变成刺耳爆音,而且会污染模型的听觉输入。
    """
    import numpy as np

    arr = np.asarray(samples, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return b""
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


#: 供 VoiceLoop 在双工模式下把上行音频接过去的回调类型
UplinkHook = Callable[[bytes], Any]


# 下行播放器（本机扬声器）拆在 core/voice_duplex_player.py；这里再导出，既有的 import 不用改。
from core.voice_duplex_player import (  # noqa: E402,F401
    _DUCK_RAMP_MS,
    _PLAYER_BUFFER_SEC,
    PcmPlayer,
    _Resampler,
    float_from_pcm16,
)
