"""装依赖这件事本身:装什么、从哪个源装、装不上时怎么说。

装什么只有一份名单:``requirements.txt``。什么时候装由 :mod:`launcher.first_run` 定(启动前看一眼,缺的补上)。
本模块不打印,只做事并返回 :class:`InstallResult`。

只用标准库:它跑的时候依赖还一个都没装。
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("Galaxy.Launcher.Deps")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 装的时候隔一会儿告诉调用方:(用了多少秒, 正在做什么)
Progress = Callable[[float, str], None]

#: pip 源候选。默认源排第一:尊重用户已配置的 ``pip.conf`` / 企业内网源。
_DEFAULT_PIP_INDEXES: Tuple[Optional[str], ...] = (
    None,  # 默认源
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/",
)


def pip_index_candidates() -> List[Optional[str]]:
    """pip 源候选列表。``GALAXY_PIP_INDEX`` 是一个 URL 就先用它、不通再换别的;是 ``default`` 就只用官方源。"""
    override = (os.environ.get("GALAXY_PIP_INDEX") or "").strip()
    if override.lower() == "default":
        return [None]
    if override:
        return [override, *(index for index in _DEFAULT_PIP_INDEXES if index != override)]
    return list(_DEFAULT_PIP_INDEXES)


def quickest_first(candidates: Sequence[Optional[str]]) -> List[Optional[str]]:
    """每个源同时问一下,谁先应答谁排前面;没应答的留在最后。

    只「不通才换」不够:国内连官方源往往是通的,只是慢 —— 上千 MB 会一直用它下完,轮不到镜像。
    自己给 pip 配过源的(``pip.conf``、``PIP_INDEX_URL``、``GALAXY_PIP_INDEX``)不排:那是人定的。
    """
    if len(candidates) < 2 or os.environ.get("GALAXY_PIP_INDEX", "").strip() or _pip_has_its_own_index():
        return list(candidates)
    took = _ask_each(candidates)
    return sorted(candidates, key=lambda index: took.get(index, float("inf")))


def someone_answers(candidates: Sequence[Optional[str]]) -> bool:
    """这几个源里有没有一个是通的:分清「网不通」和「这个包没有能装的版本」(pip 两种报的是同一句)。"""
    return bool(_ask_each(candidates))


def _ask_each(candidates: Sequence[Optional[str]], wait_s: float = 4.0) -> Dict[Optional[str], float]:
    took: Dict[Optional[str], float] = {}

    def _ask(index: Optional[str]) -> None:
        started = time.monotonic()
        try:
            url = (index or "https://pypi.org/simple").rstrip("/") + "/pip/"
            with urllib.request.urlopen(url, timeout=wait_s) as resp:  # noqa: S310 — 固定的几个 https 地址
                resp.read(1)
            took[index] = time.monotonic() - started
        except (OSError, ValueError):
            pass

    asking = [threading.Thread(target=_ask, args=(index,), daemon=True) for index in candidates]
    for thread in asking:
        thread.start()
    deadline = time.monotonic() + wait_s
    for thread in asking:
        thread.join(max(0.0, deadline - time.monotonic()))
    return dict(took)


def _pip_has_its_own_index() -> bool:
    if os.environ.get("PIP_INDEX_URL", "").strip():
        return True
    try:
        said = subprocess.run(
            [sys.executable, "-m", "pip", "config", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return "index-url" in (said.stdout or "")


#: electron 二进制镜像候选。
#: 每项是 (electron 二进制镜像 URL, 额外 npm 参数)。最后一项是**官方源**。
#:
#: 为什么第三项从空串改成了官方源的真实 URL
#: ----------------------------------------
#: 空串原本的含义是"什么都不设，让 npm 用默认值"。真跑之后发现这条路是**空的**：
#: ``electron/.npmrc`` 里钉着 ``electron_mirror=https://npmmirror.com/...``，
#: 不显式覆盖它就永远是那一个值 —— 于是"回退官方源"这一级实际上在**重跑第一级**。
#: 实测 ``npm config get electron_mirror``：设 ``ELECTRON_MIRROR=""`` 之后仍然返回
#: npmmirror。既然要回退，就得给出真实 URL 并用能压过 .npmrc 的方式传。
ELECTRON_MIRROR_ATTEMPTS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("https://npmmirror.com/mirrors/electron/", ()),
    ("https://registry.npmmirror.com/-/binary/electron/", ("--registry=https://registry.npmmirror.com",)),
    ("https://github.com/electron/electron/releases/download/", ()),
)

#: npm 网络重试参数。
NPM_NET_FLAGS: Tuple[str, ...] = (
    "--fetch-retries=5",
    "--fetch-retry-mintimeout=10000",
    "--fetch-retry-maxtimeout=120000",
    "--fetch-timeout=300000",
)


#: 缺了就起不全的模块:``import 名 -> pip 名``。装什么看 ``requirements.txt``,这份只用来**真 import 一遍**、
#: 把"装了但用不了"(少系统库、装坏了)的说出来。
CORE_MODULES: Dict[str, str] = {
    "fastapi": "fastapi",
    "pydantic": "pydantic",
    "httpx": "httpx",
    "uvicorn": "uvicorn",
    "starlette": "starlette",
    "dotenv": "python-dotenv",  # 缺了 .env 和存过的密钥一个都读不进来
    "python_multipart": "python-multipart",  # 缺了语音上传那几条接口整组挂不上
    "numpy": "numpy",
    "psutil": "psutil",
    "yaml": "pyyaml",
    "aiohttp": "aiohttp",
    "cryptography": "cryptography",
    "nats": "nats-py",
    "websockets": "websockets",
    "jsonschema": "jsonschema",  # 事件总线 schema 校验
    "huggingface_hub": "huggingface-hub",  # 本地模型 HF 下载 + Ollama 回退
    "tqdm": "tqdm",  # 模型下载进度条
    "ddgs": "ddgs",  # 不用密钥的网页搜索(core/web_search.py)；几 MB 的轮子
    "edge_tts": "edge-tts",  # TTS 默认引擎；缺了就是"回复出字、一句话不说"
    "sherpa_onnx": "sherpa-onnx",  # 本机听写首选(两个轮子共二十几 MB,不带 torch)；缺了退回慢几倍的 Whisper
    "opentelemetry.sdk": "opentelemetry-sdk",  # otel 默认开，得真装上才不是纸面开关
}

#: 语音这条路要用的。单列出来是因为它们缺了只少语音,不影响别的。
VOICE_MODULES: Dict[str, str] = {
    "sounddevice": "sounddevice",
    "webrtcvad": "webrtcvad-wheels",
    "faster_whisper": "faster-whisper",
}


def platform_core_modules() -> Dict[str, str]:
    """核心清单 + 按平台追加的高性能事件循环。

    Windows 默认 Proactor 循环开销大（真机：面板首开并发把循环拖出 10s 级冻结），
    winloop ≈5×；Linux/macOS 用 uvloop。装不上都自动退回默认循环，零风险。
    """
    mods = dict(CORE_MODULES)
    mods["winloop" if os.name == "nt" else "uvloop"] = "winloop" if os.name == "nt" else "uvloop"
    if os.name == "nt":
        # Windows 上抓系统播放声(回声消除的参考信号)只能靠它:官方 sounddevice 没有 WASAPI 回环。
        # 一个现成轮子(几百 KB),不像语音那几个要拉几百 MB —— 所以随启动补装,不再只在日志里
        # 教人 `pip install PyAudioWPatch`(所有者真机日志:每次开机两遍「系统播放声采集不可用」)。
        mods["pyaudiowpatch"] = "PyAudioWPatch"
    return mods


#: 唯一一份名单
REQUIREMENTS = PROJECT_ROOT / "requirements.txt"


def missing_requirements(path: Path = REQUIREMENTS) -> List[str]:
    """名单里这个 Python 还没装、或者版本不够的,原样给 pip 就能装。

    只看装没装(读安装记录),不 import:每次启动都要跑,几十毫秒。
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:  # 什么都还没装:用 pip 自己带的那份
        from pip._vendor.packaging.requirements import InvalidRequirement, Requirement  # type: ignore[no-redef]

    missing: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        if not line:
            continue
        try:
            need = Requirement(line)
        except InvalidRequirement:
            logger.warning("%s 里这一行认不出来: %s", path.name, line)
            continue
        if need.marker is not None and not need.marker.evaluate():
            continue
        need.marker = None
        try:
            if need.specifier.contains(version(need.name), prereleases=True):
                continue
        except (PackageNotFoundError, TypeError):  # TypeError:装到一半被打断,记录在、版本号没有
            pass
        missing.append(str(need))
    return missing


@dataclasses.dataclass(frozen=True)
class InstallResult:
    """一次安装尝试的结果。**诚实上报**：失败就是失败，不吞。"""

    ok: bool
    target: str
    """装的是什么（包名列表或 requirements 文件名）。"""

    index_used: Optional[str] = None
    """真正成功的那个源（``None`` = 默认源）。失败时是最后一个尝试过的。"""

    attempts: int = 0
    stderr_tail: str = ""
    """失败时的末尾输出（截断）。成功时为空。"""

    skipped_reason: str = ""
    """非空表示这次压根没跑（如 requirements 文件不存在）—— 与"跑了且成功"
    必须能区分开，否则"跳过"会被当成"装好了"。"""

    healed: str = ""
    """非空表示这次是**自愈之后**才装成功的，值是那一步做了什么
    （如 ``--ignore-installed PyYAML``）。要让用户知道"装上了，但动了点手脚"，
    而不是当成一次平平无奇的成功 —— 下次换台机器可能又会撞上。"""

    stopped_early: bool = False
    """失败不是网络造成的，所以**没有**把剩下的源试完。

    区分这两种失败对用户是有意义的：``attempts == len(candidates)`` 且本项为
    ``False`` 才是"三个源都不通"（该查网络）；本项为 ``True`` 说明换源不可能有用，
    该看 :attr:`stderr_tail` 里的真实原因。"""


#: pip 输出里"这是网络问题"的标志词。
#:
#: 用途和 :data:`launcher.shell.NETWORK_FAILURE_MARKERS` 一样，但词表不能共用：
#: 那份是 npm 的方言（``EAI_AGAIN`` / ``fetch failed``），这份是 pip 的
#: （``ProxyError`` / ``Read timed out`` / ``No matching distribution``）。
#:
#: 判据的意义：**只有网络类失败才值得换源**。实测踩到过一次 ——
#: ``pip install -r requirements-enhance.txt`` 在默认源上因为
#: "Cannot uninstall PyYAML 6.0.1, RECORD file not found（发行版装的）" 失败，
#: 换源当然还是同样失败，最后报给用户的却是"试了 3 个源都失败"，
#: 把人指向网络 —— 而真正要做的是 ``--ignore-installed PyYAML``。
NETWORK_FAILURE_MARKERS: Sequence[str] = (
    "ProxyError",
    "ConnectionError",
    "ConnectTimeout",
    "ReadTimeout",
    "Read timed out",
    "Temporary failure in name resolution",
    "Failed to establish a new connection",
    "Tunnel connection failed",
    "Connection broken",
    "No matching distribution found",
    "Could not find a version that satisfies",
    "SSLError",
    "CERTIFICATE_VERIFY_FAILED",
    "Network is unreachable",
    "超时",
)


def looks_like_network_failure(output: str) -> bool:
    """这段 pip 输出像不像网络问题（像 → 换源可能有救）。"""
    return any(marker in output for marker in NETWORK_FAILURE_MARKERS)


#: "这个包是发行版（apt/dnf）装的，pip 卸不掉"的签名。
#:
#: 形如::
#:
#:     ERROR: Cannot uninstall PyYAML 6.0.1, RECORD file not found.
#:            Hint: The package was installed by debian.
#:
#: 这在 Debian/Ubuntu 基础镜像上极其常见（PyYAML / setuptools / six 都可能中招），
#: 而且**一个包就能让整份 requirements 装不下去** —— 实测 requirements-enhance
#: 的 70 多个包全部因为 PyYAML 一个而回滚。
_DISTRO_OWNED_RE = re.compile(
    r"Cannot uninstall ([A-Za-z0-9._-]+)[^\n]*?RECORD file not found",
    re.IGNORECASE,
)


def distro_owned_blocker(output: str) -> Optional[str]:
    """从 pip 输出里认出"被发行版包挡住"的那个包名，认不出返回 ``None``。"""
    m = _DISTRO_OWNED_RE.search(output or "")
    return m.group(1) if m else None


#: 用不了也照样能跑的:系统自带的会顶上。值是给人看的一句「少了它怎样」
NICE_TO_HAVE: Dict[str, str] = {
    "winloop": "换成系统自带的了,功能一样,忙的时候慢些",
    "uvloop": "换成系统自带的了,功能一样,忙的时候慢些",
    "PyAudioWPatch": "外放时分不清哪些是自己放出来的声音",
}


def probe_missing(modules: Dict[str, str]) -> Dict[str, str]:
    """返回 ``modules`` 里 **import 不动**的那些包:pip 名 → 为什么(系统给的原话)。

    用**真 import**（``__import__``），不用 ``importlib.util.find_spec``
    ————————————————————————————————————————————————————————————
    ``find_spec`` 只查"找不找得到模块文件"，不执行模块顶层代码，看起来更轻更快。
    这里**不能**用它，因为本仓库有一个反例是写进 ``main.py`` 注释里的既定判断：

        ``sounddevice`` 的顶层 import 会**一并加载 PortAudio 原生库**，所以
        import 失败也能兜住"PortAudio 缺失"。

    换成 ``find_spec``，一台"装了 sounddevice 但系统没有 PortAudio"的机器会被
    判成"语音依赖齐全"，横幅打 ✓，而麦克风采集根本打不开 —— 正是那条注释记录
    的、已经修过一次的误导。

    换句话说：**能不能 import 起来**才是这里要问的问题，"文件在不在"不是。
    代价是模块顶层代码会真的执行一次，这是明知的取舍，不是疏忽。
    """
    missing: Dict[str, str] = {}
    for mod_name, pip_name in modules.items():
        try:
            __import__(mod_name)
        except Exception as exc:  # noqa: BLE001 — 任何原因导致 import 不起来都算缺
            missing[pip_name] = " ".join(str(exc).split())[:200] or type(exc).__name__
    return missing


def reinstall(names: Sequence[str]) -> InstallResult:
    """装过但用不了的(装到一半被打断、文件坏了),同一个版本重新下一份盖上去。"""
    from importlib.metadata import PackageNotFoundError, version

    def pinned(name: str) -> str:
        try:
            return f"{name}=={version(name)}"
        except (PackageNotFoundError, TypeError):
            return name

    return pip_install([pinned(name) for name in names], reinstall=True)


def _run_pip(
    cmd: Sequence[str],
    *,
    timeout: int,
    stream: bool,
    on_progress: Optional[Progress],
    log: Optional[Path],
) -> Tuple[int, str]:
    """跑一次 pip,返回(退出码, 说得清原因的那段输出)。"""
    try:
        if on_progress is not None:
            rc, lines = _run_streaming(
                cmd,
                cwd=PROJECT_ROOT,
                env=dict(os.environ),
                timeout=timeout,
                on_progress=on_progress,
                log=log,
                every_s=1.0,
            )
            errors = [line for line in lines if line.startswith("ERROR")]
            return rc, "\n".join(errors or lines[-5:])[-400:]
        if stream:
            # stdout 直通终端(进度可见);stderr 要捕获:pip 的 ERROR 行走的是它,不留住就只能说一句「都失败」
            proc = subprocess.run(
                cmd, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=timeout
            )
            if proc.returncode != 0 and proc.stderr:
                sys.stderr.write(proc.stderr)
                sys.stderr.flush()
        else:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
            )
        return proc.returncode, (proc.stderr or "")[-400:]
    except subprocess.TimeoutExpired:
        return 1, f"超时（{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def pip_install(
    packages: Sequence[str],
    *,
    timeout: int = 900,
    upgrade: bool = False,
    reinstall: bool = False,
    stream: bool = True,
    on_progress: Optional[Progress] = None,
    log: Optional[Path] = None,
    indexes: Optional[Sequence[Optional[str]]] = None,
) -> InstallResult:
    """逐个源候选安装,全部失败才返回失败。

    给了 ``on_progress`` 就一行都不上屏:隔一会儿告诉它(用了多久, pip 正在做什么),全部输出进 ``log``。
    """
    pkgs = list(packages)
    if not pkgs:
        return InstallResult(ok=True, target="", skipped_reason="没有要装的包")

    # --prefer-binary:最新版只有源码、上一版有现成轮子时用上一版,Windows 上多半没有编译器
    base = [sys.executable, "-m", "pip", "install", "--retries", "3", "--timeout", "60", "--prefer-binary"]
    base += ["--disable-pip-version-check", "--no-input"]
    if upgrade:
        base.append("--upgrade")
    if reinstall:  # 缓存里那份可能就是坏的
        base += ["--force-reinstall", "--no-deps", "--no-cache-dir"]
    base += pkgs

    candidates = list(indexes) if indexes is not None else pip_index_candidates()
    how = {"timeout": timeout, "stream": stream, "on_progress": on_progress, "log": log}
    last_err = ""
    blocked_retried = False
    for idx, index_url in enumerate(candidates):
        cmd = list(base)
        if index_url:
            host = index_url.split("//", 1)[-1].split("/", 1)[0]
            cmd += ["-i", index_url, "--trusted-host", host]
        rc, err = _run_pip(cmd, **how)  # type: ignore[arg-type]
        if rc == 0:
            return InstallResult(ok=True, target=", ".join(pkgs), index_used=index_url, attempts=idx + 1)
        last_err = err

        # 被发行版装的包挡住:只对认出来的那一个加 --ignore-installed,重试一次。
        # 不全局加 —— 那样 pip 不再卸载任何旧版本,留下一堆半新半旧的并存安装。
        blocker = distro_owned_blocker(err) if err and not blocked_retried else None
        if blocker:
            blocked_retried = True
            at = cmd.index("install") + 1
            rc, err = _run_pip([*cmd[:at], "--ignore-installed", blocker, *cmd[at:]], **how)  # type: ignore[arg-type]
            if rc == 0:
                return InstallResult(
                    ok=True,
                    target=", ".join(pkgs),
                    index_used=index_url,
                    attempts=idx + 1,
                    healed=f"--ignore-installed {blocker}",
                )
            last_err = err or last_err

        # 不是网络问题就别再换源了 —— 换源救不了它,只会白跑,然后把人指向网络。
        if last_err and not looks_like_network_failure(last_err):
            return InstallResult(
                ok=False,
                target=", ".join(pkgs),
                index_used=index_url,
                attempts=idx + 1,
                stderr_tail=last_err,
                stopped_early=True,
            )
    return InstallResult(
        ok=False,
        target=", ".join(pkgs),
        index_used=candidates[-1] if candidates else None,
        attempts=len(candidates),
        stderr_tail=last_err,
    )


#: 一行 npm 输出里,认得出"这是堆栈/噪音"的开头。这些**不往屏幕上放**,只进日志。
_NPM_NOISE_PREFIXES = (
    "npm error     at ",
    "npm error   code:",
    "npm error   path:",
    "npm error   requestPath:",
    "npm error }",
    "npm error {",
    "npm error       throw",
    "npm error       ^",
    "npm error node:internal",
)

#: 多久报一次"还在装"。npm 被管道接走之后自己几乎不打进度,
#: 沉默久了就又变成"看着像卡死"。
_HEARTBEAT_S = 10.0


def _run_streaming(
    argv: "Sequence[str]",
    *,
    cwd: Path,
    env: Dict[str, str],
    timeout: int,
    on_progress: Optional[Progress],
    log: Optional[Path] = None,
    every_s: Optional[float] = None,
) -> "Tuple[int, List[str]]":
    """跑一次 npm / pip,输出接管到管道:全部进日志(``log`` 给了就写进那个文件),屏幕上只给心跳。

    返回 ``(returncode, 输出末尾若干行)``。超时按失败处理并**收掉子进程** ——
    不收的话它还在后台接着装,而这边已经当它失败去试下一个镜像了。
    """
    proc = subprocess.Popen(  # noqa: S603 —— argv 由本函数组装,无 shell
        list(argv),
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    tail: "deque" = deque(maxlen=200)
    last_meaningful = ""

    def _pump() -> None:
        nonlocal last_meaningful
        assert proc.stdout is not None
        with open(log, "a", encoding="utf-8") if log is not None else contextlib.nullcontext() as kept:
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                tail.append(line)
                if kept is not None:
                    kept.write(line + "\n")
                else:
                    logger.debug("npm| %s", line)
                text = line.strip()
                if text and not text.startswith(_NPM_NOISE_PREFIXES):
                    last_meaningful = text[:120]

    reader = threading.Thread(target=_pump, name="installer-output", daemon=True)
    reader.start()

    beat_s = every_s or _HEARTBEAT_S
    started = time.monotonic()
    next_beat = started + beat_s
    while proc.poll() is None:
        now = time.monotonic()
        if now - started > timeout:
            proc.kill()
            proc.wait(timeout=10)
            tail.append(f"超时:{timeout} 秒没装完,已中止")
            break
        if on_progress is not None and now >= next_beat:
            on_progress(now - started, last_meaningful)
            next_beat = now + beat_s
        time.sleep(0.25)

    reader.join(timeout=5)
    return (proc.returncode if proc.returncode is not None else 1), list(tail)


def npm_failure_reason(lines: "Sequence[str]") -> str:
    """从 npm 的输出里挑出**一句**说得清原因的话。

    npm 失败时会打二十来行:``npm error code 1`` / 路径 / 完整 Node 堆栈 /
    ``A complete log of this run can be found in: …``。里面真正有用的通常只有
    ``npm error Error: …`` 那一行(它说了到底缺什么)。

    为什么需要这个:此前 ``npm install`` 完全不 capture,三个镜像候选轮换失败就是
    **同一段二十行堆栈原样打三遍**、六十多行糊满屏幕 —— 而前面 Phase 0/1 才刚
    一行一句排得整整齐齐。原文不该丢(进日志),但屏幕上只该留一句。
    """
    for line in lines:
        text = line.strip()
        if text.startswith("npm error Error:"):
            return text[len("npm error ") :].strip()
    for line in lines:
        text = line.strip()
        if text.startswith("npm error code "):
            return text[len("npm error ") :].strip()
    for line in reversed(list(lines)):
        text = line.strip()
        if text and not text.startswith(_NPM_NOISE_PREFIXES):
            return text
    return ""


def npm_install(
    cwd: Path,
    *,
    npm_path: Optional[str] = None,
    timeout: int = 900,
    on_progress: Optional[Progress] = None,
) -> InstallResult:
    """``npm install`` + electron 二进制镜像轮换。

    三条真机来的硬要求：

    * **用绝对路径调用 npm**。Windows 上 npm 是 ``npm.cmd``，``CreateProcess``
      不套用 ``PATHEXT`` —— 传裸 ``"npm"`` 会 ``FileNotFoundError``，报成"依赖
      安装失败"，而 npm 其实好端端装着。
    * **要看得见在动**：慢网下装几分钟,一声不吭就是"看着像卡死"。
    * **但不许拿堆栈糊屏**：此前为了第二条干脆完全不 capture,代价是失败时
      同一段二十行 Node 堆栈**原样打三遍**(三个镜像候选各一遍),六十多行盖掉
      前面所有干净的输出。真跑实测过,就是这个样子。

    现在两条一起满足:输出**接管到管道**里(全部进日志),屏幕上只有
    ``on_progress`` 每 :data:`_HEARTBEAT_S` 秒报一次"还在装 + 已用时",
    失败时由 :func:`npm_failure_reason` 挑出一句说得清原因的话。

    Args:
        on_progress: ``(已用秒数, 最近一句有意义的输出)``。不传就完全安静
                     (库层不打印,打印是调用方的事)。
    """
    import shutil as _shutil

    npm = npm_path or _shutil.which("npm")
    if not npm:
        return InstallResult(ok=False, target="npm install", stderr_tail="npm 未安装或不在 PATH")

    last_err = ""
    for idx, (mirror, extra) in enumerate(ELECTRON_MIRROR_ATTEMPTS):
        env = dict(os.environ)
        # 镜像必须走 **CLI flag**，不能只靠环境变量。
        #
        # 实测（``npm config get electron_mirror`` 逐个验过）：
        #   ELECTRON_MIRROR=<url>            → 不生效，读回来还是 .npmrc 的值
        #   npm_config_electron_mirror=<url> → 不生效，同上
        #   --electron_mirror=<url>          → **生效**
        # 项目级 .npmrc 在这台机器上压过了环境变量，而 electron/.npmrc 正好钉死了
        # npmmirror。也就是说改成 flag 之前，三级"镜像轮换"其实三次都在用同一个源，
        # 抗单点这件事从来没真正成立过。
        #
        # 环境变量仍然一起设：@electron/get 自己也读 ELECTRON_MIRROR，
        # 两条都给上，不依赖单一机制。
        cli_mirror = [f"--electron_mirror={mirror}"] if mirror else []
        if mirror:
            env["ELECTRON_MIRROR"] = mirror
        try:
            rc, tail = _run_streaming(
                [npm, "install", *NPM_NET_FLAGS, *cli_mirror, *extra],
                cwd=cwd,
                env=env,
                timeout=timeout,
                on_progress=on_progress,
            )
            if rc != 0:
                last_err = npm_failure_reason(tail)
        except Exception as exc:  # noqa: BLE001
            rc, last_err = 1, f"{type(exc).__name__}: {exc}"
        if rc == 0:
            return InstallResult(ok=True, target="npm install", index_used=mirror or None, attempts=idx + 1)
    return InstallResult(
        ok=False,
        target="npm install",
        attempts=len(ELECTRON_MIRROR_ATTEMPTS),
        stderr_tail=last_err or "所有 electron 镜像候选均失败",
    )


__all__ = [
    "CORE_MODULES",
    "VOICE_MODULES",
    "REQUIREMENTS",
    "ELECTRON_MIRROR_ATTEMPTS",
    "NPM_NET_FLAGS",
    "InstallResult",
    "missing_requirements",
    "pip_index_candidates",
    "quickest_first",
    "platform_core_modules",
    "probe_missing",
    "reinstall",
    "pip_install",
    "npm_install",
    "npm_failure_reason",
]
