"""节点:问模型就问你配的那个,没做成就说没做成,列出来的动作都能调,文件节点够得着你的文件但不乱碰。

这些都是把节点挨个真跑一遍时查出来的:只配了一家模型时写代码的节点把「未配置密钥」当代码交回来;查论文没密钥就编几篇;
无人机没连上也说连上了;目录里列着的动作一调就被白名单拒;参数里有个叫 command 的就崩。
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest

from core.node_tools import dispatch_nodes_tool


class FakeRouter:
    """代替主模型:记下被问了什么,回 ``answer``;``answer`` 是 None 就像一个模型都没配。"""

    def __init__(self, answer):
        self.answer, self.asked = answer, []
        self.adapters = {"fake": object()} if answer is not None else {}

    async def chat(self, messages, **options):
        self.asked.append((messages, options))
        if self.answer is None:
            return types.SimpleNamespace(content="还没有配模型", provider="none", model="none", tool_calls=None)
        calls = self.answer if isinstance(self.answer, list) else None
        text = None if calls else self.answer
        return types.SimpleNamespace(content=text, provider="fake", model="m", tool_calls=calls)


@pytest.fixture
def model(monkeypatch):
    def use(answer):
        router = FakeRouter(answer)
        monkeypatch.setattr("core.multi_llm_router.get_llm_router", lambda: router)
        return router

    return use


@pytest.fixture
def invoke(monkeypatch):
    """像模型那样调节点;要人批的一律批,并记下问了哪些。"""
    asked = []

    async def approve(**kw):
        asked.append(kw)
        return types.SimpleNamespace(approved=True, source="test", reason="")

    monkeypatch.setattr("core.approval_gate.request_approval", approve)

    def call(node, action, params):
        return asyncio.run(dispatch_nodes_tool("invoke", {"node": node, "action": action, "params": params}))

    call.asked = asked
    return call


CODE = "```python\nprint('hi')\n```"


@pytest.mark.parametrize(
    "node, action, params, answer, expect",
    [
        ("Node_101_CodeEngine", "generate_code", {"requirement": "打招呼"}, CODE, "print('hi')"),
        ("Node_101_CodeEngine", "refactor_code", {"code": "x=1"}, CODE, "print('hi')"),
        ("Node_102_DebugOptimize", "optimize_code", {"code": "x=1"}, CODE, "print('hi')"),
        ("Node_103_KnowledgeGraph", "reason", {"facts": ["a"], "question": "b"}, "所以是 c", "所以是 c"),
        ("Node_114_DocumentIntelligence", "summarize", {"text": "很长的一段话" * 20}, "一句话", "一句话"),
        ("Node_98_MultimodalFusion", "fuse", {"texts": ["a", "b"]}, "合起来", "合起来"),
        ("Node_87_ImageAnalysis", "describe", {"image_base64": "aGk="}, "一只猫", "一只猫"),
        ("Node_15_OCR", "ocr", {"image_path": "aGk="}, "发票 12 元", "发票 12 元"),
        ("Node_93_VideoProcessor", "summarize_video", {"frames": ["aGk="]}, "有人走过", "有人走过"),
        (
            "Node_130_AutonomousCoding",
            "generate_code",
            {"description": "打招呼", "target_files": ["a.py"]},
            CODE,
            "print('hi')",
        ),
    ],
)
def test_a_node_that_needs_a_model_asks_the_one_you_configured(
    invoke, model, monkeypatch, node, action, params, answer, expect
):
    for key in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    router = model(answer)
    out = invoke(node, action, params)
    assert out["success"] is True, out
    assert expect in json.dumps(out["result"], ensure_ascii=False) and router.asked

    model(None)
    out = invoke(node, action, params)
    assert out["success"] is False and "模型" in out["error"], out


def test_an_answer_without_code_is_not_reported_as_generated_code(invoke, model):
    model("我需要先知道你用什么框架")
    out = invoke("Node_130_AutonomousCoding", "generate_code", {"description": "x"})
    assert out["success"] is False and "什么框架" in out["error"]


def test_code_that_never_parses_is_given_up_on_after_one_repair(invoke, model):
    router = model("```python\ndef (\n```")
    out = invoke("Node_130_AutonomousCoding", "generate_code", {"description": "x", "target_files": ["a.py"]})
    assert out["success"] is False and "Syntax error" in out["error"]
    assert len(router.asked) == 2


def test_the_model_picks_a_registered_function_and_its_arguments(invoke, model):
    model([{"function": {"name": "calculate", "arguments": '{"expression": "6*7"}'}}])
    out = invoke("Node_107_FunctionCalling", "call", {"prompt": "六乘七", "tools": ["calculate"]})
    assert out["success"] is True and "42" in json.dumps(out["result"]), out


def test_one_router_serves_nodes_running_on_their_own_loops():
    """连接绑在建它的事件循环上:两个循环共用一个 client,后一个会读到别人的连接。"""
    from core.llm_adapters import BaseProviderAdapter

    adapter = BaseProviderAdapter(types.SimpleNamespace(name="x", source_type="api", timeout=5))

    async def client():
        first = await adapter._get_client()
        assert await adapter._get_client() is first
        return first

    a, b = asyncio.run(client()), asyncio.run(client())
    assert a is not b


# ── 说到做到 ─────────────────────────────────────────────────────────────────


def _load(node):
    from core.node_actions import _load as load
    from core.node_route_bridge import main_namespace

    return main_namespace(load(node))


def test_papers_are_never_made_up(invoke, monkeypatch):
    node = "Node_97_AcademicSearch"
    main = _load(node)
    monkeypatch.setattr(main, "IEEE_XPLORE_API_KEY", "", raising=False)
    out = invoke(node, "search", {"query": "agents", "source": "ieee", "save_to_memos": False})
    assert out["success"] is False and "IEEE_XPLORE_API_KEY" in out["error"]
    assert invoke(node, "search", {"query": "agents", "source": "nope"})["success"] is False


def test_a_drone_that_never_answers_is_not_connected(invoke, monkeypatch):
    main = _load("Node_43_MAVLink")
    closed = []
    link = types.SimpleNamespace(wait_heartbeat=lambda timeout: None, close=lambda: closed.append(1))
    monkeypatch.setattr(main, "pymavlink", types.SimpleNamespace(mavlink_connection=lambda *a, **k: link))
    out = invoke("Node_43_MAVLink", "connect", {"connection_string": "udp:127.0.0.1:14550"})
    assert out["success"] is False and "心跳" in out["error"] and closed


@pytest.mark.parametrize("ack, ok, says", [(0, True, ""), (4, False, "FAILED"), (None, False, "没有答复")])
def test_takeoff_succeeds_only_when_the_drone_says_so(invoke, monkeypatch, ack, ok, says):
    main = _load("Node_43_MAVLink")
    clock = iter([0.0, 1.0, 99.0, 99.0])
    monkeypatch.setattr(main, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    mavlink = types.SimpleNamespace(
        MAV_CMD_NAV_TAKEOFF=22,
        MAV_RESULT_ACCEPTED=0,
        enums={"MAV_RESULT": {4: types.SimpleNamespace(name="MAV_RESULT_FAILED")}},
    )
    monkeypatch.setattr(main, "pymavlink", types.SimpleNamespace(mavlink=mavlink))
    sent = []
    conn = types.SimpleNamespace(
        target_system=1,
        target_component=1,
        mav=types.SimpleNamespace(command_long_send=lambda *a: sent.append(a)),
        recv_match=lambda **k: None if ack is None else types.SimpleNamespace(command=22, result=ack),
    )
    monkeypatch.setitem(main.connections, "mav_t", conn)
    out = invoke("Node_43_MAVLink", "takeoff", {"connection_id": "mav_t", "altitude": 12})
    assert out["success"] is ok and says in str(out.get("error") or "")
    assert sent[0][2] == 22 and sent[0][-1] == 12


def test_frames_come_out_of_the_actual_video(invoke, tmp_path):
    cv2 = pytest.importorskip("cv2")
    numpy = pytest.importorskip("numpy")
    path = str(tmp_path / "v.avi")
    video = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
    if not video.isOpened():
        pytest.skip("这台机器的 opencv 不能写 MJPG")
    for i in range(20):
        video.write(numpy.full((48, 64, 3), i * 12, dtype=numpy.uint8))
    video.release()
    out = invoke("Node_93_VideoProcessor", "extract_frames", {"video_url": path, "max_frames": 3})
    assert out["success"] is True, out
    frames = out["result"]["frames"]
    assert [f["index"] for f in frames] == [0, 10, 19] or len(frames) == 3
    assert len({f["image_base64"] for f in frames}) == 3
    bad = tmp_path / "no.mp4"
    bad.write_text("不是视频")
    assert invoke("Node_93_VideoProcessor", "extract_frames", {"video_url": str(bad)})["success"] is False


def test_the_reason_a_node_gives_reaches_the_model():
    from core.node_tools import _unwrap

    def said(**result):
        return _unwrap(types.SimpleNamespace(success=True, result={"success": False, **result}, error=""))["error"]

    assert said(errors=["第 3 行语法错", "缺文件"]) == "第 3 行语法错；缺文件"
    assert said(detail="没连上") == "没连上"
    assert "没给原因" in said()


# ── 目录 ─────────────────────────────────────────────────────────────────────


def test_every_action_in_the_directory_is_one_the_whitelist_lets_through():
    from core.node_action_permissions import _load_permissions, evaluate_action_permission
    from core.node_actions import list_actions, node_dir

    for num in _load_permissions():
        folder = node_dir(str(num))
        names = [a.name for a in list_actions(folder)[0]]
        assert names, f"{folder} 一个动作都没列出来"
        refused = [n for n in names if not evaluate_action_permission(folder, n).allowed]
        assert not refused, f"{folder} 列了却不让调:{refused}"


def test_the_phone_node_lists_what_it_can_do_with_its_parameters():
    out = asyncio.run(dispatch_nodes_tool("list", {"node": "Node_33_ADB"}))
    actions = {a["action"]: [p["name"] for p in a["params"]] for a in out["actions"]}
    assert {"tap", "swipe", "input", "keyevent", "shell", "screenshot", "devices"} <= set(actions)
    assert {"x", "y"} <= set(actions["tap"])


def test_a_parameter_may_be_called_command(invoke):
    out = invoke("Node_122_Shell", "execute", {"command": "echo hi"})
    assert out["success"] is True and "hi" in json.dumps(out["result"]), out
    out = invoke("Node_122_Shell", "execute", {"command": "ls | head", "shell": True})
    assert out["success"] is False and "'|'" in out["error"]


# ── 文件 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def home(monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path

    for key in ("WORKSPACE_ROOT", "FILESYSTEM_BASE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "Desktop").mkdir()
    (tmp_path / "Desktop" / "笔记.txt").write_text("牛奶", encoding="utf-8")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_rsa").write_text("牛奶", encoding="utf-8")

    def fresh(node):
        path = Path(__file__).resolve().parents[1] / "nodes" / node / "main.py"
        spec = importlib.util.spec_from_file_location(f"_home_{node}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return tmp_path, fresh


def test_the_file_nodes_reach_your_home_and_leave_hidden_files_out_of_searches(home):
    tmp_path, fresh = home
    node = fresh("Node_120_File")
    files = node.FileService()
    got = asyncio.run(files.read_file(node.ReadRequest(path="~/Desktop/笔记.txt")))
    assert "牛奶" in json.dumps(got, ensure_ascii=False)
    found = asyncio.run(files.search(node.SearchRequest(root_path=".", pattern="*", content_pattern="牛奶")))
    assert [r["name"] for r in found["results"] if r["is_file"]] == ["笔记.txt"]

    other = fresh("Node_06_Filesystem").FilesystemManager()
    assert other.read_file(str(tmp_path / "Desktop" / "笔记.txt")).decode() == "牛奶"
    assert [f.name for f in other.search_files("id_")] == []


def test_an_existing_file_is_kept_unless_told_to_overwrite(home):
    tmp_path, fresh = home
    note = tmp_path / "Desktop" / "笔记.txt"
    node = fresh("Node_120_File")
    files = node.FileService()
    with pytest.raises(Exception):
        asyncio.run(files.write_file(node.WriteRequest(path="Desktop/笔记.txt", content="没了")))
    other = fresh("Node_06_Filesystem").FilesystemManager()
    with pytest.raises(Exception, match="overwrite"):
        other.write_file("Desktop/笔记.txt", b"x")
    assert note.read_text(encoding="utf-8") == "牛奶"
    asyncio.run(files.write_file(node.WriteRequest(path="Desktop/笔记.txt", content="鸡蛋", overwrite=True)))
    assert note.read_text(encoding="utf-8") == "鸡蛋"


@pytest.mark.parametrize(
    "params, asks",
    [
        ({"path": "Desktop/笔记.txt"}, False),
        ({"path": "a/../b.txt"}, False),
        ({"path": "Desktop/a.txt", "content": "../.ssh/x"}, False),
        ({"path": "~/.ssh/id_rsa"}, True),
        ({"path": "C:\\Users\\me\\AppData\\Roaming\\x"}, True),
        ({"source_paths": ["Desktop", ".gnupg"], "output_path": "a.zip"}, True),
        ({"path": "Desktop/a.txt", "content": "x", "overwrite": True}, True),
        ({"path": ".", "include_hidden": True}, True),
    ],
)
def test_private_folders_and_overwriting_wait_for_you(params, asks):
    from core.node_action_risk import grade, needs_human

    for node in ("Node_06_Filesystem", "Node_120_File"):
        assert needs_human(grade(node, "read", params=params).level, "standard") is asks


def test_the_knowledge_base_finds_chinese(monkeypatch, tmp_path):
    main = _load("Node_72_KnowledgeBase")
    kb = main.KnowledgeBaseService.__new__(main.KnowledgeBaseService)
    kb._kb = {}
    monkeypatch.setattr(kb, "_save_to_disk", lambda: None)
    kb.add_entry("厨房", "咖啡豆在左边柜子里", [], "", "")
    kb.add_entry("车库", "雪铲挂在墙上", [], "", "")
    assert [e.title for e, _ in kb.search("咖啡放哪了")] == ["厨房"]
