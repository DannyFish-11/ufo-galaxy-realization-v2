"""launcher/env_check.py — 环境检查的**唯一**一份判据

为什么必须合并
--------------
在此之前，"这台机器能不能跑"有**两份互不知情的判断**：

* ``main.py:phase0_env_check()`` —— 正常启动路径走的那份；
* ``launch_desktop.py:phase0_environment_check()`` —— 它的 docstring 自称
  "精简版环境检查"，但它**不是** ``main.py`` 的子集。

"精简版"这个说法本身就不准确。逐行比对下来，两份各有对方没有的判据，而且
**同一个问题给出的答案会不一样**。下面这张表是实测的，不是估计：

============  ==========================================  ==========================================
检查项        ``main.py`` Phase 0                         ``launch_desktop`` phase0
============  ==========================================  ==========================================
Python 版本   只报版本，**没有下限门**                    要求 ``>= 3.10``，不满足直接 return
pip           ``which("pip") or which("pip3")``           ``sys.executable -m pip --version``
.env          存在 + 文件大小                             只看存在
API Key       ``.env`` **+ 密钥库 secrets.env**，          只读 ``os.environ``，用
              按 ``PLACEHOLDER_PREFIXES`` 过占位符        ``"your_"``/``"example"`` 子串过滤
npm           ``which`` 出**绝对路径**再取版本            只 ``which("npm")``
Node.js       查                                          **不查**
Electron      ``electron_package_intact()``（识别残缺）   ``node_modules/electron`` 目录是否存在
Ollama        只查装没装                                  装没装 + **在不在跑** + **有哪些模型**
就绪判据      pip / .env / npm 任一缺失即 not ready        python && pip && npm（**.env 不算**）
============  ==========================================  ==========================================

有几处的差别不是"详略"，是**对错**：

* **pip**：``which("pip")`` 找到的可能是**另一个解释器**的 pip（venv 没激活、
  或系统 pip 排在前面），它存在并不代表当前解释器装得上包。
  ``sys.executable -m pip`` 问的才是"**我这个** Python 能不能装东西"。
* **API Key**：密钥经面板保存后会被收敛进密钥库 ``secrets.env``（随数据目录走，见
  ``core/config_store.py``），**不再明文留在 .env**。只读 ``os.environ`` 的那份
  在密钥已正确保存的情况下会一直报"没有 Key" —— 这正是 ``main.py`` 那侧修过的
  真 bug，而 ``launch_desktop`` 从来没跟上。
* **Electron**：只看目录存在，会漏掉**残缺安装**（``npm install`` 中途断掉：
  ``electron.cmd`` 存根在、``electron/cli.js`` 没了）。那种情况下会跳过安装、
  直接拉起 electron，然后崩。
* **npm**：Windows 上 npm 实际是 ``npm.cmd``，而 ``CreateProcess`` 不套用
  ``PATHEXT`` —— 传裸 ``"npm"`` 必抛 ``FileNotFoundError``。真机日志里
  "Node.js 有版本、npm 没版本"就是这个指纹。

合并原则：**逐行取更强的那个判据**，不是取并集也不是取交集
--------------------------------------------------------------
每一行都写明了取谁、为什么。取谁不取谁是**行为决定**，所以每一条都有对应的
测试钉住（``tests/test_launcher_env_check.py``），而不是留在注释里。

唯一一处**行为变化**要单独说：``main.py`` 原本没有 Python 版本下限门，合并后
有了（取 ``launch_desktop`` 的 ``>= 3.10``）。这是刻意的 —— 一个版本门是真实
有效的要素，没有它，3.9 上的失败会推迟到某个 import 处才炸，报错完全指不到
真正的原因。

刻意的边界：**本模块不打印**
----------------------------
它只产出事实（:class:`EnvReport` / :class:`~launcher.record.StepResult`）。
打印一律经 ``launcher/ui.py`` 那个唯一咽喉。这样同一份判据能同时喂给终端、
``startup.json`` 和日志，而不是像以前那样"判断完就只剩一行彩色文本"。
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from launcher.record import Column, Status, StepResult

#: Python 版本下限。取自 ``launch_desktop.phase0_environment_check``（两份里
#: 唯一有版本门的那份）。CI 与 mypy 都按 3.11 跑，但 3.10 是**能跑**的下限，
#: 收紧到 3.11 属于超出"合并"范围的行为变更，不在这里做。
MIN_PYTHON: Tuple[int, int] = (3, 10)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
ELECTRON_DIR = PROJECT_ROOT / "electron"

#: 判定一个配置键"是不是密钥"用的子串。与两份原实现保持一致。
_KEY_TOKENS = ("API_KEY", "KEY")


@dataclasses.dataclass(frozen=True)
class EnvReport:
    """一次环境检查的全部事实。

    字段是**事实**，不是显示文本；``ready`` 是由事实算出来的结论。
    """

    python_version: str
    python_ok: bool
    python_executable: str

    pip_ok: bool
    pip_version: str = ""

    env_exists: bool = False
    env_size_bytes: int = 0

    api_keys_configured: int = 0

    env_example_total: int = 0
    env_missing_count: int = 0
    env_missing_sample: List[str] = dataclasses.field(default_factory=list)
    """``.env`` 相对 ``.env.example`` 缺了多少个键（只记名字，不碰值）。"""

    npm_installed: bool = False
    npm_version: str = ""
    npm_path: Optional[str] = None

    node_installed: bool = False
    node_version: str = ""

    electron_deps_ok: bool = False
    electron_probe: str = ""
    """``"intact"``（完整性检查通过）/ ``"partial"`` / ``"missing"`` /
    ``"fallback-dir-exists"``（完整性检查不可用，退化成看目录）。"""

    ollama_installed: bool = False
    ollama_running: bool = False
    ollama_models: List[str] = dataclasses.field(default_factory=list)

    probes_timed_out: List[str] = dataclasses.field(default_factory=list)
    """**这次没等到结论**的探测名(见 :data:`PROBE_DEADLINE_S`)。

    这个字段是"空 ≠ 未知"的落点。超时的探测拿到的是**兜底值**,而兜底值和
    "真的没有"长得一模一样:``ollama`` 的兜底是 ``(False, False, [])``,渲染
    出来就是 ``未安装`` —— 屏幕上说的是"你没装",事实是"这次没查完"。

    所有者真机上的现象正是这个:第一次启动 Ollama 没认出来,第二次才认上。
    第一次冷启(文件缓存冷、杀软逐个扫、ollama 服务刚起)超过了墙钟上界,于是
    被写成"未安装";第二次一切都热了,就认上了。**这不是探测偶尔失手,是失手
    之后说了假话。**
    """

    @property
    def model_available(self) -> bool:
        return bool(self.ollama_models)

    @property
    def has_api_key(self) -> bool:
        return self.api_keys_configured > 0

    @property
    def ready(self) -> bool:
        """能不能继续启动。

        取两份判据里**更严**的那个组合：Python 版本门（来自 launch_desktop）
        + pip + npm（两份都要）。

        ``.env`` **不进** ready —— 这是取 ``launch_desktop`` 的判断而不是
        ``main.py`` 的。理由是实证的：``main.py`` 自己的 Phase 2 就有
        "``.env`` 不存在则从 ``.env.example`` 复制一份"的自愈（见
        ``phase2_ensure_deps``），把一个**下一步就会自动补上**的东西算进
        "不能启动"，只会让启动在可以自愈的情况下白白终止。
        """
        return self.python_ok and self.pip_ok and self.npm_installed

    # ── 输出适配 ──────────────────────────────────────────────────────

    def to_status_dict(self) -> Dict[str, Any]:
        """产出两个老调用方都认识的 dict（键取**并集**）。

        为什么是并集而不是挑一套：``main.py:phase2_ensure_deps`` 读
        ``pip_ok`` / ``env_exists`` / ``npm_installed`` / ``electron_deps_ok`` /
        ``ollama_installed``，``launch_desktop`` 那侧读 ``python_ok`` /
        ``has_api_key`` / ``ollama_running`` / ``model_available``。少给任何一
        个键，对应调用点就会静默走进 ``.get()`` 的 ``None`` 分支 —— 那比报错更
        难查。

        返回的是**可变** dict：两侧都会在自愈成功后回写（例如装完 npm 之后
        ``env_status["npm_installed"] = True``），这个行为必须保住。
        """
        return {
            "ready": self.ready,
            # main.py 侧
            "python_version": self.python_version,
            "pip_ok": self.pip_ok,
            "env_exists": self.env_exists,
            "api_keys_configured": self.api_keys_configured,
            "npm_installed": self.npm_installed,
            "node_installed": self.node_installed,
            "electron_deps_ok": self.electron_deps_ok,
            "ollama_installed": self.ollama_installed,
            # 超时 ≠ 没装。依赖阶段据此决定是"再查一次"还是"给安装命令"。
            "ollama_probe_timed_out": "ollama" in self.probes_timed_out,
            # launch_desktop 侧
            "python_ok": self.python_ok,
            "has_api_key": self.has_api_key,
            "ollama_running": self.ollama_running,
            "model_available": self.model_available,
        }

    def to_steps(self) -> List[StepResult]:
        """产出可直接交给 ``launcher.ui`` 渲染的事实行。

        状态语义：能跑但打了折 → ``DEGRADED``；缺了就跑不了 → ``FAILED``。
        没有可靠建议的项 ``hint`` 留 ``None``，**不编**。
        """
        steps: List[StepResult] = []

        def add(name: str, status: Status, value: str = "", hint: Optional[str] = None, **detail: Any) -> None:
            steps.append(StepResult(column=Column.ENV, name=name, status=status, value=value, hint=hint, detail=detail))

        add(
            "Python",
            Status.OK if self.python_ok else Status.FAILED,
            self.python_version,
            None if self.python_ok else f"需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+",
            executable=self.python_executable,
            min_required=f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        )
        add(
            "pip",
            Status.OK if self.pip_ok else Status.FAILED,
            self.pip_version,
            None if self.pip_ok else f"{sys.executable} -m ensurepip --upgrade",
        )
        add(
            ".env 配置文件",
            Status.OK if self.env_exists else Status.DEGRADED,
            # 不在的时候原本是**空值** —— 屏幕上就是一行光秃秃的标签,读的人分不清
            # 是"没这文件"还是"没查出来"。把话说出来。
            f"{self.env_size_bytes // 1024 or 1}KB" if self.env_exists else "还没有这个文件",
            None if self.env_exists else "将从 .env.example 复制（依赖阶段自动完成）",
            size_bytes=self.env_size_bytes,
        )
        if self.env_example_total:
            _stale_ok = self.env_missing_count == 0
            add(
                ".env 覆盖度",
                Status.OK if _stale_ok else Status.DEGRADED,
                (
                    f"{self.env_example_total - self.env_missing_count}/{self.env_example_total} 项"
                    if not _stale_ok
                    else f"{self.env_example_total} 项齐全"
                ),
                (
                    None
                    if _stale_ok
                    else f"缺 {self.env_missing_count} 项（如 {', '.join(self.env_missing_sample)}），见 .env.example"
                ),
                missing_count=self.env_missing_count,
                missing_sample=list(self.env_missing_sample),
            )
        if self.has_api_key:
            _key_status, _key_value, _key_hint = Status.OK, f"{self.api_keys_configured} 个", None
        elif self.ollama_models:
            # 没有云端密钥,但本机模型在 —— 智能体照样跑得起来,不是降级。
            _key_status, _key_value, _key_hint = Status.OK, "未配置云端密钥 · 用本机模型", None
        else:
            _key_status, _key_value, _key_hint = Status.DEGRADED, "未配置", "在面板里填，或编辑 .env"
        add("API Key", _key_status, _key_value, _key_hint, count=self.api_keys_configured)
        add(
            "npm",
            Status.OK if self.npm_installed else Status.FAILED,
            self.npm_version,
            None if self.npm_installed else "https://nodejs.org",
            path=self.npm_path,
        )
        add(
            "Node.js",
            Status.OK if self.node_installed else Status.DEGRADED,
            self.node_version,
            None if self.node_installed else "https://nodejs.org",
        )
        add(
            "Electron 依赖",
            Status.OK if self.electron_deps_ok else Status.DEGRADED,
            # 屏幕上给人话,``probe=`` 里仍然留着原始探测词(``partial`` /
            # ``missing`` / ``fallback-dir-exists``)当机器证据 —— 两者分开,
            # 判据照旧 grep 得到,人也读得懂。
            "已就位" if self.electron_deps_ok else _PROBE_SAID.get(self.electron_probe, self.electron_probe),
            None if self.electron_deps_ok else "起来以后在后台下，下好自己打开",
            probe=self.electron_probe,
        )
        if "ollama" in self.probes_timed_out:
            # 没等到 ≠ 没装。给出的是"这次没查完",而不是一个假的结论。
            # 也不画 ⚠:Ollama 服务没在跑时,`ollama list` 会先把它拉起来再等它(首启十几秒),
            # 依赖阶段与 AI 大脑那一步都会再问 —— 这一刻没等到不是毛病(所有者真机日志里
            # 它在这里报了 ⚠,几十秒后「✓ Ollama 模型: 1 个」)。
            ollama_status = Status.SKIPPED
            ollama_value = f"这次没查完（超过 {PROBE_DEADLINE_S['ollama']:.0f} 秒，多半是它正在起来；后面会再确认）"
            hint = None
        elif self.ollama_running:
            ollama_status, ollama_value, hint = Status.OK, "运行中", None
        elif self.ollama_installed:
            ollama_status, ollama_value, hint = Status.DEGRADED, "已安装，未运行", "ollama serve"
        else:
            ollama_status, ollama_value, hint = Status.DEGRADED, "未安装", ollama_install_hint()
        add(
            "Ollama",
            ollama_status,
            ollama_value,
            hint,
            models=list(self.ollama_models),
            timed_out="ollama" in self.probes_timed_out,
        )
        if self.ollama_models:
            add("本地模型", Status.OK, "、".join(self.ollama_models[:3]), None, all_models=list(self.ollama_models))
        return steps

    def to_rows(self) -> List[Tuple[str, Status, str, Optional[str]]]:
        """启动屏幕上的那几行:一样东西一行 ``(名字, 状态, 一句话, 怎么办)``。

        没有 Node.js / Ollama / 密钥不在这里报警:后台会去装,或者根本用不到 —— 由桌面窗口、AI 大脑那两行说。
        """
        rows: List[Tuple[str, Status, str, Optional[str]]] = []
        if not self.python_ok:
            need = f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
            rows.append(("Python", Status.FAILED, f"{self.python_version} 太旧", f"装 {need} 以上的"))
        elif not self.pip_ok:
            rows.append(("Python", Status.FAILED, "没有 pip", f"{sys.executable} -m ensurepip --upgrade"))
        else:
            rows.append(("Python", Status.OK, f"{self.python_version} · pip {self.pip_version}", None))
        if self.node_installed:
            npm = f" · npm {self.npm_version}" if self.npm_installed else ""
            rows.append(("Node.js", Status.OK, f"{self.node_version}{npm}", None))
        if self.env_exists:
            short = self.env_missing_count
            said = f"比模板少 {short} 项,按默认值走" if short else f"{self.env_example_total} 项齐全"
            # 少的那些都有默认值,不用人管;少了哪些在 logs/startup.txt 里
            rows.append(("配置 .env", Status.OK, said, None))
        return rows


# ── 逐项探测（每个都是纯函数：只读环境，不打印、不改环境） ─────────────


def _probe_python() -> Tuple[str, bool, str]:
    v = sys.version_info
    return f"{v.major}.{v.minor}.{v.micro}", (v.major, v.minor) >= MIN_PYTHON, sys.executable


def _probe_pip() -> Tuple[bool, str]:
    """问的是"**当前解释器**能不能装包"，不是"PATH 上有没有个叫 pip 的东西"。

    取 ``launch_desktop`` 的判据。见模块头 pip 那一条。
    """
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except Exception:
        return False, ""
    if r.returncode != 0:
        return False, ""
    # "pip 24.0 from /usr/lib/python3/dist-packages/pip (python 3.11)" → "24.0"
    parts = (r.stdout or "").split()
    return True, parts[1] if len(parts) > 1 else ""


def _probe_env_staleness(
    env_file: Optional[Path] = None, example_file: Optional[Path] = None
) -> Tuple[int, int, List[str]]:
    """``.env`` 比 ``.env.example`` 少了哪些键。返回 (示例总数, 缺失数, 前几个名字)。

    为什么值得单列一行事实
    ----------------------
    ``.env`` 是**一次性从 .env.example 复制**出来的，此后再没人把新增项补回去。
    实测这台机器：``.env.example`` 185 个键，``.env`` 只有 88 个 —— 也就是说
    后来加的 100 多个配置项**一直在跑代码里的默认值**，而没有任何地方会说一声。

    症状五花八门且都不指向根因：``python main.py --docker-full`` 报
    "TEMPORAL_DB_PASSWORD is missing"（那 5 个 compose 必填变量正是缺的一部分）、
    某个新功能"开关设了没反应"（键名根本不在 .env 里）。

    判据上的两个细节
    ----------------
    1. **要并上密钥库 secrets.env 与 os.environ**。密钥经设置面板保存后会收敛进
       secrets.env（见模块头 API Key 那一条），只比 ``.env`` 会把它们全报成缺失。
    2. **只报键名，不碰值**。键名本来就写在提交进仓库的 ``.env.example`` 里；
       值一个字都不读、不打 —— 与 ``scripts/verify_provider_apis.py`` 同一条约束。
    """

    def _keys_of(path: Optional[Path]) -> List[str]:
        out: List[str] = []
        if path is None or not path.is_file():
            return out
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return out
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            out.append(line.split("=", 1)[0].strip())
        return out

    example_path = example_file if example_file is not None else (PROJECT_ROOT / ".env.example")
    env_path = env_file if env_file is not None else ENV_FILE

    expected = _keys_of(example_path)
    if not expected:
        return 0, 0, []

    have = {k.upper() for k in _keys_of(env_path)}
    have |= {k.upper() for k in os.environ}
    try:
        from core.config_store import get_config_store  # 原先写成不存在的 core.unified.config_store,一直没数上

        have |= {k.upper() for k in get_config_store().read_secrets()}
    except Exception:  # noqa: BLE001
        pass

    missing = [k for k in expected if k.upper() not in have]
    return len(expected), len(missing), missing[:6]


def _llm_provider_key_names() -> frozenset:
    """大模型厂商密钥的变量名全集(来自唯一权威 ``core.provider_registry``)。"""
    try:
        from core.provider_registry import PROVIDER_REGISTRY
    except Exception:  # noqa: BLE001 — 取不到就退回按名字猜
        return frozenset()
    names = {"LLM_API_KEY"}
    for p in PROVIDER_REGISTRY:
        if p.get("env_key"):
            names.add(str(p["env_key"]).upper())
        names.update(str(a).upper() for a in (p.get("alt_env") or []))
    return frozenset(names)


def _probe_api_keys(env_file: Optional[Path] = None) -> int:
    """.env **与**密钥库 secrets.env 合起来数，并过滤占位符。

    取 ``main.py`` 的判据。见模块头 API Key 那一条。

    ``env_file`` 由调用方传入（默认用模块常量）：**路径的所有权在调用方**。
    否则同一个 ``.env`` 会在 ``main`` / ``launch_desktop`` / 这里各有一份模块级
    常量，改一处漏两处 —— 那正是这次统一要消掉的东西。它同时也是测试注入点。
    """
    env_path = env_file if env_file is not None else ENV_FILE
    seen: set = set()
    try:
        from core.credential_vault import PLACEHOLDER_PREFIXES
    except Exception:
        PLACEHOLDER_PREFIXES = ("your_", "example", "changeme", "<")  # type: ignore[assignment]

    provider_keys = _llm_provider_key_names()

    def _accept(key: str, val: str) -> bool:
        val = (val or "").strip()
        k = key.strip().upper()
        # 只数**大模型**的密钥。以前按名字里带 "KEY" 数,于是 .env.example 自带的
        # MINIO_ACCESS_KEY=minioadmin、GALAXY_STOP_KEY=true 被当成"API Key 2 个",
        # 而同一屏的配置检查却说一家大模型密钥都没有。
        is_llm_key = k in provider_keys if provider_keys else any(t in k for t in _KEY_TOKENS)
        return bool(val) and not val.lower().startswith(PLACEHOLDER_PREFIXES) and is_llm_key

    try:
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, _, val = line.partition("=")
                    if _accept(key.strip(), val):
                        seen.add(key.strip().upper())
    except Exception:
        pass

    try:
        from core.config_store import get_config_store

        for key, val in get_config_store().read_secrets().items():
            if _accept(key, val):
                seen.add(key.upper())
    except Exception:
        pass

    return len(seen)


def _probe_npm() -> Tuple[bool, str, Optional[str]]:
    """用 ``which`` 解析出的**绝对路径**调用，不传裸 ``"npm"``。

    取 ``main.py`` 的判据。见模块头 npm 那一条（Windows ``npm.cmd`` / PATHEXT）。
    """
    exe = shutil.which("npm")
    if not exe:
        return False, "", None
    try:
        r = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
        return True, (r.stdout.strip() if r.returncode == 0 else ""), exe
    except Exception:
        return True, "", exe


def _probe_node() -> Tuple[bool, str]:
    exe = shutil.which("node")
    if not exe:
        return False, ""
    try:
        r = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
        return True, (r.stdout.strip() if r.returncode == 0 else "")
    except Exception:
        return True, ""


def _probe_electron(npm_ok: bool, electron_dir: Optional[Path] = None) -> Tuple[bool, str]:
    """完整性检查，不是"目录在不在"。

    取 ``main.py`` 的判据。见模块头 Electron 那一条（残缺安装）。
    ``electron_package_intact`` 不可用时才退化成看目录，并如实标记
    ``"fallback-dir-exists"`` —— 让人知道这一次的结论**没那么硬**。
    """
    root = electron_dir if electron_dir is not None else ELECTRON_DIR
    if not npm_ok:
        return False, "missing"
    try:
        from core.electron_launch_guard import electron_package_intact

        if electron_package_intact(str(root)):
            return True, "intact"
        return False, "partial" if (root / "node_modules").exists() else "missing"
    except Exception:
        exists = (root / "node_modules").exists()
        return exists, "fallback-dir-exists" if exists else "missing"


#: Electron 探测词 → 屏幕上的人话。键与 ``_probe_electron`` 的返回值一一对应；
#: 表里没有的词原样显示（宁可露出原词，也不瞎编一个说法）。
_PROBE_SAID = {
    "intact": "已就位",
    "partial": "装了一半,还得补齐",
    "missing": "还没装",
    "fallback-dir-exists": "目录在,但查不出完不完整",
}


#: Ollama 的本地 HTTP 口。它自己的默认值,``OLLAMA_HOST`` 可覆盖。
OLLAMA_DEFAULT_HOST = "127.0.0.1:11434"


def _ollama_api_base() -> str:
    """Ollama 的 HTTP 地址。读它自己的 ``OLLAMA_HOST`` 约定,不另立一份。"""
    host = (os.environ.get("OLLAMA_HOST") or "").strip() or OLLAMA_DEFAULT_HOST
    if "://" in host:
        return host.rstrip("/")
    return f"http://{host}"


def _probe_ollama_over_http() -> Optional[Tuple[bool, bool, List[str]]]:
    """问 Ollama 自己的 HTTP 口。**答上来就是最硬的证据**,答不上来返回 None。

    为什么要有这一条(所有者真机:第一次启动没认出来,第二次才认上):

    只走 ``shutil.which`` + ``ollama list`` 有两个都在首启命中的弱点 ——

    1. ``which`` 查的是**本进程启动那一刻**的 PATH。Windows 上刚装完 Ollama,
       安装器改的是注册表里的 PATH,已经跑着的父进程(以及它 spawn 出来的我们)
       拿到的还是旧副本;要等下次开新会话才有。于是"装了却查不到"。
    2. ``ollama list`` 要起一个子进程。首启时文件缓存是冷的、杀软还在逐个扫,
       这一下就可能拖过墙钟上界 —— 拿到兜底值 ``(False, False, [])``。

    HTTP 这条路两个弱点都没有:不查 PATH、不起子进程,本机回环几毫秒就回。
    它答上来就同时证明了"装了"和"在跑",还顺带把模型列表给全了。

    返回 ``None`` 表示**这条路没问过**(连不上/超时/格式不认识),不是
    "没装" —— 调用方接着走命令行那条路,不许把 None 当成否定结论。
    """
    try:
        import json as _json
        import urllib.request

        with urllib.request.urlopen(f"{_ollama_api_base()}/api/tags", timeout=2.0) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            payload = _json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 —— 连不上只说明"这条路没问到",不说明没装
        return None
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None
    names = [m.get("name", "") for m in models if isinstance(m, dict) and m.get("name")]
    return True, True, names


def ollama_install_hint(system: Optional[str] = None) -> str:
    """按本机系统给**能照抄**的 Ollama 安装方式。

    以前 Windows 上也打印 ``curl -fsSL https://ollama.com/install.sh | sh`` ——
    PowerShell 里 ``curl`` 是 ``Invoke-WebRequest`` 的别名、也没有 ``sh``,照抄只会报错。
    """
    import platform  # noqa: PLC0415

    name = (system or platform.system() or "").lower()
    if name == "windows":
        return "winget install Ollama.Ollama(或下载安装包 https://ollama.com/download/windows)"
    if name == "darwin":
        return "brew install ollama(或下载 https://ollama.com/download/mac)"
    return "curl -fsSL https://ollama.com/install.sh | sh(或看 https://ollama.com/download)"


def reprobe_ollama(on_event: Optional[Callable[[str, str, str], None]] = None) -> Tuple[bool, bool, List[str], bool]:
    """再查一次 Ollama,仍然有墙钟上界。返回 ``(装了, 在跑, 模型, 这次查完了没有)``。

    给依赖阶段用:Phase 0 那次超时多半是首启冷缓存,几十秒后再问通常秒回。
    """
    (installed, running, models), finished = _run_with_deadline("ollama", _probe_ollama, (False, False, []), on_event)
    return installed, running, list(models), finished


def _probe_ollama() -> Tuple[bool, bool, List[str]]:
    """装没装 + 在不在跑 + 有哪些模型。

    后两项取 ``launch_desktop`` 的判据 —— ``main.py`` 只查了"装没装"，
    而"装了但没起来"和"起来了但一个模型都没有"是完全不同的处境。

    两条路,强的排前面:先问 HTTP(见 :func:`_probe_ollama_over_http`),
    问不到再走 PATH + ``ollama list``。
    """
    via_http = _probe_ollama_over_http()
    if via_http is not None:
        return via_http
    if shutil.which("ollama") is None:
        return False, False, []
    try:
        r = subprocess.run(
            ["ollama", "list"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8
        )
    except Exception:
        return True, False, []
    if r.returncode != 0:
        return True, False, []
    models: List[str] = []
    for idx, line in enumerate((r.stdout or "").strip().splitlines()):
        if not line.strip():
            continue
        if idx == 0 and line.split()[:1] == ["NAME"]:  # 跳过表头
            continue
        models.append(line.split()[0])
    return True, True, models


#: 每一项探测最多等多久(秒)。**这是墙钟上界,不是子进程的超时。**
#:
#: 两者的区别是这次要修的东西:``subprocess.run(timeout=)`` 只管它自己起的那个
#: 子进程,管不了探测里别的东西 —— 比如 ``shutil.which()``。Windows 的 PATH 里
#: 只要有一个掉线的网络盘,每一次 PATH 查找都会干等到 SMB 自己超时,而那期间
#: 屏幕上一个字都没有。
#:
#: 所以这里再加一层:到点就**放弃这一项**,如实记成"没等到",继续往下走。
PROBE_DEADLINE_S = {
    "pip": 20.0,
    "npm": 15.0,
    "node": 15.0,
    "ollama": 12.0,
    "electron": 10.0,
}

#: 屏幕上的名字。和 :data:`PROBE_DEADLINE_S` 同一批键 —— 少一个就会显示成键名。
PROBE_LABEL = {
    "pip": "pip",
    "npm": "npm",
    "node": "Node.js",
    "ollama": "Ollama",
    "electron": "Electron 依赖",
}

#: 事件状态。调用方(main.py)据此画转圈/打勾。
PROBE_START = "start"
PROBE_DONE = "done"
PROBE_TIMEOUT = "timeout"


def _start_probe(name: str, fn, fallback, on_event=None):
    """把一个探测**丢出去跑**,立刻返回一个句柄。不等它。

    并发是刻意的:五个探测彼此独立(唯一例外是 electron 要先知道 npm 在不在),
    而且全是等 IO。串行的话最坏耗时是**求和**,并发是**取最大** ——
    上一版把它改成并发正是为了这个,这次加上界时不能把它改回串行。
    """
    import threading  # noqa: PLC0415 —— 只此一处用到

    box: Dict[str, Any] = {"value": fallback}
    finished = threading.Event()

    def _work() -> None:
        try:
            box["value"] = fn()
        except Exception:  # noqa: BLE001 — 探测炸了就是探测不到,不该带崩启动
            box["value"] = fallback
        finally:
            finished.set()

    if on_event:
        on_event(name, PROBE_START, "")
    threading.Thread(target=_work, name=f"galaxy-probe-{name}", daemon=True).start()
    return name, finished, box, fallback


def _collect_probe(handle, started_at: float, on_event=None):
    """等一个已经在跑的探测,最多等到**它自己的**那条线。

    ``started_at`` 是这一批**共同的**起跑时刻 —— 上界按它算,所以五个探测的
    总耗时是"取最大"而不是"求和"。按各自的调用时刻算的话就又变回串行了。
    """
    name, finished, box, fallback = handle
    deadline = PROBE_DEADLINE_S.get(name, 15.0)
    remaining = deadline - (time.monotonic() - started_at)
    if remaining > 0 and finished.wait(timeout=remaining):
        if on_event:
            on_event(name, PROBE_DONE, "")
        return box["value"], True
    if on_event:
        # Ollama 没在跑时 `ollama list` 会先把它拉起来再等 —— 那不是「没回应」,是「还在起来」。
        on_event(
            name,
            PROBE_TIMEOUT,
            f"{deadline:.0f}s " + ("内没答完(多半是它正在起来)" if name == "ollama" else "没有回应"),
        )
    return fallback, False


def _run_with_deadline(name: str, fn, fallback, on_event=None):
    """跑一个探测,最多等 :data:`PROBE_DEADLINE_S` 那么久。**永不无限阻塞。**

    三条设计,每一条都对应一种真机上卡死的方式:

    1. **守护线程**。非守护线程会让解释器退出时 join 它们 —— 一个卡住的探测
       于是连 Ctrl+C 之后的收尾都能拖住。守护线程不会。
    2. **绝不 join 超时的那个**。``ThreadPoolExecutor`` 的 ``with`` 块退出时
       会 ``shutdown(wait=True)``,卡一个就全卡 —— 原来正是这么写的。
       这里到点就走人,把那个线程扔在后面自生自灭。
    3. **``result()`` 必须带上界**。原来是裸的 ``f.result()``,没有超时,
       一个探测挂住就整个 Phase 0 停在那里,而且屏幕上什么都不打。

    超时不是失败,是"没等到" —— 两者对下一步的含义不同,所以分开记。
    """
    handle = _start_probe(name, fn, fallback, on_event)
    return _collect_probe(handle, time.monotonic(), on_event)


def check_environment(
    *,
    env_file: Optional[Path] = None,
    electron_dir: Optional[Path] = None,
    on_event: Optional[Callable[[str, str, str], None]] = None,
) -> EnvReport:
    """跑完整套环境检查，返回事实。**不打印任何东西。**

    Args:
        env_file:     ``.env`` 的路径。**由调用方给**（``main.py`` 与
                      ``launch_desktop.py`` 各自持有自己的 ``ENV_FILE``），不给
                      则用模块常量。路径的所有权留在调用方，是为了不让同一个
                      文件在三个模块里各有一份常量 —— 改一处漏两处正是这次
                      统一要消掉的东西。
        electron_dir: 同理，Electron 目录。
        on_event:     进度回调 ``(探测名, 状态, 说明)``,状态见 ``PROBE_START`` /
                      ``PROBE_DONE`` / ``PROBE_TIMEOUT``。**给了才有实时进度** ——
                      不给的话行为和以前一模一样(这个函数仍然不打印任何东西)。
    """
    py_version, py_ok, py_exe = _probe_python()
    if not py_ok:
        # 版本不达标时提前返回：后面的探测（import core.*）在旧版本上本来就
        # 可能因语法/类型写法直接炸，那种崩溃会盖掉"你的 Python 太老了"这个
        # 唯一有用的信息。这是 launch_desktop 的 early-return，保留。
        return EnvReport(python_version=py_version, python_ok=False, python_executable=py_exe, pip_ok=False)

    # 五个外部探测**并发跑**,不再一个等一个。
    #
    # 它们各自都有超时(pip 15s / npm 10s / node 10s / ollama 8s),串行起来最坏
    # 要 43 秒 —— 而这 43 秒里 `[Phase 0] 环境检查` 底下**一个字都没有**:
    # check_environment 是"跑完全部再返回",调用方拿到结果才开始打行。
    # 真机上这正是「环境检查之后就停那儿了」的一半:Windows 上 npm 是 npm.cmd、
    # 起子进程要过 cmd.exe,再加上杀软逐个扫,单次探测比 Linux 慢一个量级。
    #
    # 这些探测彼此独立(唯一的例外是 electron 要先知道 npm 在不在),而且全是
    # 等子进程的 IO —— 线程池正好。最坏耗时从"求和"变成"取最大"。
    # 每一项各自跑、各自有墙钟上界,谁都拖不住谁 —— 见 _run_with_deadline
    # 里那三条(守护线程 / 不 join 超时的 / result 必须带上界)。
    #
    # 上一版是 ThreadPoolExecutor + 裸 f.result():那个 with 块退出时会 join
    # 全部工作线程,而 result() 没有超时。任何一项挂住,Phase 0 就停在那里,
    # 屏幕上一个字都没有 —— 所有者反馈的"卡在零步骤上,半天不出来"。
    timed_out: List[str] = []

    def _probe(name, fn, fallback):
        value, ok = _run_with_deadline(name, fn, fallback, on_event)
        if not ok:
            timed_out.append(name)
        return value

    started_at = time.monotonic()
    handles = [
        _start_probe("pip", _probe_pip, (False, ""), on_event),
        _start_probe("npm", _probe_npm, (False, "", None), on_event),
        _start_probe("node", _probe_node, (False, ""), on_event),
        _start_probe("ollama", _probe_ollama, (False, False, []), on_event),
    ]
    collected = {}
    for handle in handles:
        value, ok = _collect_probe(handle, started_at, on_event)
        collected[handle[0]] = value
        if not ok:
            timed_out.append(handle[0])

    pip_ok, pip_version = collected["pip"]
    npm_ok, npm_version, npm_path = collected["npm"]
    node_ok, node_version = collected["node"]
    ollama_installed, ollama_running, ollama_models = collected["ollama"]

    # electron 那一条要用 npm 的结论,所以排在后面(它自己不起子进程,只看文件)。
    electron_ok, electron_probe = _probe("electron", lambda: _probe_electron(npm_ok, electron_dir), (False, "missing"))

    env_path = env_file if env_file is not None else ENV_FILE
    env_exists = env_path.exists()
    _env_total, _env_missing, _env_sample = _probe_env_staleness(env_path)

    return EnvReport(
        python_version=py_version,
        python_ok=True,
        python_executable=py_exe,
        pip_ok=pip_ok,
        pip_version=pip_version,
        env_exists=env_exists,
        env_size_bytes=env_path.stat().st_size if env_exists else 0,
        api_keys_configured=_probe_api_keys(env_path),
        env_example_total=_env_total,
        env_missing_count=_env_missing,
        env_missing_sample=_env_sample,
        npm_installed=npm_ok,
        npm_version=npm_version,
        npm_path=npm_path,
        node_installed=node_ok,
        node_version=node_version,
        electron_deps_ok=electron_ok,
        electron_probe=electron_probe,
        probes_timed_out=list(timed_out),
        ollama_installed=ollama_installed,
        ollama_running=ollama_running,
        ollama_models=ollama_models,
    )


__all__ = [
    "MIN_PYTHON",
    "EnvReport",
    "check_environment",
]
