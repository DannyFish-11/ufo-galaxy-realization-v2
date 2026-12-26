"""``practice__self``(core/self_practice.py):你说了才跑,练完请你批准,不点就不生效。

元层的命令行换成一个替身脚本(真的那一个会改仓库里的提示词),别的都是真的:真的子进程、真的批准入口、真的停进程。
真的命令行打印的形状由最后一条测试钉住。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from core import self_practice
from core.approval_gate import ApprovalOutcome
from core.liminal_activity import bind_runtime_session, unbind_runtime_session

RULE = "没做成就如实说缺哪一样。"
WAITING = {"patch": "patch:1", "value": RULE, "why": "修好 2 道错题", "author": "gepa"}

STAND_IN = r"""
import json, os, pathlib, sys, tempfile, time
here = pathlib.Path(__file__).parent
state = json.loads((here / "state.json").read_text(encoding="utf-8"))
def save():
    new = here / f"state.{os.getpid()}"
    new.write_text(json.dumps(state), encoding="utf-8"); os.replace(new, here / "state.json")
with open(here / "asked", "a") as fh: fh.write(json.dumps(sys.argv[1:]) + "\n")
do = sys.argv[1]
if do == "status":
    print(json.dumps({"mode": "shadow", "waiting_for_owner": state["waiting"], "in_effect": state["live"]}, indent=2))
elif do == "run":
    pathlib.Path(tempfile.mkdtemp(prefix="galaxy-meta-sandbox-"), "tree").mkdir()
    (here / "tmp").write_text(tempfile.gettempdir())
    time.sleep(state["takes"])
    state["waiting"] = state["finds"]; save()
    for doc in state["prints"]: print(json.dumps(doc, ensure_ascii=False, indent=2))
    print("最后一行才是原因", file=sys.stderr); sys.exit(state["code"])
elif do == "approve":
    state["live"], state["waiting"] = state["waiting"], []; save(); print("已生效")
elif do == "revert":
    state["live"] = []; save(); print("已回退")
"""


def _ran(outcome="shadow", patch="patch:1", reason="裁决为 trusted"):
    return [
        {"draft": {"proposal": "lesson:1", "why": "修好 2 道错题"}},
        {"status": "ok", "reason": "", "outcomes": [{"patch_id": patch, "outcome": outcome, "reason": reason}]},
    ]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "meta_rsi.py").write_text(STAND_IN, encoding="utf-8")

    class _Cli:
        def set(self, **changes):
            path = scripts / "state.json"
            now = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            path.write_text(json.dumps({**now, **changes}), encoding="utf-8")

        def __getattr__(self, name):
            return json.loads((scripts / "state.json").read_text(encoding="utf-8"))[name]

        @property
        def asked(self):
            path = scripts / "asked"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def tmp(self):
            return (scripts / "tmp").read_text() if (scripts / "tmp").exists() else ""

    one = _Cli()
    one.set(waiting=[], live=[], takes=0, finds=[WAITING], prints=_ran(), code=0)
    monkeypatch.setattr(self_practice, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(self_practice, "_round", None)
    monkeypatch.setenv("GALAXY_META_RSI", "shadow")
    return one


@pytest.fixture
def owner(monkeypatch):
    """听到的话,和批准卡上的字;``approves`` 是点不点。"""
    one = SimpleNamespace(heard=[], cards=[], approves=True)

    async def tell(text, **kw):
        one.heard.append((text, kw))

    async def ask(**kw):
        one.cards.append(kw)
        return ApprovalOutcome(one.approves, "你在面板上批准了" if one.approves else "在面板上等了 1800 秒，没有人批")

    monkeypatch.setattr("core.speaking_up.tell_person", tell)
    monkeypatch.setattr(self_practice, "request_approval", ask)
    return one


def _say(*actions, source="chat", device=""):
    """在一次请求里依次用这个工具,等后台那几件做完。"""

    async def go():
        session = SimpleNamespace(source=source, desktop_originated=not device, origin_device_id=device)
        token = bind_runtime_session(session)
        try:
            out = []
            for action in actions:
                out.append(await self_practice.dispatch_practice_tool("self", {"action": action}))
        finally:
            unbind_runtime_session(token)
        while self_practice._tasks:
            await asyncio.gather(*self_practice._tasks)
        return out

    return asyncio.run(go())


def test_you_say_it_practises_then_asks_and_only_then_it_takes_effect(cli, owner):
    cli.set(takes=0.5)
    began = time.monotonic()
    [said] = _say("start")
    assert said["success"] and "批准之前什么都不变" in said["result"]
    assert time.monotonic() - began >= 0.5
    assert RULE in owner.heard[0][0] and "你批准才生效" in owner.heard[0][0], "先把整条规矩说清楚"
    [card] = owner.cards
    assert card["target"] == "patch:1" and RULE in card["what"]
    assert ["approve", "patch:1", "--yes"] in cli.asked and cli.live == [WAITING]
    assert "生效了" in owner.heard[-1][0]
    assert ["run", "--operator", "harness_rsi"] in cli.asked
    assert not os.path.exists(cli.tmp()), "这一轮的临时文件都清掉了"


def test_starting_does_not_keep_the_conversation_waiting(cli, owner):
    cli.set(takes=30)

    async def go():
        token = bind_runtime_session(SimpleNamespace(source="chat", desktop_originated=True, origin_device_id=""))
        try:
            use = self_practice.dispatch_practice_tool
            began = time.monotonic()
            assert (await use("self", {"action": "start"}))["success"]
            assert time.monotonic() - began < 5
            assert "已经在练了" in (await use("self", {"action": "start"}))["error"]
            assert "练了 0 分钟" in (await use("self", {"action": "status"}))["result"]["practising"]
            while not cli.tmp():
                await asyncio.sleep(0.05)
            pid = self_practice._round.proc.pid
            assert (await use("self", {"action": "stop"}))["success"]
            while self_practice._tasks:
                await asyncio.gather(*self_practice._tasks)
            return pid
        finally:
            unbind_runtime_session(token)

    pid = asyncio.run(go())
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert not os.path.exists(cli.tmp()), "停掉也不留下隔离副本"
    assert self_practice._round is None and owner.heard == [] and owner.cards == []


def test_no_tap_means_no_effect_and_you_can_ask_for_it_again(cli, owner):
    owner.approves = False
    _say("start")
    assert not any(a[0] == "approve" for a in cli.asked)
    assert "没有生效" in owner.heard[-1][0] and "没有人批" in owner.heard[-1][0]
    assert cli.waiting == [WAITING]

    owner.approves = True
    [said] = _say("ask")
    assert said["success"] and len(owner.cards) == 2 and cli.live == [WAITING]
    assert _say("ask")[0]["error"] == "没有等批准的。"


@pytest.mark.parametrize("source", ["schedule", "carry_on", "ambient", "outside_agent", "someone_new", ""])
@pytest.mark.parametrize("action", ["start", "ask", "undo", "stop"])
def test_nobody_but_you_can_set_it_off(cli, owner, source, action):
    [said] = _say(action, source=source)
    assert not said["success"] and "用户当面说了才做" in said["error"]
    assert cli.asked == [] and owner.cards == []


def test_a_called_in_teammate_cannot_either(cli, owner):
    from core import team_tool

    token = team_tool._in_a_team.set(True)
    try:
        assert not _say("start")[0]["success"]
    finally:
        team_tool._in_a_team.reset(token)
    assert cli.asked == []


def test_the_master_switch_is_yours(cli, owner, monkeypatch):
    monkeypatch.setenv("GALAXY_META_RSI", "off")
    [said] = _say("start")
    assert not said["success"] and "面板" in said["error"] and cli.asked == []


def test_there_is_no_way_to_approve_itself():
    [tool] = self_practice.PRACTICE_TOOLS
    actions = tool["function"]["parameters"]["properties"]["action"]["enum"]
    assert sorted(actions) == ["ask", "start", "status", "stop", "undo"]
    assert not asyncio.run(self_practice.dispatch_practice_tool("self", {"action": "approve"}))["success"]


@pytest.mark.parametrize(
    "state, heard",
    [
        ({"prints": [{"draft": {"proposal": "", "why": "12 道题全对"}}, {"outcomes": []}]}, "12 道题全对"),
        ({"finds": [], "prints": _ran("rolled_back", reason="新版不比旧版好")}, "没有采用:新版不比旧版好"),
        ({"finds": [], "prints": [], "code": 1}, "没练成:最后一行才是原因"),
    ],
    ids=["nothing-to-learn", "did-not-pass", "crashed"],
)
def test_every_other_ending_is_told_plainly(cli, owner, state, heard):
    cli.set(**{"finds": [], **state})
    _say("start")
    [(text, _)] = owner.heard
    assert heard in text and owner.cards == []


def test_asked_from_the_watch_it_answers_on_the_watch(cli, owner):
    _say("start", source="device_voice", device="watch-1")
    assert {kw["device_id"] for _, kw in owner.heard} == {"watch-1"}


def test_undo_takes_back_only_what_the_machine_wrote(cli, owner):
    mine = {**WAITING, "patch": "patch:mine", "author": "owner"}
    cli.set(live=[mine])
    assert not _say("undo")[0]["success"]
    cli.set(live=[WAITING, mine])
    assert _say("undo")[0]["result"] == {"withdrawn": RULE}
    assert ["revert", "patch:1", "--yes"] in cli.asked


def test_the_agent_has_it_and_the_backend_does_not_load_the_loop():
    import subprocess

    from core.context_trim import _CORE_TOOL_MARKERS
    from core.tool_permissions import ToolPermissionChecker

    assert self_practice.TOOL in _CORE_TOOL_MARKERS
    assert not ToolPermissionChecker().check(self_practice.TOOL).requires_confirmation
    code = (
        "import sys, core.openclawd as o\n"
        "names = [t['function']['name'] for t in o.PRACTICE_TOOLS]\n"
        "assert names == ['practice__self'] and not [m for m in sys.modules if m.startswith('core.meta')]"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=os.path.dirname(os.path.dirname(__file__)))


def test_the_real_command_line_says_what_the_tool_reads(tmp_path, capsys):
    from core.meta.artifacts import create_artifact
    from core.meta.operators.harness_rsi import proposal_payload
    from core.meta.store import ArtifactStore
    from scripts.meta_rsi import main

    store = ArtifactStore(tmp_path)
    lesson = {**proposal_payload("instructions", ["learned"], RULE, "因为"), "author": "gepa"}
    lesson_id = store.put(create_artifact("lesson", lesson, operator="harness_rsi"))
    patch = {
        "scope": "harness",
        "target": "x",
        "rationale": "因为",
        "author": "gepa",
        "changes": [{"path": "config/genomes/nowhere.json", "after": "{}"}],
        "rollback": {"files": {"config/genomes/nowhere.json": None}},
    }
    patch_id = store.put(create_artifact("patch", patch, operator="harness_rsi", parents=(lesson_id,)))
    described = {"patch": patch_id, "value": RULE, "why": "因为", "author": "gepa"}

    def status():
        assert main(["--store", str(tmp_path), "status"]) == 0
        [now] = self_practice._documents(capsys.readouterr().out)
        return now["waiting_for_owner"], now["in_effect"]

    assert status() == ([], [])
    store.put(
        create_artifact("verdict", {"level": "trusted"}, operator="authority", parents=(patch_id,), evidence=("ran",))
    )
    assert status() == ([described], [])
    store.record_commit("harness", patch_id, "verdict:1", "now")
    assert status() == ([], [described])
    store.record_commit("harness", patch_id, f"revert:{patch_id}", "now")
    assert status() == ([], [])
