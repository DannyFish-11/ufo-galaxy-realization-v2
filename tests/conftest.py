"""
Galaxy - Test Configuration
================================

Shared fixtures and configuration for all tests.
"""

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# 顶层模块名劫持防护：`import main` 必须拿到仓库根的 main.py
# ---------------------------------------------------------------------------
# 本仓有 128 个 ``nodes/*/main.py``。任何一个测试只要把某个节点目录插进
# ``sys.path``（``tests/integration/test_node108_metacognition.py:22`` 与
# ``tests/test_pr_a_multi_device_runtime_wiring.py:801`` 都这么干），此后
# 全进程的 ``import main`` 就可能解析到那个节点的 main.py —— 而且一旦被
# ``sys.modules`` 缓存，同分片里后续所有用例都跟着中招。
#
# CI 实证（test-shard (4)）：
#     AttributeError: <module 'main' from '.../nodes/Node_113_AndroidVLM/main.py'>
#     has no attribute 'ENV_FILE'
# 受害者是 test_phase0_env_check_secrets_banner.py 与
# test_setup_wizard_container_runtime.py —— 它们自己完全正确，单独跑必过，
# 只有在分片里排到污染者之后才挂。
#
# 与 test_no_test_hijacks_a_singleton.py 守的是同一类问题（进程级全局被某个
# 用例改写后不还原），只是这次被劫持的是**模块名空间**而不是单例对象。
#
# 这里在每个用例前做两件事：
#   1. 保证 PROJECT_ROOT 仍排在 sys.path 最前（有人 insert(0, 节点目录) 就纠正）；
#   2. 若 sys.modules["main"] 已经指向仓库外的文件，就逐出，让下次 import 重新解析。
# 两者都只在**检测到被污染时**动手，正常情况零开销、零行为改变。

_TOP_LEVEL_NAMES_TO_PROTECT = ("main",)


# ---------------------------------------------------------------------------
# 被跑挂的测试留在树里的"挪走的源文件"：开跑前先修回来
# ---------------------------------------------------------------------------
# ``tests/test_launcher_doctor.py::test_cli_exits_nonzero_when_a_module_goes_missing``
# 是一条对照实验:它**真的**把 ``launcher/shell.py`` 挪成 ``_shell_doctor_probe.bak``,
# 确认体检会因此变红 —— 一个永远绿的体检比没有体检更糟。它有 try/finally 兜底。
#
# 但 ``finally`` 挡不住进程被**信号打死**:跑测试的 shell 超时被 SIGTERM/SIGKILL,
# 子进程 pytest 跟着没了,``finally`` 一行都不执行,树里就留下一个
# ``_shell_doctor_probe.bak``,而 ``launcher/shell.py`` **不见了**。
#
# 这不是"多一个临时文件"那么轻:实测发生过一次,随后的 ``git add -A`` 把这个状态
# 提交了进去 —— git 记成一次 rename(``shell.py => _shell_doctor_probe.bak``),
# 一个真实模块就这么从提交里消失了,靠仓库卫生检查才拦下来。
#
# 所以这里在**会话开始前**修:留下的 .bak 挪回原名。信号杀不掉的东西,只能靠
# 下一次开跑时自愈。同一条修复对 CI 与本地一样有效。


def _repair_files_moved_aside_by_a_killed_run() -> None:
    """把上一次跑挂时留下的"挪走的源文件"放回原位。"""
    moved_aside = {
        PROJECT_ROOT / "launcher" / "_shell_doctor_probe.bak": PROJECT_ROOT / "launcher" / "shell.py",
    }
    for bak, original in moved_aside.items():
        if not bak.exists():
            continue
        if original.exists():
            # 两个都在:原文件已被别处恢复,.bak 是纯残留,删掉即可。
            bak.unlink()
            continue
        shutil.move(str(bak), str(original))
        print(f"conftest: 上次跑挂留下的 {bak.name} 已还原为 {original.name}")


_repair_files_moved_aside_by_a_killed_run()


def _restore_project_root_import_precedence() -> None:
    """把 PROJECT_ROOT 拉回 sys.path 首位，并逐出被劫持的顶层模块。"""
    root = str(PROJECT_ROOT)
    if sys.path and sys.path[0] != root:
        # 不删除别人加的路径（可能确实需要），只是把仓库根重新排到最前。
        if root in sys.path:
            sys.path.remove(root)
        sys.path.insert(0, root)

    for name in _TOP_LEVEL_NAMES_TO_PROTECT:
        mod = sys.modules.get(name)
        if mod is None:
            continue
        origin = getattr(mod, "__file__", None)
        if not origin:
            continue
        try:
            resolved = Path(origin).resolve()
        except (OSError, ValueError):
            continue
        # 仓库根下的 main.py 才是对的；nodes/*/main.py 之类一律逐出。
        if resolved != (PROJECT_ROOT / f"{name}.py").resolve():
            sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def _guard_top_level_module_hijack():
    """每个用例前后都校正一次 —— 前置保证自己拿到对的，后置不留给下一个。"""
    _restore_project_root_import_precedence()
    yield
    _restore_project_root_import_precedence()


# Set test environment variables
os.environ.setdefault("GALAXY_MODE", "test")
os.environ.setdefault("GALAXY_DEV_MODE", "1")
os.environ.setdefault("PYTHONPATH", str(PROJECT_ROOT))
# Auth is secure-by-default (GALAXY_AUTH_ENABLED=true): provide a test token so
# gateway lifespan auth validation passes (DEV_MODE no longer bypasses auth).
os.environ.setdefault("GALAXY_API_TOKEN", "galaxy-test-token")


# ---------------------------------------------------------------------------
# 把"会落盘的运行时数据"整体引到临时目录
# ---------------------------------------------------------------------------
# 有两条持久化路径会在跑测试时改写【被 git 跟踪的文件】：
#
#   1. CapabilityManager.register_capability() → config/capabilities.json
#      默认目录基于 __file__ 算,是仓库绝对路径,换 CWD 躲不掉。
#   2. KnowledgeBaseSystem.add_knowledge()    → knowledge_db/knowledge_entries.json
#      默认目录是 CWD 相对的 "./knowledge_db",而测试从仓库根启动。
#
# 后果不只是 git status 变脏：capabilities.json 会被测试期间注册的能力覆盖,
# 谁先跑就写谁的,本地跑完一次全套再 commit 就可能把测试产物提交进去
# （knowledge_db/knowledge_entries.json 就是这么进的仓库）。
#
# 这里在【模块级】设置,而不是用 fixture：CapabilityManager 是进程单例,config_dir
# 在第一次构造时就固定了,而那次构造可能发生在任何一个测试的 import 期间 —— 等到
# fixture 跑已经晚了。
_RUNTIME_TMP = tempfile.mkdtemp(prefix="galaxy-test-runtime-")
atexit.register(shutil.rmtree, _RUNTIME_TMP, ignore_errors=True)

# 能力配置：把仓库里的真实 capabilities.json 拷进临时目录,这样 _load_capabilities()
# 读到的内容与生产完全一致,只有【写】被引开。不拷的话能力表会从空开始,行为就变了。
_TMP_CONFIG_DIR = Path(_RUNTIME_TMP) / "config"
_TMP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
_REAL_CAPABILITIES = PROJECT_ROOT / "config" / "capabilities.json"
if _REAL_CAPABILITIES.is_file():
    shutil.copy2(_REAL_CAPABILITIES, _TMP_CONFIG_DIR / "capabilities.json")

# Android 设备状态 store：默认落在 tempfile.gettempdir()/galaxy_android_device_state_store.json，
# 也就是【整机共享的一个固定路径】，而且跨进程、跨测试轮次长期残留。
#
# 后果不只是脏文件。core.dual_repo_system_completeness_review 的 cross_repo_evidence
# 档位是这么判的：
#
#     runtime_cross_repo_activated = get_device_ecosystem_summary()["total_devices_with_snapshot"] > 0
#     label = complete if not gaps else evidence_gap
#
# 只要曾经有任意一条设备快照落过盘，那个 gap 就消失、档位升到 complete，于是
# tests/test_final_integrated_audit_verdict.py::...::test_I03_cross_repo_evidence_gap_consistent
# （断言必须是 evidence_gap）失败 —— 而且是**永久**失败：污染写进了 /tmp，之后每个
# 新进程读到的都是脏值，重跑、换分支都不会自愈，除非有人手动删文件。
#
# 这也是它在 CI 上表现为"顺序依赖"的原因：runner 的 /tmp 是干净的，所以要等同一分片里
# 某个先跑的测试写进快照，后面的 I03 才翻档。谁先跑取决于分片怎么切 —— 于是新增一个
# 测试文件就可能让它红/绿翻转，而真正的原因和那个新文件毫无关系。
#
# 该模块本身已经支持 ANDROID_DEVICE_STATE_STORE_PATH 覆盖，所以这里不必改生产代码，
# 把它引到本次会话的临时目录即可。
os.environ["ANDROID_DEVICE_STATE_STORE_PATH"] = str(Path(_RUNTIME_TMP) / "android_device_state_store.json")

# 运行时数据目录：15 个生产模块把**持久化状态**落在 ``$GALAXY_DATA_DIR``（缺省
# 就是仓库里的 data/）—— 幂等集合、生命周期快照、重放审计、mesh 会话、设备令牌…
# 它们全都是「写进去就长期留着」的语义，这正是生产要的，但在测试里意味着
# **本次运行的结果会改变下一次运行的判定**。
#
# 实证（本轮定位到的真实故障）：
#     tests/test_prd_goal_result_canonical_handling.py::
#         TestHandleGoalExecutionResultStoreSignature::test_store_task_result_called_with_dict
#
# 它喂一条 task_id="store-task-1" 的终态结果，断言 store_task_result 被调用一次。
# 第一次跑：通过，同时 UnifiedResultIngress 把幂等键
# ``goal_execution_result:store-task-1`` 写进了 data/result_idempotency_set.json。
# 第二次跑：handle_goal_execution_result 的重复前置检查命中该键，
# ``_ger_prechecked_duplicate=True`` → 整段内存回流被跳过 → 捕获到 0 次调用 → 失败。
# 实测三连跑：pass / fail / fail，且**此后永远 fail**，除非有人手动删那个文件。
#
# 这就是它在分片里被误读成"顺序依赖"的原因：CI 每次都是全新 clone 所以恒绿；
# 本地同一工作树跑过一轮之后，谁红谁绿只取决于**上一轮**写了什么，与本轮的
# 测试顺序毫无关系。和上面 ANDROID_DEVICE_STATE_STORE_PATH 那段是同一种病，
# 只是这次的残留落在仓库的 data/ 下而不是 /tmp。
#
# 生产代码无需改动：这 15 个模块本来就都认 GALAXY_DATA_DIR（有几个模块的注释里
# 把"必须认这个变量"写成了明确约定）。目录先建出来，避免只做追加写的模块
# （replay_audit.jsonl 等）在父目录不存在时报错。
_TMP_DATA_DIR = Path(_RUNTIME_TMP) / "data"
_TMP_DATA_DIR.mkdir(parents=True, exist_ok=True)

# 跨设备消息总线：测试期间一律关掉。
#
# 与上面那条 /tmp store 是同一类污染，但更重：core.nats_server.EmbeddedNATSServer
# 在连不上 NATS 时会**自动下载 nats-server 二进制**装进 ~/.lumiv/bin，再拉起一个
# 监听 0.0.0.0:4222、**脱离测试进程长期存活**的常驻服务。也就是说跑一次测试会给这台
# 机器留下一个装好的二进制 + 一个常驻进程 + 一个被占的端口。
#
# 直接后果是 tests/test_mesh_worker_panel_toggle.py::TestWorkerToggleEndpoint::
# test_enable_returns_immediately_with_starting_true 的**永久红**：它断言 NATS 不可达
# 时 WorkerRuntime 必须如实落地 last_error（running 保持 False）。第一次跑的时候本机
# 确实没有 NATS —— 但那一次跑**自己**把服务器装上并拉起了；从此每个新进程都连得上，
# running 变 True，断言恒挂。重跑、换分支、清 workspace 都不自愈，除非有人手动杀进程。
#
# 它在 CI 上表现为"某个分片偶发失败"：runner 是干净的，所以要等同一分片里某条更早的
# 用例先把服务器拉起来，后面这条才翻红 —— 于是重新分片就能让红绿翻转，而真正的原因
# 和分片毫无关系。（和 I03 那条一模一样的套路。）
#
# core.nats_server / core.nats_bus 现在真正认这个开关（此前只有 unified_launcher 认，
# 提示文案却一直在教用户设它），关掉后总线降级为进程内内存 pub/sub：同进程内的
# publish/subscribe 语义完整保留，只是不再有网络、不再装东西、不再留常驻进程。
# 确需验证开关本身的用例（test_clone_to_use_startup_hardening 等）自己 monkeypatch 覆盖。
os.environ["GALAXY_NATS_ENABLED"] = "false"

# 任务状态落盘(GALAXY_DURABLE_EXEC)产品默认是开的,测试里一律关掉:它会把"这个进程里所有任务图节点"写进检查点,
# 而 TaskGraphRuntime 构造时又从同一份检查点重建 —— 同一个进程里前面用例留下的节点会被后面新建的实例读到,
# 和上面那几条是同一种"上一个用例改变下一个用例判定"的病。要验证落盘的用例(test_task_graph_durable_resume 等)
# 自己 monkeypatch 打开,并把 GALAXY_TASK_GRAPH_STATE_PATH 指到自己的临时目录。
os.environ["GALAXY_DURABLE_EXEC"] = "false"

# 以上几个都是硬设而非 setdefault：隔离不能被外部环境里一个残留的变量悄悄取消掉。
os.environ["GALAXY_CONFIG_DIR"] = str(_TMP_CONFIG_DIR)
os.environ["GALAXY_KNOWLEDGE_DIR"] = str(Path(_RUNTIME_TMP) / "knowledge_db")
os.environ["GALAXY_DATA_DIR"] = str(_TMP_DATA_DIR)

# 上面把数据目录指到了临时目录,可「旧位置兜底」(``core.data_paths.data_path_or_legacy``)会把它绕回去:
# 临时目录里还什么都没有,仓库里的 ``data/sessions.json``、``runtime/*.json`` 却在 —— 于是会话、
# 会话证据链、面板最近一次操作、任务分配真相……照旧读写**开发者自己的**数据(真跑核对过:
# 仓库 data/sessions/ 下留着 s6、sess_role_test 这些测试会话)。兜底是给真机迁移用的,测试里
# 仓库自己的旧位置一律不算;测试自己在临时目录里摆的旧位置(验证兜底本身的用例)照旧生效。
import core.data_paths as _data_paths  # noqa: E402

_REAL_OR_LEGACY = _data_paths.data_path_or_legacy


def _no_repo_legacy(name, *legacy):
    outside = [old for old in legacy if not Path(old).resolve().is_relative_to(PROJECT_ROOT)]
    return _REAL_OR_LEGACY(name, *outside)


_data_paths.data_path_or_legacy = _no_repo_legacy

# ── 鉴权：整套测试跑在**生产形态**下 ──
#
# ``GALAXY_AUTH_ENABLED`` 的默认已翻成 true（见 core/auth.py：只要存在一条公网
# 可达的路，"只在局域网里"这个前提就没了）。于是测试面临一个选择：
#
#   (a) 在 conftest 里把鉴权关掉 —— 一行搞定，所有用例照旧绿；
#   (b) 让它开着，并配一枚固定的测试令牌，需要的用例自己带上。
#
# 选 (b)。选 (a) 的话，整套测试跑的就是一个**生产里不存在**的形态：任何一条
# "某端点忘了走鉴权"的回归都不会有测试发现，因为测试里鉴权根本没启用。
# 这正是这次改默认要消除的那类盲区，不该在测试侧原样重建一遍。
#
# 代价是需要访问受保护端点的用例得显式带令牌 —— 用 ``auth_headers`` fixture，
# 或直接读 ``GALAXY_TEST_API_TOKEN``。这个代价是**对的**：它让"这个端点要鉴权"
# 在测试里也是一件看得见的事。
#
# 要验证"没有任何令牌"的用例（test_no_server_tokens_fails_closed 等）自己
# ``monkeypatch.delenv`` 覆盖即可。
GALAXY_TEST_API_TOKEN = "galaxy-test-suite-token-0123456789abcdef"
os.environ["GALAXY_API_TOKEN"] = GALAXY_TEST_API_TOKEN


@pytest.fixture(autouse=True)
def _no_real_tailnet_node_in_tests(monkeypatch):
    """仓库带着真的内网节点程序(Windows)。单元测试不许真把它起起来、真去连会合服务器。"""
    from core import tailnet_node

    monkeypatch.setattr(tailnet_node, "BIN_DIR", tailnet_node.BIN_DIR / "not-in-tests")


@pytest.fixture(autouse=True)
def _no_desktop_surface_in_tests(request, monkeypatch):
    """**没有一条单元测试该去联网跑 `npm install`。**

    ``SystemOrchestrator.run_startup_sequence()`` 的 DESKTOP_SURFACE 阶段在
    electron 包不完整时会真的 shell 出去装依赖。而那条路上的超时嵌套是反的:
    子进程自己的 timeout 与 pytest-timeout 都是 120 秒,**内层不小于外层**,于是
    生产代码里那句 "npm install timed out after 120s" 的优雅降级永远到不了 ——
    这条测试只有两种结局:秒过,或者硬超时。本地复现不出来,只因为本地要么依赖
    装好了(跳过安装)、要么根本装不通(秒退);CI runner 上 registry 可达、又并发
    二十来个作业时,那次安装就撞穿 120 秒。

    **为什么放在 conftest 而不是某个测试文件里。**

    这个坑我按文件补过两次,两次都补漏了:头一次挂在
    ``test_batch_pr2_startup_orchestrator.TestSystemOrchestrator`` 上(同文件的
    ``TestHookRegistration`` 照旧超时),第二次提到那个文件的模块级(而
    ``test_pr4_v6_boundary_integration`` 又超时)。全仓一共**五个**文件调
    ``run_startup_sequence()``。

    按「我这次看到的那一组」圈范围,就会一直漏下去。判据其实是套件级的:
    *这个测试套件里不许有测试去跑 npm install*。所以它落在 conftest。

    真要验那条路的测试,用 ``@pytest.mark.real_desktop_surface`` 显式声明 ——
    **说出来**,而不是碰巧没被挡住。
    """
    if request.node.get_closest_marker("real_desktop_surface"):
        return
    monkeypatch.setenv("GALAXY_SKIP_DESKTOP_SURFACE", "true")


@pytest.fixture
def auth_headers():
    """访问受鉴权端点时带上的请求头。

    鉴权默认已开（见上面那段说明），所以 ``TestClient(app)`` 裸调受保护端点会
    401。用法：``TestClient(app, headers=auth_headers)``，或单次
    ``client.get(url, headers=auth_headers)``。
    """
    return {"Authorization": f"Bearer {GALAXY_TEST_API_TOKEN}"}


@pytest.fixture(scope="session")
def event_loop():
    """Create an event loop for the test session."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def project_root():
    """Return the project root directory."""
    return PROJECT_ROOT


@pytest.fixture
def nodes_dir():
    """Return the nodes directory."""
    return PROJECT_ROOT / "nodes"


@pytest.fixture
def config_dir():
    """Return the config directory."""
    return PROJECT_ROOT / "config"


# PR-18: Reset the recovery-readiness guard runtime before every test so that
# tests using the global singleton (ingest_delegated_execution_signal without
# guard_runtime) always start with a clean ring buffer.  Tests that need
# cross-call guard state (i.e. the PR-18 integration tests) use an explicit
# RecoveryReadinessRuntime() instance via the guard_runtime parameter and are
# unaffected by this reset.
@pytest.fixture(autouse=True)
def _reset_recovery_guard_runtime():
    """Auto-use: reset the global recovery-readiness runtime before each test."""
    try:
        from core.attached_runtime_recovery_readiness import (
            reset_recovery_readiness_runtime,
        )

        reset_recovery_readiness_runtime()
    except ImportError:
        pass
    yield


# PR-19: Reset the attached runtime session registry before every test so that
# tests using the global singleton always start with a clean registry.  Tests
# that need cross-call registry state use an explicit AttachedSessionRegistry()
# instance via the registry parameter and are unaffected by this reset.
@pytest.fixture(autouse=True)
def _reset_session_registry():
    """Auto-use: reset the global attached runtime session registry before each test."""
    try:
        from core.attached_runtime_session_registry import reset_session_registry

        reset_session_registry()
    except ImportError:
        pass
    yield


# 请求准入的全局仲裁器(``core.orchestration.global_arbiter``)也是进程级单例:一个测试的事件循环在请求
# 还没收尾时就关了(「Task was destroyed but it is pending!」),那个请求占的名额就永远不还 —— 同一来源
# 漏满 4 个以后,之后测试里这个来源的请求一进来就被以 AR_002 拒掉、根本走不到派发。分片里抓到过:
# tests/test_stop_while_it_acts.py 等 ambient 请求走到派发,5 秒没等到。每个测试从空名额开始。
@pytest.fixture(autouse=True)
def _fresh_admission_slots():
    try:
        from core.orchestration.global_arbiter import reset_global_arbiter
    except ImportError:
        yield
        return
    reset_global_arbiter()
    yield
    reset_global_arbiter()


# 节点激活执行器:``GalaxyUnified.__init__`` 会往 ``core.node_activation_policy`` 登记一个
# **真的会起子进程**的执行器(launcher_adapter.activate —— 生产里这正是它该做的)。
# 可它是进程级全局,登记了就不撤:任何一个测试只要构造过一次 GalaxyUnified,此后整个
# 会话里凡是触发"设备注册 / 首次能力请求"的测试,都会真的拉起节点进程。复测时抓到过:
# tests/test_device_drivers_are_reused_and_found.py 拉起 Node_33_ADB、
# tests/test_device_onboarding_taxonomy.py 拉起 Node_45_DesktopAuto,父进程是 1,
# 整套跑完仍然常驻。这里逐测试复原成测试开始前的样子。
@pytest.fixture(autouse=True)
def _no_leaked_node_activation_executor():
    """Auto-use: 测试里登记的节点激活执行器,测试结束就撤掉。"""
    mod = sys.modules.get("core.node_activation_policy")
    before = mod.get_activation_executor() if mod is not None else None
    yield
    mod = sys.modules.get("core.node_activation_policy")
    if mod is not None and mod.get_activation_executor() is not before:
        mod.set_activation_executor(before)


# 面板 feed 在 1 秒内被多路读取时共用同一份结果(core.routes.panel.build_panel_feed)。
# 它是进程级的:上一个测试算出的 feed 不能漏给下一个 —— 两次读取之间改过状态的用例会读到旧值。
@pytest.fixture(autouse=True)
def _reset_panel_feed_share():
    """Auto-use: 每个测试前清掉面板 feed 的共享结果。"""
    mod = sys.modules.get("core.routes.panel")
    if mod is not None:
        mod.reset_panel_feed_cache()
    yield


# 真相链没收口时会排一次【延迟数秒】的后台补跑(core.truth_chain_recovery)。不撤掉的话,
# 这个测试里排的补跑会在后面某个测试运行时到点,改写那时的全局账本 —— 又一个离污染源很远的
# 顺序依赖。这里逐测试取消未到点的补跑、清空内存状态(盘上的隔离文件在临时数据目录里)。
@pytest.fixture(autouse=True)
def _no_leaked_truth_chain_retries():
    """Auto-use: 测试里排下的真相链补跑,测试结束就取消。"""
    yield
    mod = sys.modules.get("core.truth_chain_recovery")
    if mod is not None:
        mod.get_truth_chain_recovery().reset()


# 灵动岛上的卡(core.island_cards)是进程单例,桌面操作、隔离队列、设备自登记的用例都会往上推。
# 不清掉的话,后面某个测「刚连上补发一份卡」的用例会读到前面留下的卡。
@pytest.fixture(autouse=True)
def _no_leaked_island_cards():
    """Auto-use: 测试里推上岛的卡,测试结束就清掉。"""
    yield
    mod = sys.modules.get("core.island_cards")
    if mod is not None:
        mod.get_island_cards().reset()


# 批准授权(core.autonomy_policy 的 GrantStore)是进程单例:一条用例批过「本会话」,没有对话 id 时就是进程期 ——
# 不清掉的话,后面问同一个动作的用例会直接拿到「已有授权」,根本不去问人(GitHub 插件「拒绝」那条曾因此读成批准)。
@pytest.fixture(autouse=True)
def _no_host_sandbox(monkeypatch):
    """Auto-use: 测试不去探这台机器上真在跑的沙箱节点(Node_09,7996)。

    隔离判据(``core.execution_isolation``)会探本机端口:开发机上正跑着 Galaxy 时,用例的代码就被交给那个沙箱 ——
    令牌对不上(用例用隔离的数据目录),结果 401、用例红,而 CI 上没有这个进程就全绿(第 9 轮,4 条)。
    要沙箱的用例自己 ``monkeypatch.setattr(ei, "_node09_port", lambda: 7996)`` 并注入探活客户端,照常生效。
    """
    import core.execution_isolation as _ei

    monkeypatch.setattr(_ei, "_node09_port", lambda: 0)
    monkeypatch.delenv("NODE09_SANDBOX_URL", raising=False)
    yield


@pytest.fixture(autouse=True)
def _no_leaked_approval_grants():
    """Auto-use: 测试里落下的批准授权与还在等人批的请求,测试结束就清掉(内存里的;落盘的「一直允许」各用例
    自己隔离数据目录)。待批请求不清,后面的用例一连上 WS 就会多收一帧 ``approvals``(整套跑才红、单跑全绿)。"""
    yield
    mod = sys.modules.get("core.autonomy_policy")
    if mod is not None:
        mod.reset_grant_store()
    registry = sys.modules.get("core.control_plane._globals")
    if registry is not None:
        registry._approval_registry = None
    # 在场桥共享的 IPC 会话:用例的循环关了就没人关它,退出时 aiohttp 记「Unclosed client session」。新循环上关掉
    bridge = sys.modules.get("core.lumiv_websocket_bridge")
    session = getattr(getattr(bridge, "GalaxyPresenceBridge", None), "_ipc_http_session", None)
    if session is not None and not session.closed:
        bridge.GalaxyPresenceBridge._ipc_http_session = None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(bridge._close_quietly(session))


# 反自激励门是带【时间状态】的进程单例:任何测试只要走过一次朗读路径
# (speak_response / IncrementalSpeaker),就会往门里登记一段"刚说过的话",而它在留存
# 窗口内(默认 6 秒 + 按文本长度估算的朗读耗时)会让所有以 recently_spoke() 为条件的
# 门判定为"AI 正在说话"。于是后续测试里 ambient 感知的音频通路会被静默跳过 —— 单文件
# 跑全绿、整套跑失败,而且失败点离真正的污染源很远。这里逐测试清零,消除顺序依赖。
@pytest.fixture(autouse=True)
def _reset_voice_echo_guard():
    """Auto-use: 每个测试前清空反自激励门的"刚说过的话",避免跨测试污染。"""
    try:
        from core.voice_echo_guard import reset_echo_guard

        reset_echo_guard()
    except ImportError:
        pass
    yield


# ---------------------------------------------------------------------------
# 硬件感知多模态路由(HA 层)—— 注入路由器的用例必须显式关掉它
# ---------------------------------------------------------------------------
#
# ``OpenClawd._select_multimodal_route`` 在问 MultiLLMRouter **之前**先问
# ``HardwareAwareMultimodalRouter``:本机(Ollama / HF VLM)只要有可用模型,它就直接
# 返回本地路由决策,**整个绕过**用例注入的那个 _FakeRouter。
#
# 于是这类用例的绿是靠"本机恰好没有本地模型"换来的 —— 而本项目的安装文档本身就要求
# 装 Ollama。按文档配好环境的开发者一跑测试就看到一片与自己改动无关的红,失败信息
# 完全不提"因为你装了 Ollama"(实测两种表现:route_type 从 native_multimodal 变成
# partial_multimodal;以及注入的路由器**一次都没被调到**,断言 calls[0] 直接
# IndexError)。CI 恒绿(runner 干净),只砸本机开发者。
#
# **这个坑已经踩到第二次了**,所以判据搬到这里、只留一份:
#
#   1. ``tests/test_pr52_desktop_native_ingress_backbone.py`` —— 第一次,当时在那个
#      文件里就地写了个 ``_disable_ha_router``;
#   2. ``tests/test_pr1304_presence_mode_runtime_driver.py`` —— 第二次,由
#      ``scripts/detect_environment_coupled_tests.py`` 的每日环境耦合扫描逮出来。
#
# 留两份的话,下一次有人改 HA 层的透明写法,必然只改到其中一份。
@pytest.fixture
def disable_ha_router():
    """返回一个 ``(oc) -> None`` 的函数,把 HA 层调成透明。

    ``route_hint_sync`` 返回 ``None`` 即 fallthrough 到被注入的路由器 —— 让那个
    _FakeRouter 真正成为本用例里的路由权威。这些用例断言的本来就是"给定路由决策后
    如何分级",不是"本机有没有本地模型"。

    做成 fixture 返回函数而不是 autouse:关掉 HA 层是**这一类**用例的前提,不是全仓
    前提。真正要测 HA 层的用例必须能拿到真的那一个。
    """
    from types import SimpleNamespace

    def _disable(oc) -> None:
        oc._ha_router = SimpleNamespace(route_hint_sync=lambda **_kw: None)

    return _disable


@pytest.fixture
def someone_clicks_yes(monkeypatch):
    """电脑前有人,新设备来配对时点了「批准」。没点、点了「不要」的情形见 test_a_new_device_needs_a_click.py。"""
    from core import pairing_consent

    async def yes(*_):
        return True, ""

    monkeypatch.setattr(pairing_consent, "ask_person", yes)
    pairing_consent.reset_pairing_consent()
    yield
    pairing_consent.reset_pairing_consent()
