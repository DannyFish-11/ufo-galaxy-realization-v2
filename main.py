#!/usr/bin/env python3
# PR-WIN-ENCODING: Force UTF-8 on Windows to prevent UnicodeEncodeError in logs
import os
import sys

# ── .env 加载:必须在任何读取 os.environ 的代码之前完成 ──────────────────
# python-dotenv 早就锁了版本却从未被调用,.env 从来没进过 os.environ:「模型」tab 存的
# API Key 保存当次生效(setConfig 同步写 os.environ),重启后凡直读 os.environ 的路径
# 统统读不到 —— "存了,重启后又没了"。这里在进程最早期加载,不覆盖 shell/系统已导出的值。


def load_env_files_into_environ(root: str = "") -> None:
    """把密钥库 ``secrets.env`` 与 ``.env`` 的【非空、非毒值】键注入 os.environ。

    只在 main.py **作为脚本运行**时调用(见下方 ``__name__`` 守卫),不在
    ``import main`` 时执行 —— 进程级 ``os.environ`` 是全局可变状态,"import 即
    副作用"会让任何 ``import main`` 的地方(测试里有 4 处只为读一个常量)把开发者
    本机 .env 的真实值灌满整个进程且退不回去。实测:跟着 INSTALL.md 走完再跑
    pytest,多出 8 条无关失败(MEMORY_DB_PATH 指向容器路径 2 条;各家 API_KEY
    凭空出现 6 条),顺序依赖、难复现,CI 上没有 .env 所以永远看不到。

    加载纪律(三条,都是真机复现过的坑,不能放松):
    1. **只加载非空值**。设置面板生成的 .env 会把全部 schema 键写成 ``KEY=``。
       空串进 os.environ 会顶掉代码默认值(``os.environ.get("OLLAMA_URL", 默认)``
       返回 ``""``)—— LocalBrainManager 拿空 URL ping Ollama("Request URL is
       missing an 'http://'…"、Ollama 明明在跑却判未就绪)、Redis "must specify
       scheme"、NATS "invalid hostname"。所以不能用 ``load_dotenv()`` 整个灌。
    2. **值以 # 开头一律视同未配置**。python-dotenv 会把「KEY=   # 注释」整段注释
       当成值(实测 1.2.2),补协议头后变成 ``http://#...``,骗过全部 startswith 检查。
    3. **不覆盖已存在的键**。shell/系统显式导出的优先级最高;密钥库先于 .env
       加载(面板保存的最新真值先到先得)。

    密钥库必须一起加载:面板把 API Key 写进它而非 .env(``core/config_store.py``),
    此前重启后无人把它注回 os.environ —— "Key 存了,重启后又显示未配置"。它的位置
    与 ``core.config_store.default_secrets_path`` 同一条规则:数据目录(``GALAXY_DATA_DIR``,
    可以只写在 .env 里)下的 ``secrets.env``;那里没有而 ``runtime/secrets.env`` 有时用旧的。
    这里还不能 import core(core 的模块在 import 时读环境变量),所以照抄,两边由
    ``tests/test_config_and_secrets_follow_the_data_dir.py`` 核对。

    ``root`` 只为测试留的注入点(默认= main.py 所在目录,即仓库根)。
    """
    try:
        from dotenv import dotenv_values

        _root = root or os.path.dirname(os.path.abspath(__file__))
        _dotenv = dotenv_values(os.path.join(_root, ".env")) or {}
        migrate_former_cross_device_members(os.path.join(_root, ".env"), _dotenv)
        _data = os.environ.get("GALAXY_DATA_DIR")
        if _data is None:  # 与下面的加载纪律一致:.env 里空的、# 开头的都不算
            _data = (
                "" if (_dotenv.get("GALAXY_DATA_DIR") or "#").lstrip().startswith("#") else _dotenv["GALAXY_DATA_DIR"]
            )
        _store = os.path.join(_data.strip() or "data", "secrets.env")
        if not os.path.exists(_store) and os.path.exists(os.path.join(_root, "runtime", "secrets.env")):
            _store = os.path.join(_root, "runtime", "secrets.env")
        for _vals in (dotenv_values(_store) if os.path.exists(_store) else {}, _dotenv):
            for _k, _v in (_vals or {}).items():
                if _v and not _v.lstrip().startswith("#") and _k not in os.environ:
                    os.environ[_k] = _v
    except Exception:
        pass


#: 曾是「跨设备」按钮成员的三项:按钮一关,它们就被一起写成 false。现在它们与电脑进不进网络无关
#: (设备接入平面 = 智能体的设备工具;局域网发现 = 智能体看见附近设备;mDNS = 手表手机找得到智能体),
#: 不再是成员 —— 但旧 .env 里被按钮写死的 false 还在,会让智能体照旧只剩一个设备工具、手表照旧发现不了网关。
_FORMER_CROSS_DEVICE_MEMBERS = ("GALAXY_ONBOARDING_ENABLED", "GALAXY_LAN_DISCOVERY", "GALAXY_MDNS")


def migrate_former_cross_device_members(env_path: str, dotenv: dict) -> bool:
    """清掉 .env 里被「跨设备」按钮写死的三个 false,让它们回到默认(开)。返回这次是否改了。

    只认按钮留下的指纹:主键 ``GALAXY_CROSS_DEVICE_ENABLED`` 是 false,**并且**三项同时是 false ——
    按钮关的时候正是这样一次写下的。单独手写某一项 false、或主键开着时写的,原样保留。
    改的是文件本身(连同紧挨在上面的说明行),并从传进来的 ``dotenv`` 里去掉,后面就不会再注入 os.environ。
    """
    falsy = {"false", "0", "no", "off"}

    def _off(key: str) -> bool:
        return str(dotenv.get(key) or "").strip().lower() in falsy

    if not _off("GALAXY_CROSS_DEVICE_ENABLED") or not all(_off(k) for k in _FORMER_CROSS_DEVICE_MEMBERS):
        return False
    try:
        with open(env_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines(keepends=True)
        kept: list = []
        for line in lines:
            if line.split("=", 1)[0].strip() in _FORMER_CROSS_DEVICE_MEMBERS:
                if kept and kept[-1].lstrip().startswith("#") and "=" not in kept[-1]:
                    kept.pop()  # 写入器给每个键配的那行说明
                continue
            kept.append(line)
        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write("".join(kept))
    except OSError:
        return False
    for key in _FORMER_CROSS_DEVICE_MEMBERS:
        dotenv.pop(key, None)
    print(
        "[配置迁移] 已清掉 .env 里被「跨设备」按钮写死的 GALAXY_ONBOARDING_ENABLED / GALAXY_LAN_DISCOVERY / "
        "GALAXY_MDNS=false —— 它们与电脑进不进网络无关,回到默认(开)。",
        file=sys.stderr,
    )
    return True


def bootstrap_env_file(root: str = "") -> bool:
    """首次启动:在**加载配置之前**从 ``.env.example`` 生成 ``.env``。返回这次是否新建。

    以前是依赖阶段(Phase 2)才复制,而那时 Phase 1 已经按"没有 .env"的默认值把
    系统模式判完了 —— 真机首启屏幕上先说"按 desktop-local 跑,不用消息总线",
    后面服务起来时读到了刚复制出来的 .env(GALAXY_NATS_ENABLED=true),又
    "✓ 消息总线 nats://localhost:4222"。同一次启动两套配置,第二次启动才一致。
    """
    try:
        import shutil

        _root = root or os.path.dirname(os.path.abspath(__file__))
        env_path = os.path.join(_root, ".env")
        example = os.path.join(_root, ".env.example")
        if os.path.exists(env_path) or not os.path.exists(example):
            return False
        shutil.copyfile(example, env_path)
        return True
    except Exception:  # noqa: BLE001 — 复制失败时 Phase 2 还会再试一次并如实报错
        return False


_ENV_BOOTSTRAPPED = False

# 调用点见下方「进程级配置的唯一调用点」—— 与 Windows 控制台、HF 端点合在
# 一个 __main__ 守卫里,仍在其余 import 之前。

# ── 第三方库的已知噪音告警降噪 ─────────────────────────────────────────────
# 真机启动日志里有几条来自【第三方依赖】的 UserWarning,与 Galaxy 自身无关、
# 用户既无法也无需处理,却每次启动都刷屏。用精确匹配把这几条静音(只针对已知
# 来源,不做全局吞并,避免掩盖真正的告警):
#   - webrtcvad → "pkg_resources is deprecated"(setuptools 弃用,第三方未适配)
#   - pywinauto → "Revert to STA COM threading mode"(Windows COM 线程模式提示)
import warnings as _warnings

try:
    _warnings.filterwarnings("ignore", message=r".*pkg_resources is deprecated.*")
    _warnings.filterwarnings("ignore", message=r".*Revert to STA COM threading mode.*")
    _warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"webrtcvad.*")
except Exception:
    pass


def configure_windows_console() -> None:
    """Windows 控制台 UTF-8 + 进程优先级。

    与 .env 加载同理,只在**作为脚本运行**时调用:被 import 时重写调用方的
    sys.stdout/sys.stderr、抬高整个进程的调度优先级,都是越权行为。
    """
    if sys.platform != "win32":
        return
    # Set console to UTF-8 mode (Python 3.7+)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    # Force logging StreamHandler to use UTF-8 as well
    # CRITICAL: must reconfigure BOTH stdout AND stderr — logging uses stderr by default
    try:
        import io

        if hasattr(sys.stdout, "buffer"):
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
        if hasattr(sys.stderr, "buffer"):
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    # Also set environment variable for subprocesses
    os.environ["PYTHONIOENCODING"] = "utf-8:replace"
    # PR-D7: Set process priority (Windows only)
    try:
        import psutil

        p = psutil.Process()
        p.nice(psutil.HIGH_PRIORITY_CLASS)
    except Exception:
        pass


def configure_huggingface_endpoint() -> None:
    """把 HF 端点指向国内镜像,并把超时/重试压到最小。

    **必须在任何 HF 库(transformers/sentence_transformers/huggingface_hub/
    faster_whisper)被 import 之前设置**,否则 HF_ENDPOINT 被库缓存、镜像不生效
    → 退回 huggingface.co,在国内被墙 → 每个文件 5 次重试 × 指数退避 → 嵌入器/
    Whisper 加载能卡 4 分钟,把 /chat/stream 拖到 270s(实测)。所以调用点仍在
    本文件最顶端、其余 import 之前 —— 只是加了 ``__main__`` 守卫。

    守卫的理由与 .env 那处相同:``import main`` 不该把**整个进程**的 HuggingFace
    端点悄悄改掉。测试进程里尤其不该 —— 一次无关的 import 就让后续所有用例对着
    一个镜像站解析下载地址,而且退不回去。

    可用 GALAXY_HF_MIRROR=0 关闭镜像。
    """
    try:
        os.environ.setdefault("HF_ENDPOINT", os.environ.get("GALAXY_HF_ENDPOINT", "https://hf-mirror.com"))
        if os.environ.get("GALAXY_HF_MIRROR", "1").strip().lower() in ("0", "false", "no", "off"):
            os.environ.pop("HF_ENDPOINT", None)
        # 快速失败:单次 etag/连接超时压到 3s,避免默认 10s×5 次重试的长时间阻塞。
        os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "3")
        os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "10")
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    except Exception:
        pass


# ── 进程级配置的唯一调用点 ────────────────────────────────────────────────
# 三件事都必须发生在其余 import 之前(.env 要早于任何读 os.environ 的代码,
# HF 端点要早于任何 HF 库),所以调用点只能待在文件顶端。守卫保证它们只在
# `python main.py` 时发生 —— `import main` 不产生任何全局副作用。
if __name__ == "__main__":
    _ENV_BOOTSTRAPPED = bootstrap_env_file()
    load_env_files_into_environ()
    configure_windows_console()
    configure_huggingface_endpoint()

"""
Galaxy-Nexus 星枢 — System Orchestrator
========================================

**SYSTEM_ORCHESTRATOR_AUTHORITY** — ``main.py:SYSTEM_ORCHESTRATOR``
--------------------------------------------------------------------
This file is the **canonical system orchestrator** for Galaxy-Nexus.
``python main.py`` is the official startup path.

Staged bring-up contract (PR-2)
--------------------------------
.. code-block:: text

    Phase 1 — LOAD_CONFIG           Load unified configuration baseline
    Phase 2 — RESOLVE_MODE          Resolve current system mode
    Phase 3 — ENV_CHECKS            Environment / bootstrap checks
    Phase 4 — BACKGROUND_SUBSYSTEMS Background subsystem bring-up hooks
    Phase 5 — RUNTIME_SUBJECT       Runtime subject bring-up hooks
    Phase 6 — DESKTOP_SURFACE       Desktop surface bring-up hooks
    Phase 7 — READINESS_SUMMARY     Final readiness summary

``launcher/services.py`` holds the **subordinate** service orchestration
(``GalaxyUnified``) invoked during Phase 4–6.  It is NOT a competing top-level
startup authority — it has no CLI of its own.  It used to live in
``unified_launcher.py`` at the repo root; the launcher unification
(``docs/LAUNCHER_UNIFICATION_PLAN.md``) moved it into the package and deleted
that body along with ``launch_desktop.py`` / ``system_manager.py`` /
``install.py``.

Subject lifecycle authority
---------------------------
- :class:`~core.desktop_presence_runtime.DesktopPresenceRuntime` — outer shell
- :class:`~core.openclawd.OpenClawd` — subject core

Usage
-----
    python main.py              # Start complete Galaxy-Nexus system
    python main.py --setup      # Run configuration wizard
    python main.py --status     # Show system status
    python main.py --help       # Show all startup options

All startup options are forwarded to ``launcher.services.GalaxyUnified``
(subordinate component) after the orchestrator completes its staged pre-flight
sequence.
"""

import argparse
import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

from core.ascii_art import (
    GALAXY_TAGLINE,
    GALAXY_VERSION,
    print_banner,
    print_powershell_hint,
    print_section_header,
)

# ── Phase output helpers ──────────────────────────────────
_PHASE_WIDTH = 60


def print_phase(title: str) -> None:
    """打印阶段小标题。

    统一走 core.cli_render（与启动后半段同一套 clig.dev 风格：细线 + 干净标题，
    而非旧的 ═══×60 大框）——让【整个克隆界面】前后一致。cli_render 不可用时兜底回旧风格。
    """
    # 阶段切换时把「当前栏目」定下来，后续 print_item 的记录自动落到对的栏目。
    # 这样 71 个 print_item 调用点一个都不用改，栏目归属仍然准确。
    try:
        from launcher import ui as _ui

        _ui.set_column(_ui.column_for_title(title))
    except Exception:  # noqa: BLE001 — 记录层不可用绝不能挡启动
        pass
    try:
        from core import cli_render as r

        r.section(title)
    except Exception:
        print_section_header(title)  # 极端环境兜底
    # PR-WIN-ENCODING: logger may still use cp1252 even after SafeStreamHandler
    try:
        logger.info("[Phase] %s", title)
    except UnicodeEncodeError:
        pass


def print_item(name: str, status: str = "ok", detail: str = "") -> None:
    """打印阶段内的状态项。

    统一走 core.cli_render 的子项行（✓/⚠/✗/· + 按显示宽度对齐 + 颜色可降级），
    与启动后半段完全一致。cli_render 不可用时兜底回旧的 [OK]/[WARN] ASCII。

    Args:
        name: Item description.
        status: "ok" | "warn" | "error" | "info".
        detail: Optional detail text shown dimmed.
    """
    # 唯一咽喉：交给 launcher.ui.step —— 它同时【记一笔结构化事实】和【打这一行】。
    #
    # 输出逐字节不变：ui.step 内部还是走 cli_render.phase，用的是同一组几何常量
    # (CONTENT_INDENT/ICON_COL/LABEL_COL)。变的是每一项现在都留下了痕迹，最终
    # 落到 runtime/startup.json —— 启动失败时可以直接把那个文件发出来，而不是
    # 截一张彩色终端的图让人猜。
    #
    # 用 phase()(2 格缩进,标签第 4 列)而非 detail()(6 格缩进)——让 Phase 0/1/2
    # 的状态项与「系统启动」后的运行时项(核心服务/基础设施/... 也走 phase)以及
    # ▶ 启动行处在【同一列】。此前 Phase 段 6 格、运行时段 2 格,对勾对不齐。
    printed = False
    try:
        from launcher import ui as _ui

        _ui.step(name, status, detail)
        printed = True
    except Exception:
        printed = False
    if not printed:
        # 兜底：旧风格 ASCII（cli_render 不可用时），Windows cp1252 安全打印
        icon = {"ok": "[OK]", "warn": "[WARN]", "error": "[ERR]", "info": "[INFO]"}.get(status, "[*]")
        line = f"  {icon} {name}" + (f"  ({detail})" if detail else "")
        try:
            print(line)
        except UnicodeEncodeError:
            try:
                print(line.encode("cp1252", errors="replace").decode("cp1252"))
            except Exception:
                pass
    # PR-WIN-ENCODING: wrap logger to suppress cp1252 UnicodeEncodeError
    try:
        logger.info("[%s] %s %s", status.upper(), name, detail)
    except UnicodeEncodeError:
        pass


from entrypoint_role_contract import (
    MAIN_ENTRY_ID,
    UNIFIED_LAUNCHER_ENTRY_ID,
    EntrypointRole,
    assert_single_unique_main_entrypoint,
    ensure_entrypoint_role,
    get_entrypoint_record,
)

# ---------------------------------------------------------------------------
# Bootstrap: project root + sys.path
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

ENV_FILE = Path(".env")
ENV_EXAMPLE = Path(".env.example")
ELECTRON_DIR = Path("electron")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

from logging.handlers import RotatingFileHandler

from core import console_log as _console_log


class SafeStreamHandler(logging.StreamHandler):
    """Windows-safe StreamHandler with UTF-8 encoding for CJK characters.

    On Windows, the default console encoding (cp1252 / cp936 / cp950)
    cannot encode certain CJK characters, causing::

        UnicodeEncodeError: 'charmap' codec can't encode characters ...

    This handler re-wraps *stream.buffer* with an explicit UTF-8
    TextIOWrapper so Chinese log messages are emitted safely.
    Linux / macOS keep the default behaviour (usually UTF-8 already).
    """

    def __init__(self, stream=None):
        super().__init__(stream)
        # Only patch on Windows where the console encoding is limited.
        if sys.platform == "win32" and hasattr(self.stream, "buffer"):
            import io

            self.stream = io.TextIOWrapper(
                self.stream.buffer,
                encoding="utf-8",
                errors="replace",
                line_buffering=True,
            )

    def emit(self, record):
        """Override emit to catch UnicodeEncodeError on Windows."""
        try:
            super().emit(record)
        except UnicodeEncodeError:
            # Fallback: encode message with replace, then write bytes
            try:
                msg = self.format(record) + self.terminator
                self.stream.buffer.write(msg.encode("utf-8", errors="replace"))
            except Exception:
                pass


# PR-D6: Log rotation (10MB per file, keep 5 backups)
log_dir = PROJECT_ROOT / "logs"
log_dir.mkdir(exist_ok=True)

#: 第三方库里"自己往控制台打全栈"的那些 —— 只落盘,不上控制台。
#:
#: 判据是:这条日志讲的是**库内部的重试/降级过程**,而同一件事启动器已经有
#: 一行自己的结论。两者同屏出现时,人读到的是矛盾(红栈紧跟绿勾)。
#:
#: 不要往这里塞"我们自己的"logger —— 我们的结论就该上控制台。
_THIRD_PARTY_FILE_ONLY_LOGGERS = (
    "nats",  # 重连期把 ConnectionRefusedError 的完整栈按 ERROR 打出来
    "nats.aio",  # 同一家的子 logger(有的版本走这个名字)
)


# SECURITY: Only configure logging if no handlers exist yet.
# Multiple entry points (main.py, health_monitor.py)
# call basicConfig; repeated calls are no-ops after the first.
if not logging.getLogger().handlers:
    handler = RotatingFileHandler(
        str(log_dir / "lumiv.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _console = SafeStreamHandler()
    _console.setLevel(logging.WARNING)  # 控制台只上错误(-v 加警告),不在调用方线程写:见 core/console_log.py
    _console.addFilter(_console_log.ConsoleGate())
    _fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%H:%M:%S")
    for _h in (handler, _console):
        _h.setFormatter(_fmt)
    logging.basicConfig(level=logging.INFO, handlers=[_console_log.off_the_loop(handler, _console)])
    # 修 logging 双写(所有者 Windows 真机日志:HF 下载重试等每条日志打印两遍)。
    # 根因:huggingface_hub 在 import 时给自己的库根 logger("huggingface_hub")
    # 挂了一个裸 StreamHandler,却不关 propagate —— 同一条 WARNING 先经它自己的
    # handler 打一遍,再冒泡到根 logger 的控制台 handler 又打一遍(双 handler)。
    # 这里预先关掉其向根 logger 的冒泡(它自带的 handler 仍保证控制台可见一次),
    # 并补挂本文件 handler,让这些日志照旧落进 logs/lumiv.log 不丢证据。
    _hf_logger = logging.getLogger("huggingface_hub")
    _hf_logger.propagate = False
    _hf_logger.addHandler(handler)

    # 第三方库自己往控制台吼的那些:证据全留,但**不上控制台**。
    #
    # 全新克隆真跑逮到的一例:nats-py 在重连期把 ConnectionRefusedError 的**完整
    # 栈**按 ERROR 打到自己的 logger 上(``nats: encountered error``),而紧接着
    # 下一行就是我们自己打的 ``✓ 消息总线 nats://localhost:4222`` —— 它确实在
    # 重试后连上了。于是屏幕上是"一大段红栈 + 一个绿勾",读的人完全没法判断
    # 到底成没成。
    #
    # 这类"库内部的重试过程"不是给人看的结论:每条总线/服务的成败,启动器自己
    # 已经有一行如实的判定(见 launcher/services.py 的 _emit)。所以这里把它们
    # 从控制台摘掉,**一个字不少地**照旧写进 logs/lumiv.log。
    #
    # 写成表而不是一处一处特判:下一个吵的库只需在这里加一行。
    for _noisy in _THIRD_PARTY_FILE_ONLY_LOGGERS:
        _lg = logging.getLogger(_noisy)
        _lg.propagate = False  # 不冒泡到根 → 不进控制台 handler
        _lg.addHandler(handler)  # 但照旧落盘,证据不丢
logger = logging.getLogger("Galaxy")

# 静默 URL 哨兵:给 httpx 加一层【只观测、不干预】的薄壳,任何缺 http(s):// 协议头的
# 请求 URL(那个 "Request URL is missing protocol" 的根源)一出现就把精确调用栈记进日志。
# 平时零输出、零行为影响;装不上也静默兜底,绝不影响主进程。
try:
    from core.ollama_url_sentinel import install as _install_url_sentinel

    _install_url_sentinel()
except Exception:  # noqa: BLE001
    pass

# Health / validation tracking (non-strict mode diagnostics)
_health_status: str = "unknown"
_failed_validations: list = []

# ---------------------------------------------------------------------------
# Authority declaration — referenced by validate_runtime.py and CI guardrails
# ---------------------------------------------------------------------------

SYSTEM_ORCHESTRATOR_AUTHORITY: str = "main.py:SYSTEM_ORCHESTRATOR — canonical staged bring-up contract (PR-2)"


# ---------------------------------------------------------------------------
# Orchestrator bring-up sequence
# ---------------------------------------------------------------------------


def _is_strict_preflight() -> bool:
    """Return True when GALAXY_STRICT_PREFLIGHT is set to a truthy value.

    Set ``GALAXY_STRICT_PREFLIGHT=1`` (or ``true``) to make **any** preflight
    exception or Phase-3 CRITICAL failure abort startup rather than proceeding
    in degraded mode.  Useful for production deployments and CI pipelines
    where silent-success startup is unacceptable.
    """
    return os.environ.get("GALAXY_STRICT_PREFLIGHT", "").lower() in ("1", "true", "yes")


def _run_orchestrator_preflight() -> bool:
    """Execute the staged pre-flight bring-up sequence (Phases 1–7).

    Returns ``True`` if the system is ready to proceed to the full async
    bring-up via ``launcher.services.GalaxyUnified``, ``False`` on hard failure.

    Logs one line per phase so startup logs reflect clear staged bring-up.

    Strict mode
    ~~~~~~~~~~~
    When ``GALAXY_STRICT_PREFLIGHT=1`` any exception raised by the orchestrator
    itself is treated as a hard failure (returns ``False``) rather than being
    silently swallowed.  This prevents critically broken environments from
    appearing healthy at startup.
    """
    global _health_status, _failed_validations
    strict = _is_strict_preflight()
    try:
        from core.system_orchestrator import SystemOrchestrator

        orch = SystemOrchestrator(continue_on_failure=False, strict_preflight=strict)
        # 六个子阶段以前只有 logger.info(控制台 handler 是 WARNING 级),于是
        # "[Phase 1] 系统预检" 之后控制台整段沉默 —— 接上打印器(见其 docstring)。
        try:
            from launcher.ui import print_preflight_phase as _printer
        except Exception:  # noqa: BLE001 — 显示层缺席绝不能挡启动
            _printer = None
        summary = orch.run_startup_sequence(on_phase=_printer)
        logger.info("Orchestrator bring-up complete:\n%s", summary)
        _health_status = "healthy"
        _failed_validations.clear()
        return summary.is_ready()
    except Exception as exc:
        exc_str = str(exc)
        _failed_validations.append(exc_str)
        if strict:
            logger.critical(
                "Startup validation failed (GALAXY_STRICT_PREFLIGHT=1 — hard failure): %s",
                exc,
                exc_info=True,
            )
            _health_status = "failed"
            return False
        # Non-strict: log FULL exception details, then continue degraded
        logger.critical(
            "Startup validation failed: %s",
            exc,
            exc_info=True,
        )
        logger.warning(
            "CONTINUING IN DEGRADED MODE — some security features may not work correctly. "
            "Set GALAXY_STRICT_PREFLIGHT=1 to abort startup on validation failures."
        )
        _health_status = "degraded"
        # Degraded but non-fatal — proceed with bring-up
        return True


#: :class:`launcher.record.Status` → ``print_item`` 的老状态词汇。
#: 只在 ``launcher.ui`` 不可用的兜底路径上用到（正常路径直接传 Status）。
_STEP_STATUS_TO_LEGACY = {"ok": "ok", "degraded": "warn", "failed": "error", "skipped": "info"}


def phase0_env_check() -> dict:
    """Phase 0: 环境检查 —— 判据全部来自 :mod:`launcher.env_check`。

    这里原本自带一整套探测（Python / pip / .env / API Key / npm / Node /
    Electron / Ollama），而 ``launch_desktop.py`` 另有一套自称"精简版"的
    ``phase0_environment_check``。两份**互不知情**，同一个问题会给出不同答案：

    - pip：这边用 ``which("pip")``（可能是别的解释器的 pip），那边用
      ``sys.executable -m pip``（问的才是"我这个 Python 能不能装包"）；
    - Electron：这边用 ``electron_package_intact``（识别残缺安装），那边只看
      ``node_modules/electron`` 目录在不在；
    - API Key：这边读 ``.env`` + 密钥库 ``secrets.env``（面板保存后密钥收敛到
      后者），那边只读 ``os.environ`` —— 密钥存对了也一直报"未配置"；
    - Ollama：这边只查装没装，那边还查在不在跑、有哪些模型。

    合并后逐行取更强的那个判据，每一条都有测试钉住（见
    ``tests/test_launcher_env_check.py``）。本函数现在只做两件事：**要一份事实**，
    **把它交给唯一的输出咽喉打出来**。

    Returns:
        与合并前**键相同**的 status dict（键取两个老调用方的并集），
        且仍然可变 —— ``phase2_ensure_deps`` 会在自愈成功后回写。
    """
    from launcher import env_check as _env_check

    # 先说一声再去探。check_environment 是"跑完全部再返回"的:五个外部探测
    # (pip / npm / node / electron / ollama)都各自要起子进程,并发之后最坏仍是
    # 单次超时的量级(15 秒)。这 15 秒里如果一个字都不打,屏幕上就是
    # 「[Phase 0] 环境检查」底下空着 —— 与 Phase 6 那个 npm install 同一个毛病,
    # 也正是所有者反馈的「卡在零上、动不了」。
    print_item("正在探测外部工具", "info", "pip / npm / Node.js / Electron / Ollama —— 装了什么就查什么")

    # 每一项单独列一行:在跑的转圈,跑完的打勾。
    #
    # 为什么不是一行"正在探测":那一行说不出**卡在哪一个**上。真机上这段
    # 一动不动的时候,人需要知道是 npm 还是 ollama —— 两者的下一步完全不同。
    # 探测本身现在有墙钟上界(见 env_check._collect_probe),所以最坏情况是
    # 某一行转到上界然后变成 ⏱,而不是永远转下去。
    _live = None
    try:
        from launcher.env_check import PROBE_LABEL, PROBE_START, PROBE_TIMEOUT
        from launcher.live_list import STATE_DONE, STATE_TIMEOUT, LiveList

        _live = LiveList([(k, PROBE_LABEL[k]) for k in ("pip", "npm", "node", "ollama", "electron")])

        def _on_probe(name: str, state: str, detail: str) -> None:
            # 进度行只说"查完了没有",**不下结论** —— 结论是下面那组行。以前查完一律
            # 画 ✓,于是同一屏先"✓ Electron 依赖"、几行后"⚠ Electron 依赖 还没装"。
            if state == PROBE_TIMEOUT:
                _live.update(name, STATE_TIMEOUT, detail)
            elif state != PROBE_START:
                _live.update(name, STATE_DONE, "查完")

        _live.start()
    except Exception:  # noqa: BLE001 — 画不出进度绝不能挡住环境检查
        _live = None

        def _on_probe(name: str, state: str, detail: str) -> None:
            return None

    # 路径由本文件给：ENV_FILE / ELECTRON_DIR 的所有权留在入口，
    # 检查器不再自己持一份同名常量（也让这两个路径保持可注入）。
    try:
        report = _env_check.check_environment(env_file=ENV_FILE, electron_dir=ELECTRON_DIR, on_event=_on_probe)
    finally:
        if _live is not None:
            # 收尾必须在 finally 里:探测抛异常时不收的话,重绘线程会一直转,
            # 而下面的结论行会被它一帧帧冲掉 —— 屏幕上就是结果闪烁不见。
            _live.finish()
    for step in report.to_steps():
        # 优先走 _ui.step 而不是 print_item：事实已经是 StepResult 了，再翻译成
        # ("ok"/"warn", 文本) 又翻回来只会丢掉 hint 与 detail。
        # 兜底与 print_item 同款（本文件其余 71 处的既有约定）：ui 不可用时也要
        # 有一行能看的输出，环境检查的结论正是最不该在这种时候消失的东西。
        try:
            from launcher import ui as _ui

            _ui.step(
                step.name,
                step.status,
                step.value,
                column=step.column,
                hint=step.hint,
                **step.detail,
            )
        except Exception:
            print_item(step.name, _STEP_STATUS_TO_LEGACY.get(step.status.value, "info"), step.value)
    return report.to_status_dict()


def _settle_ollama_presence(env_status: dict, *, reprobe=None, install_hint=None) -> bool:
    """依赖阶段:Ollama 到底装没装 —— 如实说,并返回"装了"。

    Phase 0 那次如果是**超时**,那是"没等到",不是"没装"(真机:⏱ 12s 没有回应,之后
    Ollama 在 localhost:11434 好好地跑着,依赖阶段却打"⚠ Ollama 未安装 curl … | sh")。
    此刻缓存已热,再问一次;还是没等到就照实说没等到。安装命令按本机系统给。
    """
    from launcher import env_check as _ec

    reprobe = reprobe or _ec.reprobe_ollama
    install_hint = install_hint or _ec.ollama_install_hint
    if not env_status.get("ollama_installed") and env_status.get("ollama_probe_timed_out"):
        installed, running, _models, finished = reprobe()
        env_status["ollama_installed"] = installed
        env_status["ollama_running"] = running
        env_status["ollama_probe_timed_out"] = not finished
    if env_status.get("ollama_installed"):
        return True
    if env_status.get("ollama_probe_timed_out"):
        print_item(
            "Ollama 还是没查完",
            "warn",
            "不等于没装 —— 装了的话后面 AI 大脑那一步会认出来;没装: " + install_hint(),
        )
    else:
        print_item("Ollama 未安装", "warn", install_hint())
    return False


def phase2_ensure_deps(env_status: dict) -> bool:
    """Phase 2: Ensure dependencies — pip / npm / Electron / Ollama / Voice.

    Auto-fixes missing dependencies including:
    - pip itself (ensurepip / get-pip.py)
    - Python core packages
    - Node.js + npm (auto-download)
    - Electron frontend deps
    - Ollama model auto-pull
    - Voice deps (required): pvporcupine, webrtcvad, faster-whisper, pyaudio

    Args:
        env_status: Status dict from phase0_env_check().

    Returns:
        True if all critical dependencies are ready.
    """
    import shutil
    import subprocess as sp

    all_ok = True

    # 弱网加固交给 launcher.deps —— 镜像轮换/重试/流式输出只写一份。
    #
    # 此前这套逻辑在本文件里是内嵌的局部函数,而 install.py / install_windows.ps1
    # 【一个镜像都没有】、install.sh 只有一个。同一件事四份实现、四种抗弱网强度,
    # 谁也不知道别人有什么。搬进 launcher/deps.py 之后:
    #   · 候选表只有一份(默认源 → 清华 → 阿里云),且认 GALAXY_PIP_INDEX 覆盖
    #     (沿用 install.sh 已有的约定);
    #   · 顺带补上 --trusted-host(install.sh 有、这边原来没有,某些企业网下
    #     镜像证书链不受信时会卡在这一步);
    #   · 结果是 InstallResult 而不是裸 bool,能说清"用哪个源成功的/试了几次"。
    from launcher import deps as _deps
    from launcher import ui as _ui

    def _run_pip_install(pkgs: list, timeout: int = 900) -> bool:
        """逐镜像候选安装 pkgs,全部失败才返回 False(诚实上报)。pip 的输出不上屏,失败才带出原因。"""
        result = _deps.pip_install(pkgs, timeout=timeout, stream=False)
        if result.ok:
            return True
        print_item(f"pip 安装失败(试了 {result.attempts} 个源)", "warn", result.stderr_tail[:120])
        return False

    # 2.0 Ensure pip is available
    if not env_status.get("pip_ok"):
        print_item("pip 未安装，正在修复...", "warn")
        pip_fixed = False
        # Method 1: ensurepip
        try:
            rc = sp.run(
                [sys.executable, "-m", "ensurepip", "--upgrade"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            ).returncode
            if rc == 0:
                pip_fixed = True
                print_item("pip 已通过 ensurepip 安装", "ok")
        except Exception:
            pass
        # Method 2: get-pip.py
        if not pip_fixed:
            try:
                import tempfile

                get_pip_tmp = os.path.join(tempfile.gettempdir(), "get-pip.py")
                rc = sp.run(
                    [
                        sys.executable,
                        "-c",
                        f"import urllib.request; "
                        f"urllib.request.urlretrieve('https://bootstrap.pypa.io/get-pip.py', r'{get_pip_tmp}')",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                ).returncode
                if rc == 0:
                    rc2 = sp.run(
                        [sys.executable, get_pip_tmp],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=60,
                    ).returncode
                    if rc2 == 0:
                        pip_fixed = True
                        print_item("pip 已通过 get-pip.py 安装", "ok")
            except Exception:
                pass
        if not pip_fixed:
            print_item("pip 安装失败，请手动安装", "error")
            all_ok = False

    # 2.1 Python core dependencies
    print_item("检查 Python 核心依赖", "info")
    # 清单搬到 launcher/deps.py:CORE_MODULES —— "这个项目启动需要什么"此前只存在
    # 于本函数体里,三个 installer 谁也不知道它(它们各自去装 requirements*.txt,
    # 与这份精选清单没有任何交叉校验)。平台相关的事件循环由 platform_core_modules()
    # 追加(Windows→winloop / 其余→uvloop),判据与理由都在那边写着。
    core_modules = _deps.platform_core_modules()
    core_deps_missing = _deps.probe_missing(core_modules)

    if not core_deps_missing:
        print_item("Python 核心依赖", "ok")
    else:  # 缺的自动补上:下载过程不上屏,装好就是一个对勾(所有者:「这个下载本身应该隐藏」)
        with _ui.transient(f"补装缺的依赖 {', '.join(core_deps_missing)} …"):
            installed = _run_pip_install(core_deps_missing)
        if installed:
            print_item("Python 核心依赖", "ok", f"已补装 {', '.join(core_deps_missing)}")
        else:
            print_item("pip install 失败(默认源+国内镜像均不通)", "error")
            all_ok = False

    # 2.2 .env auto-create
    if not env_status.get("env_exists") and ENV_EXAMPLE.exists():
        print_item("从 .env.example 创建 .env", "info")
        try:
            shutil.copy(ENV_EXAMPLE, ENV_FILE)
            print_item(".env 已创建", "ok", "请编辑配置你的 API Key")
        except Exception as exc:
            print_item(f".env 创建失败: {exc}", "warn")

    # 2.3 Node.js + npm auto-install
    # PR-CROSS-PLATFORM: 优先检测系统是否已有 node/npm，避免重复安装
    if not env_status.get("npm_installed"):
        # 若用户已手动安装 Node.js（如 v24 等任意版本），直接复用
        if shutil.which("node") and shutil.which("npm"):
            node_ver = sp.run(
                ["node", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
            ).stdout.strip()
            print_item(f"检测到 Node.js {node_ver}，跳过自动安装", "ok")
            env_status["npm_installed"] = True
        else:
            print_item("Node.js + npm 未安装，正在自动安装...", "warn")
            node_installed = False
            # PR-CROSS-PLATFORM: 当前自动安装脚本仅支持 Linux
            if sys.platform != "linux":
                print_item(
                    f"当前平台 {sys.platform} 暂不支持自动安装 Node.js",
                    "warn",
                    "请手动下载安装: https://nodejs.org/ (推荐 v20 LTS)",
                )
            else:
                try:
                    import platform

                    machine = platform.machine().lower()
                    node_ver = "v20.11.0"
                    node_arch = "linux-arm64" if "arm" in machine or "aarch64" in machine else "linux-x64"
                    node_tar = f"node-{node_ver}-{node_arch}.tar.xz"
                    # 弱网加固:国内镜像优先候选 + 官方源兜底,进度条可见,
                    # 超时放宽(~25MB 在弱网 120s 不够,300s/候选)。
                    _node_urls = [
                        f"https://npmmirror.com/mirrors/node/{node_ver}/{node_tar}",
                        f"https://nodejs.org/dist/{node_ver}/{node_tar}",
                    ]
                    node_tmp = Path("/tmp") / node_tar
                    node_dest = Path.home() / ".local" / "node"

                    print_item(f"正在下载 Node.js {node_ver}...", "ok")
                    rc = 1
                    for _node_url in _node_urls:
                        rc = sp.run(
                            ["curl", "-fL", "--progress-bar", "--retry", "3", "-o", str(node_tmp), _node_url],
                            timeout=300,
                        ).returncode
                        if rc == 0:
                            break
                        print_item("该源下载失败,轮换下一候选...", "warn", _node_url)
                    if rc == 0:
                        node_dest.parent.mkdir(parents=True, exist_ok=True)
                        rc2 = sp.run(
                            ["tar", "-xf", str(node_tmp), "-C", str(node_dest.parent), "--strip-components=1"],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=30,
                        ).returncode
                        if rc2 == 0 or (node_dest.parent / "bin" / "node").exists():
                            bin_dir = node_dest.parent / "bin"
                            if bin_dir.exists():
                                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
                                bashrc = Path.home() / ".bashrc"
                                path_line = f'export PATH="{bin_dir}:$PATH"'
                                if bashrc.exists():
                                    content = bashrc.read_text()
                                    if path_line not in content:
                                        bashrc.write_text(content + f"\n# Galaxy Node.js\n{path_line}\n")
                                node_installed = True
                                print_item(f"Node.js {node_ver} 已安装", "ok", str(bin_dir))
                except Exception as exc:
                    print_item(f"Node.js 自动安装失败: {exc}", "warn")
                if not node_installed:
                    print_item("Node.js 安装失败", "warn", "请手动安装: https://nodejs.org/")

    # 2.4 Electron / npm deps —— 正常下载 + 缺失/残缺自动补齐
    #   electron_deps_ok 现在是【完整性】判定(见 check_environment):
    #     - node_modules 不存在        → 全新正常下载(npm install)
    #     - node_modules 在但 cli.js 缺 → 残缺,同样跑 npm install 把缺的补齐
    #     - 完整                        → 跳过
    #   npm install 本身是幂等的:该下的下、已在的跳过,既是"正常下载"也是"补齐"。
    npm_cmd = shutil.which("npm")
    # env_status 是 Phase 0 拍的快照,而 Phase 1 的编排器 Phase 6(DESKTOP_SURFACE)
    # 就在 Phase 0 和这里【中间】跑过一次 npm install。照着两个阶段前的旧快照判断,
    # 依赖明明已经装好了也会再整装一遍(实测重复消耗 ~20s 纯等待,且这段是阻塞在
    # 网关 bind 之前的)。完整性判定只是几次 os.path.isfile,重新取一次实时状态的
    # 代价可忽略;失败路径完全不变——Phase 6 装失败/被跳过时这里照样判 False 并
    # 跑下面那套三镜像重试(比 Phase 6 的更抗弱网),补齐能力一点没少。
    if npm_cmd and not env_status.get("electron_deps_ok"):
        try:
            from core.electron_launch_guard import electron_package_intact

            if electron_package_intact(str(ELECTRON_DIR)):
                env_status["electron_deps_ok"] = True
                print_item("Electron 依赖已就绪(启动早期阶段已装好)", "ok")
        except Exception:  # noqa: BLE001
            pass  # 复检本身出错 → 保持原判断,照常走安装
    if npm_cmd and not env_status.get("electron_deps_ok"):
        _node_modules_exists = (ELECTRON_DIR / "node_modules").exists()
        # 动作行用「进行中」,不用 ✓。这是**正在做**,不是"做成了" ——
        # 真跑实测过最难看的一幕:`✓ 检测到 Electron 依赖残缺，正在补齐...`
        # 后面紧跟着六十行 npm 报错,再一句"npm install 仍失败"。那个 ✓ 从头到尾
        # 都是错的。
        print_item(
            "补齐 Electron 依赖" if _node_modules_exists else "下载 Electron 依赖",
            "info",
            "首次可能数分钟,每 10 秒报一次进度",
        )

        # 弱网加固:①electron 二进制走国内镜像(避开 GitHub 卡死,与
        # electron/.npmrc 双保险),多候选镜像轮换抗单点/路径失效;
        # ②npm 网络重试/超时放宽;③【流式输出】不再 capture,让 npm 进度条
        # 可见——避免"看着像卡死"的错觉;④首次失败逐镜像回退再试。
        # 弱网加固交给 launcher.deps.npm_install:electron 二进制走国内镜像候选
        # 轮换(避开 GitHub 卡死,与 electron/.npmrc 双保险)、npm 网络重试放宽、
        # 【流式输出】不 capture 让进度条可见(避免"看着像卡死")、失败逐镜像回退。
        # 这一整套此前只在本文件里有,launch_desktop 的 npm install 一条都没有。
        # npm 的原始输出**不再倾泻到屏幕**(它会把同一段二十行堆栈按镜像候选数
        # 重复打三遍),全部进日志;屏幕上只留每 10 秒一次的心跳。
        _npm_result = _deps.npm_install(
            ELECTRON_DIR,
            npm_path=npm_cmd,
            on_progress=lambda secs, note: print_item(
                f"  仍在装… 已 {int(secs)} 秒", "info", note or "npm 还没有新输出"
            ),
        )
        rc = 0 if _npm_result.ok else 1
        if _npm_result.ok and _npm_result.attempts > 1:
            print_item(
                f"npm install 经镜像回退后成功({_npm_result.attempts} 次)", "warn", _npm_result.index_used or "官方源"
            )
        if rc == 0:
            print_item("Electron 依赖就绪", "ok")
        else:
            # 一句说得清原因的话(由 npm_failure_reason 从二十行里挑出来),
            # 加一条能照抄的自救命令。原文在 logs/lumiv.log 里。
            _why = (_npm_result.stderr_tail or "").strip()
            print_item(
                "Electron 依赖没装上",
                "warn",
                (f"{_why} —— " if _why else "")
                + "可手动: cd electron && npm install --registry=https://registry.npmmirror.com",
            )

    # 2.5 Ollama install hint + model auto-download
    if _settle_ollama_presence(env_status):
        print_item("检查 Ollama 模型", "info")
        try:
            rc = sp.run(
                ["ollama", "list"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if rc.returncode == 0 and rc.stdout.strip():
                models = [line.split()[0] for line in rc.stdout.strip().split("\n")[1:] if line.strip()]
                print_item(f"Ollama 模型: {len(models)} 个", "ok", ", ".join(models[:3]))
            else:
                # 这里【只报告、不下载】。模型拉取由 Phase 5「AI 大脑」统一负责
                # (launcher.services 的 Phase 5 → core.model_selection.background_pull),
                # 那条路径在每个维度上都严格更优,曾经放在这里的阻塞式 ollama pull
                # 属于纯粹重复且更差的一份:
                #   · 拉的模型不对——这里拉 recommend() 的硬件推荐值,而 Phase 5 拉
                #     resolve_main_brain() 的【用户实际选定】值;两者不同时,用户要
                #     先等一个自己根本不用的模型下完。
                #   · 阻塞网关——timeout=3600 且位于 bind 之前,首启机器上网关最长
                #     一小时不监听,用户连「保存 API Key」都做不了(真机反馈过的
                #     "后端未启动"就是这一类)。Phase 5 走后台线程,不挡启动。
                #   · 时序更早、更容易空放一枪——Phase 5 特意把 start_local_brain()
                #     排在拉取之前以确保 Ollama 真已就绪(见其 docstring 记录的竞态),
                #     而这里比它还早,ollama serve 往往尚未绑定端口。
                #   · 缺少 Phase 5 已有的 /api/show 残缺 manifest 核实、HuggingFace
                #     回退、版本不兼容诊断。
                print_item("未检测到本地模型", "warn", "将由 Phase 5「AI 大脑」按所选模型后台拉取(不阻塞启动)")
        except Exception as exc:
            print_item(f"Ollama 模型检查失败: {exc}", "warn")

    # 2.6 Voice dependencies (REQUIRED)
    print_item("检查语音依赖", "info")
    # sounddevice 是"对它说话它就回应"这条主路径(VoiceLoop→麦克风采集)的关键依赖,
    # 之前这份清单漏了它 → 明明麦克风采集打不开,横幅却报"语音依赖 ✓",误导排查。
    # 注:import sounddevice 会一并加载 PortAudio 原生库,故它失败也能兜住"PortAudio 缺失"。
    voice_missing = _deps.probe_missing(_deps.VOICE_MODULES)

    if not voice_missing:
        print_item("语音依赖", "ok", "sounddevice, pvporcupine, webrtcvad, faster-whisper")
    else:
        # 首启健壮:【不】在启动时现装语音依赖 —— pip 安装慢(_run_pip_install 超时 900s,
        # faster-whisper 会拉几百 MB),且依赖网络/镜像,一旦卡住/失败就把首启拖死或拖挂。
        # 语音是【可选】的麦克风路径(缺了远程/文字路径照常可用),故改为清晰引导按需手动装。
        print_item(f"语音依赖缺失(可选,麦克风路径用): {', '.join(voice_missing)}", "warn")
        print_item(
            "按需手动安装(不自动装以免拖慢/挂死首启)",
            "warn",
            f"pip install {' '.join(voice_missing)}  —— 或 `python main.py setup`",
        )

    # pyaudio (needs system libs;同样不在首启现装)
    try:
        __import__("pyaudio")
        print_item("PyAudio", "ok")
    except Exception:
        print_item("PyAudio 未安装(可选)", "warn", "手动: apt install portaudio19-dev && pip install pyaudio")

    # OTLP 导出器(可选;真正导出追踪数据到 Jaeger/Tempo 等后端时才需要,依赖较重
    # 的 grpcio,默认 GALAXY_OTEL_EXPORTER 未设时用不上——不在首启阻塞安装,
    # 同一条"首启健壮"原则,按需手动装)
    try:
        __import__("opentelemetry.exporter.otlp.proto.grpc.trace_exporter")
    except Exception:
        print_item(
            "OTLP 追踪导出器未安装(可选,导出到 Jaeger/Tempo 等才需要)",
            "warn",
            "手动: pip install opentelemetry-exporter-otlp-proto-grpc",
        )

    return all_ok


def _run_setup_wizard() -> int:
    """Run the interactive setup wizard.

    真 bug 修复:此前不带任何参数调用 setup_wizard.py,而它的 main() 在没有
    --interactive/--quick/--test 时默认落到 quick_setup()(纯非交互、只从环境变量
    探测 API Key,探测不到就打印一行提示直接退出)——也就是说 start.bat 首启(无 .env
    时自动跑 `python main.py --setup`)实际上【什么交互向导都没跑】,包括数据库/
    容器运行时(Docker/Podman)配置在内的整个 run_interactive_setup() 流程全被跳过。
    这正是"克隆界面里没有 Docker/Podman 选择"的根因——不是选项没做,是这条路径
    压根没跑到有选项的那个函数。显式传 --interactive 走真正的交互向导。
    """
    # 交互向导必须有终端。
    #
    # 真跑 `python main.py --setup < /dev/null` 踩到的：向导第一句 input() 直接
    # 抛 EOFError，用户看到的是一段 Python 栈，既没说"这需要终端"，也没说该怎么办。
    # 而这条路径恰恰**最容易**在无 tty 的地方被触发 —— start.bat 首启（无 .env
    # 时自动跑 --setup）、CI、Dockerfile、管道。
    #
    # 仓库里 core/model_selection.py 早就用 sys.stdin.isatty() 挡过一次同类问题，
    # 入口这边补齐同一道闸。
    if not (sys.stdin and sys.stdin.isatty()):
        print_item("--setup 需要交互终端", "error", "当前 stdin 不是 tty")
        print_item("  非交互场景改用", "info", "直接编辑 .env（可从 .env.example 复制）")
        print_item("  想看缺什么", "info", "python main.py --check")
        return _record_module().EXIT_USAGE

    wizard_path = PROJECT_ROOT / "setup_wizard.py"
    if wizard_path.exists():
        sys.exit(subprocess.call([sys.executable, str(wizard_path), "--interactive"]))
    else:
        logger.info("Configuration wizard not found: %s", wizard_path)  # L2 fixed
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main entry-point
# ---------------------------------------------------------------------------


def _apply_model_cli_args(args) -> None:
    """把 --model / --select-model 应用到环境变量；真正的主脑选择移到 Phase 5「AI 大脑」进行
    （不在开头打断）。--select-model 清除已保存选择以触发重新选择。"""
    try:
        if getattr(args, "model", None):
            from core.derived_env import export as _export  # 只管这一次:「保存设置」不把它钉进 .env

            _export("OLLAMA_MODEL", args.model)
            _export("GALAXY_LOCAL_BRAIN", "1")  # 点名要这个本地型号 = 要本地
        if getattr(args, "select_model", False):
            from core.model_catalog import _STATE_FILE as _saved  # 档位 + 主脑的统一记录(连旧 .galaxy_model 一并清)

            for _p in (_saved, PROJECT_ROOT / ".galaxy_model"):
                try:
                    _p.unlink()
                except Exception:
                    pass
            os.environ.pop("OLLAMA_MODEL", None)
    except Exception:  # noqa: BLE001
        pass


def _record_module():
    """惰性取 launcher.record（退出码常量的唯一来源）。"""
    from launcher import record

    return record


def _print_heal_ladder(steps) -> None:
    """把桌面壳自愈的七级阶梯逐级打出来。

    三种状态各有各的含义，必须分开显示，否则"没跑"和"跑了没成"会混成一句
    "未成功"——而这两件事的下一步完全不同：

      ·  没跑（``applied=False``）：这一级不适用，或前面已经修好了
      ✓  跑了且成功
      ✗  跑了且失败  ← 卡住的位置就是最后一个它

    ``detail`` 是那一级自己给的原因（"真实 npm TLS 失败"、"不是残留目录问题"…），
    照原样带出来，不做归纳 —— 归纳就等于把排障需要的那点信息丢了。
    """
    if not steps:
        return
    print_phase("[桌面壳自愈 · 七级阶梯]")
    for st in steps:
        # 图标交给 print_item 按状态打（info=· / ok=✓ / error=✗ 正好是要的三态），
        # 这里不再自己加一个，否则会出现 "·  · L0 …" 这样的双标记。
        if not st.applied:
            status = "info"
        elif st.ok:
            status = "ok"
        else:
            status = "error"
        print_item(f"L{st.level} {st.name}", status, st.detail or "")


def _stuck_level(heal) -> str:
    """自愈卡在第几级 —— 最后一个"跑了且失败"的级别。"""
    return str(next((x.level for x in reversed(heal.steps) if x.applied and not x.ok), "?"))


def _run_doctor_command(args) -> int:
    """``python main.py doctor [--heal] [--json]``。"""
    import json as _json

    from launcher import doctor as _doctor

    report = _doctor.run_doctor()

    if args.heal:
        from launcher import shell as _shell
        from launcher.record import Status as _Status

        heal = _shell.self_heal()
        if heal.healed_at is not None:
            _value = f"第 {heal.healed_at} 级修复"
        else:
            _value = "已就绪" if heal.ok else "未成功"
        report.add(
            "桌面壳自愈",
            _Status.OK if heal.ok else _Status.DEGRADED,
            _value,
            # 失败时把【卡在第几级】直接说出来 —— 这正是七级阶梯存在的理由。
            None if heal.ok else f"卡在第 {_stuck_level(heal)} 级",
            ladder=[x.to_dict() for x in heal.steps],
        )
        # 逐级摊开给人看。
        #
        # 阶梯**每一级都算了结论**，但此前人只能看到一句"未成功":
        # hint（"卡在第 N 级"）只在 launcher.ui 的总结卡里渲染，而 doctor 这条路径
        # 调的是 _ui.finish(..., tui=False)，总结卡整个不出;ladder 明细则只进
        # runtime/startup.json 和 --json。也就是说，"可诊断、可审计"这件事
        # 对着终端跑 --heal 的人**完全看不到**。
        #
        # 非 JSON 模式下直接打出来 —— 一个只能自己看懂的阶梯没有意义。
        _heal_ladder = list(heal.steps)
    else:
        _heal_ladder = []

    if args.json:
        print(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        try:
            from launcher import ui as _ui

            _ui.begin(GALAXY_VERSION)
            print_phase("[启动器体检]")
            for step in report.steps:
                _ui.step(step.name, step.status, step.value, column=step.column, hint=step.hint, **step.detail)
        except Exception:  # noqa: BLE001
            for step in report.steps:
                print_item(step.name, _STEP_STATUS_TO_LEGACY.get(step.status.value, "info"), step.value)
        _print_heal_ladder(_heal_ladder)

    exit_code = _record_module().EXIT_OK if report.ok else _record_module().EXIT_DEPENDENCY
    try:
        from launcher import ui as _ui

        _ui.finish(exit_code, verbose=bool(os.environ.get("GALAXY_VERBOSE")), tui=False)
    except Exception:  # noqa: BLE001
        pass
    return exit_code


def _run_nodes_command(args) -> int:
    """``python main.py nodes <start|stop|status|monitor|report>``。"""
    import asyncio as _asyncio

    from launcher import nodes as _nodes

    try:
        return _asyncio.run(_nodes.run_command(args.node_command, group=args.group, interval=args.interval))
    except KeyboardInterrupt:
        return _record_module().EXIT_INTERRUPTED
    except ValueError as exc:
        print_item(str(exc), "error")
        return _record_module().EXIT_USAGE


def _run_install_command(args) -> int:
    """``python main.py install [--core|--enhance|--all]``。

    只装依赖然后退出，不拉起系统。装什么、怎么装全部问
    :mod:`launcher.deps` —— 与启动期自愈**共用同一份**镜像轮换与依赖清单，
    所以不会再出现"``install.py`` 没有镜像回退、``main.py`` 有三个"那种漂移。
    """
    from launcher import deps as _deps
    from launcher import record as _record

    _ui_ok = True
    try:
        from launcher import ui as _ui

        _ui.begin(GALAXY_VERSION)
    except Exception:  # noqa: BLE001
        _ui_ok = False

    print_phase("[依赖安装]")
    is_win = os.name == "nt"
    want_enhance = args.all or args.enhance
    want_windows = args.all and is_win
    if args.core:
        want_enhance = want_windows = False

    plan: list = [("core", "核心依赖")]
    if want_enhance:
        plan.append(("enhance", "增强依赖"))
    if want_windows:
        plan.append(("windows", "Windows 依赖"))

    print_item("pip 源候选", "ok", f"{len(_deps.pip_index_candidates())} 个（GALAXY_PIP_INDEX 可覆盖）")
    all_ok = True
    for tier, label in plan:
        result = _deps.install_requirements(tier)
        if result.skipped_reason:
            print_item(label, "info", f"跳过：{result.skipped_reason}")
        elif result.ok:
            # 自愈过就要说出来 —— "装上了"和"绕过一个坑才装上"不是一回事，
            # 后者下次换台机器还会再撞上，用户有权知道动了什么。
            if result.healed:
                print_item(label, "ok", f"{result.index_used or '默认源'}（自愈：{result.healed}）")
            else:
                print_item(label, "ok", result.index_used or "默认源")
        else:
            # 两种失败要分开说，否则会把人指向完全不相干的方向。
            #
            # 实测踩到过：requirements-enhance 在默认源上因为
            # "Cannot uninstall PyYAML（发行版装的，没有 RECORD）" 失败，
            # 换源当然还是同样失败，最后只报一句"试了 3 个源都失败" ——
            # 用户会去查网络，而真正要做的是 --ignore-installed PyYAML。
            if result.stopped_early:
                print_item(label, "error", "失败（与网络无关，换源救不了，已停止轮换）")
            else:
                print_item(label, "error", f"试了 {result.attempts} 个源都失败（像是网络问题）")
            if result.stderr_tail:
                print_item("  真实原因", "warn", result.stderr_tail.strip().splitlines()[-1][:160])
            all_ok = False

    exit_code = _record.EXIT_OK if all_ok else _record.EXIT_DEPENDENCY
    if _ui_ok:
        try:
            from launcher import ui as _ui

            _ui.finish(exit_code, verbose=bool(os.environ.get("GALAXY_VERBOSE")), tui=False)
        except Exception:  # noqa: BLE001
            pass
    return exit_code


def _run_services_probe(*, status_only: bool) -> int:
    """``python main.py --status`` / ``--check-only``。

    两条都是 ``unified_launcher.py`` 的 CLI 收编过来的，实现本来就在
    ``launcher/services.py``（``GalaxyUnified.show_status`` /
    ``_run_check_only``）—— 删掉旧本体之后，那两个函数一度**没有任何入口能到达**。
    这里只做转发，不重写判据。

    ``--check-only`` 与 ``python main.py doctor`` 是两件事，别合并：
    前者查的是**被启动的系统**（依赖、配置、core 模块、109 个节点能不能 import），
    后者查的是**启动器自己**（要素有没有搬丢、有没有第二份实现）。
    """
    from launcher import record as _record
    from launcher.services import GalaxyUnified, _run_check_only
    from launcher.shutdown import run_and_drain

    lumiv = GalaxyUnified()
    try:
        if status_only:
            lumiv.show_status()
        else:
            # 不能用 asyncio.run:节点 import 起的后台任务里有吞掉 CancelledError 的,
            # 收尾会永远等下去(实测 --check-only 报告打完就再也不退)。见 run_and_drain。
            run_and_drain(
                _run_check_only(lumiv),
                on_stuck=lambda names: print_item(
                    f"{len(names)} 个后台任务没响应取消，已直接退出", "warn", ", ".join(names[:3])
                ),
            )
    except KeyboardInterrupt:
        return _record.EXIT_INTERRUPTED
    return _record.EXIT_OK


def _run_env_check_only() -> int:
    """``python main.py --check`` —— 原 ``launch_desktop.py --check``。

    判据不另写：直接问 :mod:`launcher.env_check`，也就是 ``main.py`` Phase 0 与
    ``launch_desktop.phase0_environment_check`` 合并后的那一份（合并逐行对照见
    该模块的模块头九行表）。退出码沿用老语义：就绪 0，不就绪 1。

    呈现也不另写：直接用 ``EnvReport.to_steps()`` + ``launcher.ui``，与 Phase 0
    和 ``doctor`` 走**同一条**渲染路径。

    第一版是在这里手写五行 ``print_item``，那是同一份呈现的第二实现（正是
    ``launcher/doctor.py`` 的「无第二份实现」在盯的东西），而且它漏掉了
    ``.env`` 与 Node.js 两行。顺带解决的还有一个 CodeQL 告警
    （``py/clear-text-logging-sensitive-data`` ×3）：``print_item`` 除了打印还会
    ``logger.info`` 一次，于是 ``report.api_keys_configured`` 流进了日志汇。
    那个字段是**条数**（``_probe_api_keys`` 返回的是 ``len(...)``，全链路没有任何
    key 值），但按名字判它就是敏感数据 —— 与其为一条名不副实的告警记台账，
    不如让这条路径走本来就该走的 ``ui.step``。
    """
    from launcher import env_check as _env_check
    from launcher import record as _record
    from launcher.record import Status as _Status

    report = _env_check.check_environment(env_file=ENV_FILE, electron_dir=ELECTRON_DIR)
    steps = report.to_steps()
    try:
        from launcher import ui as _ui

        _ui.begin(GALAXY_VERSION)
        print_phase("[环境检查]")
        for step in steps:
            _ui.step(step.name, step.status, step.value, column=step.column, hint=step.hint, **step.detail)
        # hint 只在 launcher.ui 的**总结卡**里渲染，而这条路径是 tui=False ——
        # 于是"该怎么办"那句算了却没人看得到（与 doctor --heal 的阶梯同一个毛病）。
        # 降级/失败项的 hint 在这里补打出来。
        _hints = [(x.name, x.hint) for x in steps if x.hint and x.status is not _Status.OK]
        if _hints:
            print_phase("[怎么办]")
            for _name, _hint in _hints:
                print_item(f"  {_name}", "info", _hint)
        _ui.finish(_record.EXIT_OK if report.ready else 1, verbose=bool(os.environ.get("GALAXY_VERBOSE")), tui=False)
    except Exception:  # noqa: BLE001
        # 兜底：``launcher.ui`` 不可用时仍要出结果 —— 只出名字与状态，不出值。
        print_phase("[环境检查]")
        for step in steps:
            print_item(step.name, _STEP_STATUS_TO_LEGACY.get(step.status.value, "info"))
    return _record.EXIT_OK if report.ready else 1


def _run_desktop_only() -> int:
    """``python main.py --desktop-only`` —— 原 ``launch_desktop.py --frontend``。

    只把桌面壳挂到**已经在跑**的网关上，不启动后端。用处是壳崩了之后单独拉回来，
    不用把整套后端重启一遍（那会把会话、模型常驻、NATS 连接全带走）。

    先校验网关真的能应答再拉壳 —— 这正是 ``launch_desktop`` 原本的判据，
    实现复用 :func:`launcher.gateway.gateway_is_ready`（与桌面壳解析端口的是
    同一处，各写各的会出现"等到了但连不上"）。
    """
    import asyncio as _asyncio

    from launcher import gateway as _gw
    from launcher import record as _record
    from launcher.services import GalaxyUnified

    print_phase("[仅启动桌面壳]")
    if not _gw.gateway_is_ready():
        print_item("网关未就绪", "error", _gw.gateway_health_url())
        print_item("先启动后端", "info", "python main.py --backend")
        return _record.EXIT_DEPENDENCY

    # "已经在跑"和"我拉起了一个"要分开说。
    #
    # start_desktop_shell() 对这两种情况都返回 True(already_running() 时直接早退),
    # 只报一句"桌面壳已启动"会在什么都没做的时候也说成做了。
    try:
        from core.electron_launch_guard import already_running as _shell_running
    except Exception:  # noqa: BLE001
        _shell_running = lambda: False  # noqa: E731
    if _shell_running():
        print_item("桌面壳已在运行", "ok", "未重复拉起（.electron.pid 锁生效）")
        return _record.EXIT_OK

    lumiv = GalaxyUnified()
    try:
        ok = _asyncio.run(lumiv.start_desktop_shell())
    except KeyboardInterrupt:
        return _record.EXIT_INTERRUPTED
    if not ok:
        print_item("桌面壳启动失败", "error", "见 logs/electron.log")
        return _record.EXIT_DEPENDENCY
    print_item("桌面壳已启动", "ok", lumiv._desktop_shell or "electron")

    proc = getattr(lumiv, "electron_proc", None)
    if proc is not None:
        try:
            proc.wait()
        except KeyboardInterrupt:
            _gw.kill_proc(proc, "桌面壳")
            return _record.EXIT_INTERRUPTED
    return _record.EXIT_OK


def _missing_compose_vars(compose_file: Path, env_file: Path) -> list:
    """compose 里 ``${VAR:?...}`` / ``${VAR?...}`` 这类**必填**变量里，env 文件没给的那些。

    只认带 ``?`` 的那种 —— 那是 compose 语法里"没给就报错"的写法；
    ``${VAR:-default}`` 有默认值，不算缺。
    """
    import re as _re

    try:
        text = compose_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    required = sorted(set(_re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?\?", text)))
    if not required:
        return []

    have = set(os.environ)
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if value.strip():
                    have.add(name.strip())
        except OSError:
            pass
    return [v for v in required if v not in have]


def _run_docker_full() -> int:
    """``python main.py --docker-full`` —— 用 Docker Compose 拉起 130 个节点。

    原样保留 ``unified_launcher.py`` 的三条判据：compose 文件必须在、
    ``docker compose version`` 必须能跑通、退出码原样透出。缺任何一条都给
    **可操作**的下一步（装 Docker 的链接 / 查状态与停服的命令），而不是只报一句失败。

    两条真跑之后才发现、必须补的
    ----------------------------
    1. **必须显式 ``--env-file``**。``docker compose`` 找 ``.env`` 是相对
       **compose 文件所在目录**的，也就是 ``deploy/compose/.env`` —— 那个文件
       根本不存在，于是仓库根那份 ``.env``（``env_check`` 探的、设置面板写的、
       整个系统都在用的那一份）被**完全忽略**。实测：不带这个参数报
       "TEMPORAL_DB_PASSWORD is missing"，带上就走过去了。
    2. **缺的变量要一次报全**。compose 一次只报一个，用户得来回试五轮才知道
       要补五个。这里先自己把 ``${VAR:?...}`` 这类**必填**变量扫出来，
       与 env 文件求差集，一次列全，并指到 ``.env.example`` 的对应行。
    """
    from launcher import record as _record

    print_phase("[Docker 全量节点启动]")
    compose_file = PROJECT_ROOT / "deploy" / "compose" / "full.yml"
    if not compose_file.exists():
        print_item("deploy/compose/full.yml", "error", "文件不存在，请确认仓库完整")
        return _record.EXIT_DEPENDENCY

    env_file = PROJECT_ROOT / ".env"
    missing = _missing_compose_vars(compose_file, env_file)
    if missing:
        print_item("compose 必填变量缺失", "error", f"{len(missing)} 个：{', '.join(missing)}")
        print_item("  补到哪", "info", str(env_file))
        print_item("  参考取值", "info", f"{PROJECT_ROOT / '.env.example'}（同名项）")
        return _record.EXIT_DEPENDENCY

    try:
        probe = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        docker_ok = probe.returncode == 0
    except (FileNotFoundError, OSError):
        docker_ok = False
    if not docker_ok:
        print_item("Docker", "error", "未安装或未运行，请先安装 Docker Desktop / Docker Engine")
        print_item("安装文档", "info", "https://docs.docker.com/get-docker/")
        return _record.EXIT_DEPENDENCY

    cmd = ["docker", "compose"]
    if env_file.is_file():
        # 见 docstring 第 1 条：不给这个参数，仓库根的 .env 根本不会被读到。
        cmd += ["--env-file", str(env_file)]
    cmd += ["-f", str(compose_file), "--profile", "full", "up", "-d"]
    print_item("命令", "ok", " ".join(cmd))
    print_item("状态", "info", "启动中，请稍候...")
    try:
        ret = subprocess.call(cmd)
    except KeyboardInterrupt:
        return _record.EXIT_INTERRUPTED
    if ret != 0:
        print_item("Docker Compose", "error", f"退出码 {ret}，请检查上方输出")
        return ret
    print_item("Docker 全量节点", "ok", "已在后台启动")
    print_item("查看状态", "info", f"docker compose -f {compose_file} --profile full ps")
    print_item("停止服务", "info", f"docker compose -f {compose_file} --profile full down")
    return _record.EXIT_OK


def main() -> int:
    # nodes 子命令的取值表要在 argparse 建表时就拿到。模块顶层只有常量,
    # 真正会读 unified_config.json 的节点表由 launcher.nodes 内部惰性加载 ——
    # 所以这个 import 不会把节点表的读取拉进"只想 --version"的路径。
    try:
        from launcher import nodes as _launcher_nodes
    except Exception:  # noqa: BLE001
        _launcher_nodes = None

    parser = argparse.ArgumentParser(description="Galaxy V2 Unified Entry")
    # --version：CLI 该知道自己的版本。此前 GALAXY_VERSION 只印在横幅里，
    # 脚本/排障想拿版本号只能去 grep 源码或截横幅。
    parser.add_argument(
        "--version",
        action="version",
        version=f"Galaxy {GALAXY_VERSION} — {GALAXY_TAGLINE}",
        help="打印版本号后退出",
    )
    parser.add_argument("--setup", action="store_true", help="Run interactive setup wizard")
    # Accept --host/--port so the documented start command
    # (`python main.py --host 127.0.0.1 --port 9000`) works instead of crashing
    # with "unrecognized arguments".  Default None ⇒ keep the config default.
    parser.add_argument("--host", type=str, default=None, help="API 服务监听地址 (默认取配置)")
    parser.add_argument("--port", "-p", type=int, default=None, help="API 服务端口 (默认 9000)")
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="指定本地模型 tag（跳过交互选择，如 gemma4:12b / openbmb/minicpm-o4.5）",
    )
    parser.add_argument("--select-model", action="store_true", help="强制重新选择 AI 模型（清除已保存选择）")
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="详细模式：展开每个启动阶段的逐项明细（默认折叠成一行）"
    )
    parser.add_argument("--autostart", action="store_true", help="设好开机自启：开机/被 WOL 盒子唤醒后自动拉起 Galaxy")
    parser.add_argument("--autostart-remove", action="store_true", help="取消开机自启")
    # 子命令走**可选位置参数**而不是 argparse 的 subparsers。
    #
    # 理由是兼容性：现有的全部调用形态都是纯 flag（`python main.py --host ... --port ...`，
    # start.bat / start.sh / 文档 / 三端说明全是这么写的）。改成 subparsers 会让
    # "不带子命令"变成一种需要显式处理的特例，稍不留神就把最常用的那条路径打断。
    # 可选位置参数则是纯增量：不给就是原来的"启动整套系统"。
    parser.add_argument(
        "command",
        nargs="?",
        default=None,
        choices=["install", "nodes", "doctor"],
        help=(
            "子命令。install = 只装依赖后退出（替代已无调用方的 python install.py）；"
            "nodes = 节点生命周期（替代 python system_manager.py）；"
            "doctor = 给启动器本身做一次完整体检"
        ),
    )
    parser.add_argument(
        "node_command",
        nargs="?",
        default=None,
        choices=list(_launcher_nodes.NODE_COMMANDS) if _launcher_nodes else None,
        help="(nodes) start | stop | status | monitor | report",
    )
    parser.add_argument(
        "--group",
        "-g",
        default=_launcher_nodes.DEFAULT_GROUP if _launcher_nodes else "all",
        choices=list(_launcher_nodes.NODE_GROUPS) if _launcher_nodes else None,
        help="(nodes start) 节点组",
    )
    parser.add_argument(
        "--interval",
        "-i",
        type=int,
        default=_launcher_nodes.DEFAULT_INTERVAL if _launcher_nodes else 30,
        help="(nodes monitor) 监控间隔（秒）",
    )
    parser.add_argument("--heal", action="store_true", help="(doctor) 不只诊断，顺带跑一遍桌面壳自愈")
    parser.add_argument("--json", action="store_true", help="(doctor) 输出机器可读的 JSON")
    parser.add_argument("--all", action="store_true", help="(install) 核心 + 增强 + Windows 全装")
    parser.add_argument("--core", action="store_true", help="(install) 只装核心")
    parser.add_argument("--enhance", action="store_true", help="(install) 核心 + 增强")

    # ── 从 unified_launcher.py 的 CLI 收编过来的三个开关 ────────────────────
    #
    # 删掉那个本体时逐个核过它 argparse 里的七个 flag，只有这三个是**真的有效**的：
    #
    #   --status       → GalaxyUnified.show_status()   实现在 launcher/services.py
    #   --check-only   → _run_check_only()             同上，全仓没有第二份
    #   --docker-full  → docker compose full.yml       130 个节点，没有替代路径
    #
    # 另外四个（--minimal / --no-ui / --no-l4 / --no-nodes）**刻意不收**：逐行查过
    # 它们的去向，只写进 SystemConfig 的字段，而 GalaxyUnified.start() 一个都不读
    # （只在 bootstrap 的状态字典里露个面）。也就是说它们从来没有真的关掉过任何
    # 东西。把它们照搬过来只会让"我关了 UI 却还是起来了"这种假承诺跟着搬家。
    #
    # 端口占用预检也不用搬：老 main() 那段裸 socket bind 已经被
    # launcher/services.py 里的 _probe_port_bindable 取代，而后者还能识别
    # "占着端口但不 listen"（uvicorn 半死态），判据更强。
    # ── 从 launch_desktop.py 的 CLI 收编过来的三个模式 ──────────────────────
    #
    # README 一直在教用户这三条（`--check` / `--backend` / `--frontend`），
    # 计划 §4 的命令对照表也写了 `python launch_desktop.py` → `python main.py
    # --desktop-only`。删本体前必须给出**等价的新命令**，否则文档里那几行
    # 立刻变成"照着敲就报 No such file"。
    #
    # 三条都只做转发，判据一律复用已在产的那份：
    #   --check         → launcher.env_check.check_environment()（合并后的那份判据）
    #   --backend       → GALAXY_SKIP_ELECTRON=1，走正常启动序列（仓库已有的开关）
    #   --desktop-only  → 网关就绪校验 + GalaxyUnified.start_desktop_shell()
    parser.add_argument("--check", action="store_true", help="只检查环境后退出（原 launch_desktop.py --check）")
    parser.add_argument(
        "--backend",
        action="store_true",
        help="只启动后端/网关，不拉桌面壳（原 launch_desktop.py --backend）",
    )
    parser.add_argument(
        "--desktop-only",
        "--frontend",
        dest="desktop_only",
        action="store_true",
        help="只把桌面壳挂到【已在跑的】网关上（原 launch_desktop.py --frontend）",
    )

    parser.add_argument("--stop", action="store_true", help="停掉正在跑的这一套后退出（stop.bat / stop.sh 用的就是它）")
    parser.add_argument("--status", action="store_true", help="查看系统状态后退出")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="仅检查依赖/配置/核心模块/节点导入，不启动服务",
    )
    parser.add_argument(
        "--docker-full",
        action="store_true",
        help=(
            "通过 Docker Compose 启动完整节点集（130 个节点 + 基础设施），"
            "等效于: docker compose -f deploy/compose/full.yml --profile full up -d"
        ),
    )
    args = parser.parse_args()

    # ── 子命令：install ────────────────────────────────────────────────
    # 计划里的命令面替换（`python install.py --all` → `python main.py install --all`）。
    # 实现不在这里 —— 装什么、怎么装都问 launcher.deps，与启动期自愈共用同一份
    # 镜像轮换与依赖清单。install.py 本体已在步骤 8 随其余三个启动器一起删除。
    if args.command == "install":
        return _run_install_command(args)

    # ── 子命令：nodes ──────────────────────────────────────────────────
    # 命令面替换 `python system_manager.py <cmd>` → `python main.py nodes <cmd>`。
    # 五个命令与 --group/--interval 全部照搬 system_manager.main() 的真实 argparse
    # （计划文档里写的 "<start|stop|status> [name]" 少了 monitor/report、参数形态
    #  也不对，已在 launcher/nodes.py 的模块头记录订正）。
    # ── 子命令：doctor ────────────────────────────────────────────────
    # 给【启动器本身】体检 —— 不是给被启动的服务。它问的是"这套统一启动器自己
    # 还完整、自洽、没退化吗":要素有没有搬丢、launcher/ 之外有没有又长出第二份
    # 实现、退出码传不传得到 shell、版面几何自不自洽。
    # 这两类退化都不会让任何测试自然变红,所以做成可执行的检查。
    if args.command == "doctor":
        return _run_doctor_command(args)

    if args.command == "nodes":
        if not args.node_command:
            print_item("nodes 需要一个命令", "error", " | ".join(_launcher_nodes.NODE_COMMANDS))
            return _record_module().EXIT_USAGE
        return _run_nodes_command(args)

    if args.stop:
        from core.port_config import get_service_port
        from launcher import keep_alive as _keep_alive
        from launcher.one_copy import stop_leftovers

        said = [_keep_alive.stop(), stop_leftovers(args.port or get_service_port("unified_launcher"))]
        print_item(";".join(filter(None, said)) or "没有在跑的后端", "ok")
        return 0

    # ── --docker-full / --status / --check-only：都是"做完就退"，不进启动序列 ──
    if args.docker_full:
        return _run_docker_full()
    if args.status or args.check_only:
        return _run_services_probe(status_only=args.status)
    if args.check:
        return _run_env_check_only()
    if args.desktop_only:
        return _run_desktop_only()
    # --backend 不是"另一条启动路径"，只是把桌面壳这一步关掉 —— 用的是仓库
    # 本来就有的开关（launcher/flags.py 登记的 GALAXY_SKIP_ELECTRON），
    # 不新造第二套判断。之后照常走完整启动序列。
    # 两个都只管这一次:经 core.derived_env 写,「保存设置」不把它们钉进 .env(真跑:钉进去之后正常启动也不开桌面窗口)。
    from core.derived_env import export as _export_env

    if args.backend:
        _export_env("GALAXY_SKIP_ELECTRON", "1")
    # -v 同时落到环境变量：子模块（launcher.services 等）无需逐层透传即可读到。
    if args.verbose:
        _export_env("GALAXY_VERBOSE", "1")

    # 开机自启一键设置：让电脑(被 WOL 盒子)开机进系统后自动拉起整套 Galaxy + 托盘，
    # 配合 entrypoint.json 写出的 Tailscale/LAN 地址，三端无需手填 IP 即可发现网关秒连。
    if args.autostart or args.autostart_remove:
        from launcher import autostart as _autostart

        ok, said = _autostart.uninstall() if args.autostart_remove else _autostart.install()
        done = (
            "已取消开机自启" if args.autostart_remove else "已设好开机自启，下次开机（或被 WOL 盒子唤醒）登录后自动启动"
        )
        print_item(f"{done}（{said}）" if ok else f"开机自启没设成: {said}", "ok" if ok else "error")
        return 0 if ok else 1

    if args.setup:
        # 返回值不能丢 —— 和当初 `__main__` 里裸调用 main() 是同一类错：
        # 向导拒绝运行（无 tty）时若还 return 0，`python main.py --setup && next`
        # 会在什么都没配置的情况下继续往下跑。
        return _run_setup_wizard()

    # 往下是真的要把整套系统跑起来：外面留一个进程看着，里面那个意外没了就重新拉（launcher/keep_alive.py）
    from launcher import keep_alive as _keep_alive

    if not _keep_alive.is_the_backend():
        from core.port_config import get_service_port  # 和真去开端口的那处(launcher/bootstrap.py)读的是同一个
        from launcher.one_copy import make_way

        done = make_way(args.port or get_service_port("unified_launcher"), print_item, _run_desktop_only)
        if done is not None:
            return done
        return _keep_alive.watch(lambda text: print_item(text, "warn"))

    # ── PR-01: entrypoint role contract enforcement ──────
    if not assert_single_unique_main_entrypoint():
        print_item("入口角色契约校验失败: 唯一主入口必须是 main.py", "error")
        return 1
    if not ensure_entrypoint_role(MAIN_ENTRY_ID, EntrypointRole.UNIQUE_MAIN):
        print_item("入口角色契约校验失败: MAIN_ENTRY_ID 必须为 UNIQUE_MAIN", "error")
        return 1
    # 子入口存在性。**路径不再写死**：从入口角色契约里取 —— 这一条原本硬编码
    # 的是 ``unified_launcher.py``，服务编排搬进 ``launcher/services.py``、旧本体
    # 删除之后，硬编码那份会让**每一次正常启动**都停在"子入口缺失"。契约里
    # ``UNIFIED_LAUNCHER_ENTRY_ID`` 的 ``module_path`` 是同一件事的唯一出处，
    # 下次再搬只需要改契约一处。
    _sub_entry = get_entrypoint_record(UNIFIED_LAUNCHER_ENTRY_ID)
    launcher_path = PROJECT_ROOT / (_sub_entry.module_path if _sub_entry else "launcher/services.py")
    if not launcher_path.exists():
        print_item(f"子入口缺失: {launcher_path}", "error")
        return 1

    # ── Phase 0: Galaxy Banner ───────────────────────────
    # PowerShell 显示建议要在横幅**之前**打：它讲的正是"字体/列宽/UTF-8 不对，
    # 横幅会画烂"，画烂之后再提示就没意义了。非 Windows / 非 PowerShell 会话上
    # ``print_powershell_hint()`` 自己静默返回，不必在这里加平台判断。
    #
    # 这条能力此前是**只被 import、从没被调用**的（``unified_launcher.py`` 的导入
    # 清单里挂着，正文一次都没用），所以 Windows 用户从来没见过它。统一启动器
    # 收编各家要素时把它真正接上。
    print_powershell_hint()
    print_banner()

    # 仅应用 --model/--select-model 到环境；真正的主脑模型选择在 Phase 5「AI 大脑」进行
    # （不在开头打断用户）。
    _apply_model_cli_args(args)

    # 启动每阶段计时(隐蔽:只进 logs/lumiv.log + 面板诊断;GALAXY_PHASE_TIMING=0 可关)
    try:
        from core.startup_timing import phase as _phase_timer
    except Exception:  # noqa: BLE001
        from contextlib import contextmanager as _cm

        @_cm
        def _phase_timer(_name):  # 兜底:计时模块缺失也不影响启动
            yield

    # ── Phase 0: Environment check ───────────────────────
    print_phase("[Phase 0] 环境检查")
    if _ENV_BOOTSTRAPPED:
        print_item(".env 已从 .env.example 生成", "ok", "首次启动;按需编辑,API Key 也可以在面板里填")
    with _phase_timer("Phase 0 环境检查"):
        env_status = phase0_env_check()

    # ── Phase 1: System pre-flight (original 7-phase) ───
    print_phase("[Phase 1] 系统预检")
    with _phase_timer("Phase 1 系统预检"):
        ready = _run_orchestrator_preflight()
    if not ready:
        print_item("系统预检未通过，请先修复上述问题", "error")
        return 1

    # ── Phase 2: Ensure dependencies ─────────────────────
    print_phase("[Phase 2] 依赖确保")
    with _phase_timer("Phase 2 依赖确保"):
        phase2_ensure_deps(env_status)

    # ── Start unified launcher (DIRECT CALL, not subprocess)
    print_phase("[系统启动]")
    print_item("启动 Galaxy 后端服务", "info")

    # 直接指向新家。unified_launcher.py 已随启动器统一删除 —— 它当初只是
    # 服务编排的宿主文件，编排本体（GalaxyUnified）现在住在 launcher/services.py。
    from launcher.services import GalaxyUnified

    lumiv = GalaxyUnified()
    lumiv._verbose = bool(args.verbose)
    # Apply optional CLI overrides for the API gateway bind address/port.
    if args.host:
        lumiv.config.host = args.host
    if args.port:
        lumiv.config.web_ui_port = args.port
        # 给设备的地址(配对码、名片)按这个变量算;只改上面那个,手机会拿到旧端口。
        os.environ["GALAXY_GATEWAY_PORT"] = str(args.port)

    async def _run() -> None:
        # ── Galaxy WebSocket Bridge — 桌面覆盖层事件推送 ──
        try:
            from core.lumiv_websocket_bridge import GalaxyPresenceBridge

            _ws_bridge = GalaxyPresenceBridge.get_instance()
            asyncio.create_task(_ws_bridge.start())
        except Exception as _exc:
            logger.debug("GalaxyWebSocketBridge init skipped (non-fatal): %s", _exc)
        await lumiv.start()

    # 高性能事件循环(Windows: winloop ≈5×默认 Proactor;Linux/macOS: uvloop)。
    # 必须在 asyncio.run 之前装策略;内置子进程探针,失败自动还原默认(宁慢勿哑)。
    try:
        from core.fast_loop import install_fast_loop

        install_fast_loop()
    except Exception:
        pass  # 缺包/异常都走默认循环,零影响

    from launcher import record as _record

    _exit_code = 0

    # SIGTERM 也要优雅停机 —— 从被删除的 unified_launcher.main() 保下来的能力。
    #
    # 这里原本只有 ``except KeyboardInterrupt``，那**只覆盖 SIGINT**。
    # ``kill <pid>``（systemd / 托盘 / 任务管理器走的都是 SIGTERM）会直接终止
    # 进程、跳过全部清理：子进程不收、``.electron.pid`` 锁不清、NATS 不断开。
    # 判据与 Windows 回退细节见 launcher/gateway.install_signal_handlers。
    _signalled = {"hit": False}

    #: 停机时先让各任务**自己收**的窗口(秒),之后才 cancel。
    _GRACE_SECONDS = 3.0
    #: cancel 之后再等的上限(秒)。到点无论如何都走。
    _CANCEL_SECONDS = 5.0

    def _run_with_signals() -> None:
        """跑主协程,并让 SIGINT / SIGTERM **真的能把它收掉**。

        此前信号处理器直接挂的是 ``lumiv.stop`` —— 它做的是清理(停子进程、断
        NATS、关子系统),但**不结束事件循环**。于是 SIGTERM 打进来:清理跑完了,
        ``run_until_complete(_run())`` 还在等 ``lumiv.start()``,而那个是长驻服务,
        永远不返回。进程就这么活着。

        真跑实测:``timeout 170 python main.py`` 到 250 秒进程仍在,只有 SIGKILL
        收得掉。对应到桌面上就是"关不掉 / 托盘退出没反应 / 任务管理器结束不了"。

        改法:把主协程做成一个可取消的 task,信号处理器先 ``stop()`` 清理、
        **再 ``cancel()``** —— 后者才是让 ``run_until_complete`` 回得来的那一下。
        第二次信号不再客气(说明第一次没收住),直接抛给默认处理。
        """
        from launcher import gateway as _gw

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        main_task = loop.create_task(_run())

        def _on_signal() -> None:
            if _signalled["hit"]:
                return  # 已经在收了,别重入
            _signalled["hit"] = True
            try:
                lumiv.stop()
            except Exception as exc:  # noqa: BLE001 —— 清理出错也必须继续往下收
                logger.warning("停机清理出错(继续退出): %s", exc)
            finally:
                main_task.cancel()

        _gw.install_signal_handlers(loop, _on_signal)
        try:
            loop.run_until_complete(main_task)
        except asyncio.CancelledError:
            pass  # 是我们自己取消的,这就是正常退出路径
        finally:
            # ``stop()`` 里用 ensure_future 排出去的收尾给一个**有上限**的机会,
            # 然后无论如何都走。不设上限的话又变成另一种"关不掉"。
            #
            # 顺序讲究:**先等,后砍**。stop() 已经把 uvicorn 的 should_exit 置上,
            # 它需要几百毫秒自己跑完 lifespan shutdown;上来就 cancel 的话,那个
            # lifespan 任务会把 CancelledError 当错误打成一段裸栈,正常停机的屏幕
            # 上凭空多出一段像崩溃的东西(真跑实测见过)。所以先给一个短窗口让它们
            # 自己收,收不完的才砍 —— 砍完仍然有上限,不会变成关不掉。
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                if pending:
                    loop.run_until_complete(asyncio.wait(pending, timeout=_GRACE_SECONDS))
                    stragglers = [t for t in pending if not t.done()]
                    for task in stragglers:
                        task.cancel()
                    if stragglers:
                        loop.run_until_complete(asyncio.wait(stragglers, timeout=_CANCEL_SECONDS))
            except Exception as exc:  # noqa: BLE001
                logger.debug("收尾未完成的任务时出错(忽略): %s", exc)
            _gw.remove_signal_handlers(loop)
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass
            # 循环已经关了,这里阻塞是免费的 —— 把停机时为了不卡住循环而甩出去的
            # mDNS 注销等完。等不完会照实说一句(广播要等 TTL 过期),不闷着。
            try:
                from core.zeroconf_close import drain_pending_closes

                drain_pending_closes()
            except Exception as exc:  # noqa: BLE001
                logger.debug("等待 mDNS 注销收尾时出错(忽略): %s", exc)

    try:
        _run_with_signals()
        if _signalled["hit"]:
            # 被信号收掉不是"正常跑完"。与 Ctrl+C 同一个退出码,让自动化分得清。
            print()
            print_phase("[系统停止]")
            print_item("已停止", "ok", "收到停机信号,所有服务已收")
            _exit_code = _record.EXIT_INTERRUPTED
    except KeyboardInterrupt:
        print()
        print_phase("[系统停止]")
        print_item("正在优雅关闭所有服务", "info")
        lumiv.stop()
        print_item("所有服务已停止", "ok")
        # 被中断不是"成功"。沿用 shell 惯例 128+SIGINT(2)=130,让自动化能区分
        # "用户按了 Ctrl+C" 和 "正常退出" —— 此前两者都返回 0。
        _exit_code = _record.EXIT_INTERRUPTED

    # 封盘：定 exit_code、落 runtime/startup.json、写日志。
    # 写失败不改变退出码（那只是排障辅助，不是启动的必要条件）。
    try:
        from launcher import ui as _ui

        _ui.finish(_exit_code, verbose=bool(os.environ.get("GALAXY_VERBOSE")), tui=False)
    except Exception:  # noqa: BLE001
        pass

    return _exit_code


if __name__ == "__main__":
    # ``raise SystemExit(main())`` 而不是裸 ``main()``。
    #
    # 此前是裸调用,于是 main() 精心算出的退出码【全部被丢弃】,进程永远 exit 0
    # —— EXIT_INTERRUPTED(130,用户按了 Ctrl+C)、EXIT_DEPENDENCY(3,依赖装不上)、
    # EXIT_USAGE(2,参数用法错)一个都到不了 shell。
    #
    # 后果与 core/health_check.py 那个"静默 exit 0"是同一类:
    # ``python main.py && next-step`` 在启动被中断或依赖缺失时照样放行,而
    # launcher/record.py 里那张退出码表读起来像是生效的。
    raise SystemExit(main())
