"""core/omni_engine.py — MiniCPM-o 5.5 的引擎:在不在、起停、在这台机器上跑不跑得动

5.5 是 35B 的混合专家模型,每秒只用到其中一小部分,所以 8 GB 显存也有机会边听边说:专家放内存,其余放显卡。
能这么跑它的是官方的 ``llama-omni-server``(OpenBMB/llama.cpp-omni)。它**只开实时对话这一个口**,没有普通的文字问答 ——
所以选了 5.5 之后,听、看、说归它(``core.voice_omni_talk``),文字和干活照旧归云端或 Ollama 里的那个模型。

它有两种开法,载入时就定了:只听、看、说;或者说着话自己把事交出去(引擎叫 FC 模式,每秒多算一格「不出声的」)。
后一种更吃力,所以也是在本机测过、跟得上而且真会交,才用它(:func:`tool_tokens`)。

* 引擎和权重由 ``scripts/setup_omni_talk.py`` 准备,并在本机真跑一遍测速;跟得上才算能用(:func:`ready`)。
* 选中它的档位一开就起,切走就停。没起来、起不来、跑着跑着跟不上:实时对话自动换回本机拼的那套,不会没声音。
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.llama_server import MOE_FLAG, LlamaServerProcess

logger = logging.getLogger("Galaxy.OmniEngine")

TAG = "openbmb/minicpm-o5.5"
REPO = "openbmb/MiniCPM-o-5_5-gguf"
#: 源码在哪、核对过的是哪一版。
SOURCE = "https://github.com/OpenBMB/llama.cpp-omni"
SOURCE_COMMIT = "2a346dfb9cfb4e173d2292b2b0af7e40d1228d3b"

MAIN = "MiniCPM-o-5_5-Q4_K_M.gguf"
#: 除了主模型还要哪些。引擎按主模型旁边的这几个目录自己找。
PARTS = (
    "audio/MiniCPM-o-5_5-audio-F16.gguf",
    "vision/MiniCPM-o-5_5-vision-F16.gguf",
    "tts/MiniCPM-o-5_5-tts-F16.gguf",
    "tts/MiniCPM-o-5_5-projector-F16.gguf",
    "token2wav-gguf/encoder.gguf",
    "token2wav-gguf/flow_matching.gguf",
    "token2wav-gguf/flow_extra.gguf",
    "token2wav-gguf/causal_hift.gguf",
    "token2wav-gguf/prompt_cache.gguf",
)

#: 全部专家都留在内存(层数给得比它有的多就是全部)。最省显存,也最稳。
ALL_EXPERTS = 99
#: 官方给 5.5 实时对话配的:先出声、窗口按容量滚动。
_ENV = {
    "OMNI_TTS_RETRY_FIRST": "1",
    "OMNI_O5_WINDOW_MODE": "capacity",
    "OMNI_O5_EAGER_PCM": "1",
    "OMNI_O5_AUDIO_GRACE_MS": "120",
    "OMNI_O5_REQUIRE_PROMPT_CACHE": "1",
    "OMNI_VOC_DEVICE": "gpu:0",
}
#: 载入二十多 GB 权重,第一次要一两分钟。
_LOAD_S = 600.0
#: 自己交事时,一秒里最多写多少个不出声的字(引擎自己的默认)。算得慢的机器按测出来的少给:写不完下一秒接着写。
TOOL_TOKENS = 45


def home() -> Path:
    """引擎的源码、编译结果、测速记录和日志都在这一个目录里。"""
    return Path.home() / ".galaxy" / "omni-engine"


def binary() -> str:
    """编译好的 ``llama-omni-server`` 在哪;没有就是空串。"""
    name = "llama-omni-server" + (".exe" if os.name == "nt" else "")
    for folder in ("build/bin/Release", "build/bin"):  # 前一个是 Windows 上 Visual Studio 编出来的位置
        if (home() / folder / name).is_file():
            return str(home() / folder / name)
    return shutil.which(name) or ""


def weights_dir() -> Path:
    from core.hf_ollama_import_fallback import gguf_cache_dir

    return Path(gguf_cache_dir(REPO))


def missing_weights() -> List[str]:
    return [p for p in (MAIN, *PARTS) if not (weights_dir() / p).is_file()]


def measured() -> Dict[str, Any]:
    """上次在这台机器上测速的结果;没测过是空的。"""
    try:
        return dict(json.loads((home() / "speed.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return {}


def record(result: Dict[str, Any]) -> None:
    from core.atomic_json import atomic_write_json

    home().mkdir(parents=True, exist_ok=True)
    atomic_write_json(home() / "speed.json", result, indent=2, ensure_ascii=False)


def installed() -> bool:
    return bool(binary()) and not missing_weights()


def ready() -> bool:
    """这台机器上能不能用它实时对话:引擎和权重都在,而且真测过、跟得上。"""
    return bool(measured().get("keeps_up")) and installed()


def talker_for(slot: Any, picked: Optional[str], now: str) -> str:
    """换档时听、看、说归谁。``slot`` 是那一档管这事的位,``picked`` 是点名要的,``now`` 是现在的。

    单模型档:点名了就是它;没点名,本机测过 5.5 跟得上就用 5.5,否则照旧。
    双模型档:现在的还能用就留着,不能就用默认 —— 不然它留在记录里,下次切回来时冒出来。
    """
    if slot is None:
        return ""
    if slot.role != "both":
        return now if slot.accepts(now) else slot.tag
    if picked:
        return picked if slot.accepts(picked) else ""
    return TAG if slot.accepts(TAG) and ready() else slot.tag


def _launch(argv: List[str]) -> Any:
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "engine.log", "wb") as log:
        proc = subprocess.Popen(  # noqa: S603 — 参数是这里自己拼的,没有 shell
            argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env={**_ENV, **os.environ}
        )
    (home() / "engine.pid").write_text(str(proc.pid), encoding="utf-8")
    return proc


def _clear_leftover() -> None:
    """后端上次是被强行关掉的:它起的引擎还占着显存,先收掉。"""
    import psutil

    try:
        old = psutil.Process(int((home() / "engine.pid").read_text(encoding="utf-8")))
        if "llama-omni-server" in old.name():  # 进程号会被别的程序重用
            old.terminate()
            old.wait(10)
    except (OSError, ValueError, psutil.Error):
        pass


def _make_room() -> None:
    """Ollama 里还开着的模型先请出显存:8 GB 放不下两个。下次有人用它,Ollama 自己会再载入。"""
    import httpx

    from core.ollama_endpoint import resolve_ollama_base_url

    base = resolve_ollama_base_url()
    try:
        with httpx.Client(timeout=10, trust_env=False) as ollama:
            for m in ollama.get(f"{base}/api/ps").json().get("models") or []:
                ollama.post(f"{base}/api/generate", json={"model": m.get("name"), "keep_alive": 0})
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.debug("没问到 Ollama(没开就不用管): %s", exc)


class OmniEngine:
    """跑着 5.5 的那个进程。起进程、看它活没活、收掉,都用现成的 :class:`~core.llama_server.LlamaServerProcess`。"""

    def __init__(self, n_cpu_moe: int = ALL_EXPERTS, threads: int = 0, tool_tokens: int = 0) -> None:
        self.n_cpu_moe = n_cpu_moe
        self.threads = threads or _cores()
        self.tool_tokens = tool_tokens
        self._server = LlamaServerProcess(model_id=TAG)
        self.loaded = False

    @property
    def error(self) -> str:
        return self._server.error

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self._server.port}/backend" if self.loaded and self._server.is_running else ""

    def start(self) -> bool:
        """起来并载入模型。会阻塞一两分钟。"""
        _clear_leftover()
        _make_room()
        more = ["-b", "2048", "-ub", "512", "-t", str(self.threads)]
        up = self._server.start(
            model_path=str(weights_dir() / MAIN),
            n_gpu_layers=99,
            n_ctx=16384,
            n_cpu_moe=self.n_cpu_moe,
            binary=binary(),
            supported_flags=frozenset({MOE_FLAG}),
            export_env=False,
            spawn=lambda argv: _launch(argv + more),
        )
        self.loaded = up and self._load()
        if not self.loaded:
            self.stop()
        return self.loaded

    def _load(self) -> bool:
        """服务起来了,模型还没载入:要它按「边听边说、自己出声」载入。以后每场对话都用这同一份,不再重载。"""
        import httpx

        want = {"media_type": 2, "duplex_mode": True, "use_tts": True, "fc_mode": self.tool_tokens > 0}
        want["output_dir"] = tempfile.gettempdir()
        try:
            r = httpx.post(
                f"http://127.0.0.1:{self._server.port}/v1/stream/omni_init", json=want, timeout=_LOAD_S, trust_env=False
            )
            if r.status_code == 200 and r.json().get("success"):
                return True
            self._server.error = f"模型没载入: {r.text[:300]}"
        except (httpx.HTTPError, ValueError) as exc:
            self._server.error = f"模型没载入: {exc or type(exc).__name__}"
        return False

    def stop(self) -> None:
        self.loaded = False
        self._server.stop()


def _cores() -> int:
    import psutil

    return max(2, psutil.cpu_count(logical=False) or 4)


# ── 跟着档位起停 ──────────────────────────────────────────────────────────────
_engine: Optional[OmniEngine] = None
_lock = threading.Lock()
#: 现在该不该开着。载入要一两分钟,中途切走档位,载完就不留它。
_wanted = False
#: 这次开机里它跟不上过:不再用,直到重新选一次。
_gave_up = ""


def talk_url() -> str:
    """现在能拿它实时对话的地址;没开、没载完、跟不上都是空串。"""
    return "" if _gave_up or _engine is None else _engine.url


def tool_tokens() -> int:
    """开着的这一个会不会自己把事交出去:一秒最多写多少个不出声的字,0 = 不会。"""
    return int(getattr(_engine, "tool_tokens", 0) or 0)


def does_simple_things() -> bool:
    """简单的电脑操作能不能交给它自己做:会自己交事,而且在这台机器上真测过它分得清哪些自己做。"""
    return tool_tokens() > 0 and bool(measured().get("does_simple_things"))


def follow(wanted: bool, *, again: bool = False, changed: Any = None) -> None:
    """档位要它就在后台起来(载好了叫一声 ``changed``),不要就停掉。反复叫没有副作用。

    ``again``:这是人重新选的。之前跟不上、没起来过,也再试一次。
    """
    global _wanted, _gave_up
    _wanted = wanted
    if again or not wanted:
        _gave_up = ""
    if not wanted:
        stop()
    elif _engine is None and not _gave_up:
        threading.Thread(target=_bring_up, args=(changed,), name="omni-engine", daemon=True).start()


def _bring_up(changed: Any) -> None:
    global _engine, _gave_up
    with _lock:
        if _engine is not None or _gave_up or not _wanted:
            return
        if not installed():
            logger.warning("选了 MiniCPM-o 5.5,但引擎或权重不在:运行 python scripts/setup_omni_talk.py")
            return
        best = measured()
        n, threads, tokens = (int(best.get(k) or 0) for k in ("n_cpu_moe", "threads", "tool_tokens"))
        engine = OmniEngine(n or ALL_EXPERTS, threads, tokens)
        logger.info("正在载入 MiniCPM-o 5.5(一两分钟);载好之前实时对话先用本机拼的那套")
        if not engine.start():
            _gave_up = engine.error
            logger.warning("MiniCPM-o 5.5 没起来(%s),实时对话用本机拼的那套。日志:%s", _gave_up, home() / "engine.log")
            return
        if not _wanted:
            engine.stop()
            return
        _engine = engine
    logger.info("MiniCPM-o 5.5 载好了:听、看、说由它来")
    if changed is not None:
        changed()


def give_up(why: str) -> None:
    """它在这台机器上跟不上了:停掉,把显卡让出来。重新选一次它会再试。"""
    global _gave_up
    _gave_up = why
    logger.warning("MiniCPM-o 5.5 %s,先停掉,实时对话换回本机拼的那套;在面板里重新选 B 档会再试", why)
    threading.Thread(target=stop, name="omni-engine-stop", daemon=True).start()


def stop() -> None:
    global _engine
    engine, _engine = _engine, None
    if engine is not None:
        engine.stop()


atexit.register(stop)
