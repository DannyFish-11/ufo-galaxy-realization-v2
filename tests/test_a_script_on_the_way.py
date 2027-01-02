"""操作电脑的途中跑一段脚本:新建、改名直接做;收不回来的在真要动手那一刻停住问人。

脚本都是真跑的(真的起一个进程、真的碰文件),只有「问人」是假的。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shutil
import time
import types
import uuid
from pathlib import Path

import pytest

from core import approval_gate, desktop_run
from core.change_of_mind import Course, Ear, on_course
from core.computer_use_planner import StepRecord, _planner_system, _so_far, way_of
from core.desktop_run import ScriptRun, run_as_step


@pytest.fixture()
def place():
    """不在临时目录里:Windows 的临时目录在 AppData 底下,那是要问的地方。"""
    folder = Path.home() / f"galaxy-test-{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """问了什么;默认都不点头。"""

    class Asked(list):
        nod = False

        async def request(self, *, key, target="", what="", risk="high", **_):
            self.append(what)
            return approval_gate.ApprovalOutcome(self.nod, "" if self.nod else "你在面板上拒绝了", "desktop")

    asked = Asked()
    monkeypatch.setattr(approval_gate, "request_approval", asked.request)
    return asked


def run(script: str, place: Path, **kw) -> ScriptRun:
    one = ScriptRun(f"import os\nos.chdir({str(place)!r})\n{script}", **kw)
    asyncio.run(one.go())
    print(one.ok, one.error, one.result())
    return one


def test_renaming_a_whole_folder_just_happens(place, asked):
    for n in range(7):
        (place / f"IMG_{n}.txt").write_text(str(n))
    one = run(
        "from pathlib import Path\n"
        "for p in sorted(Path('.').glob('IMG_*')):\n    p.rename(p.name.replace('IMG_', '假期'))\n"
        "print('改好了', len(list(Path('.').iterdir())))",
        place,
    )
    assert one.ok and asked == [] and one.printed == "改好了 7"
    assert (place / "假期3.txt").read_text() == "3" and not list(place.glob("IMG_*"))
    assert len(one.did) == 1 and one.did[0].startswith("改名或搬走 7 个:IMG_0.txt → ") and one.did[0].endswith("等")


def test_what_it_did_is_what_is_there_now(place, asked):
    """两个文件换名字要绕一个临时名:只说从哪到哪;没改成的不算。"""
    (place / "甲.txt").write_text("1")
    (place / "乙.txt").write_text("2")
    one = run(
        "os.rename('甲.txt', '临时')\nos.rename('乙.txt', '甲.txt')\nos.rename('临时', '乙.txt')\n"
        "os.rename('没有这个', '也没有')",
        place,
    )
    assert not one.ok and asked == [] and (place / "乙.txt").read_text() == "1"
    assert len(one.did) == 1 and one.did[0].startswith("改名或搬走 2 个:") and "临时" not in one.did[0], one.did


def test_making_a_spreadsheet_and_reading_it_back_just_happens(place, asked):
    pytest.importorskip("openpyxl")
    one = run(
        "import openpyxl, shutil\nw = openpyxl.Workbook()\nw.active.append(['甲', 12.5])\nw.save('价格.xlsx')\n"
        "print(openpyxl.load_workbook('价格.xlsx').active['B1'].value)\n"
        "shutil.copy2('价格.xlsx', '备份.xlsx')\nos.remove('备份.xlsx')",  # 自己建的自己删,不用问
        place,
    )
    assert one.ok and asked == [] and one.printed == "12.5"
    assert [p.name for p in place.iterdir()] == ["价格.xlsx"]


@pytest.mark.parametrize(
    "does, says",
    [
        ("os.remove('a.txt')", "删除"),
        ("from pathlib import Path; Path('a.txt').unlink()", "删除"),
        ("import shutil; shutil.rmtree('.')", "删掉整个文件夹"),
        ("open('a.txt', 'w').write('没了')", "改掉"),
        ("open('a.txt', 'a').write('多了')", "改掉"),
        ("os.replace('b.txt', 'a.txt')", "改掉"),
        ("import shutil; shutil.copy('b.txt', 'a.txt')", "改掉"),
        ("import shutil; shutil.copy2('b.txt', 'a.txt')", "改掉"),
        ("import sys; sys.audit('以后才有的事', 'a.txt')", "认不出来的事"),
        ("os.truncate('a.txt', 0)", "改掉"),
        ("import subprocess; subprocess.run('echo hi > a.txt', shell=True)", "起别的程序:"),
        ("os.system('echo hi > a.txt')", "起别的程序:echo hi"),
        ("import urllib.request; urllib.request.urlopen('http://example.invalid/')", "连到 example.invalid"),
        ("import socket; socket.create_connection(('127.0.0.1', 9))", "连到 127.0.0.1"),
        ("from pathlib import Path; (Path.home() / '.galaxy-test-rc').write_text('x')", "往「"),
        ("open(os.path.join(" + repr(os.getcwd()) + ", 'README.md')).read()", "看「"),
    ],
)
def test_what_cannot_be_taken_back_is_asked_first(place, asked, does, says):
    (place / "a.txt").write_text("甲")
    (place / "b.txt").write_text("乙")
    one = run(does, place, why="整理一下")
    assert len(asked) == 1 and says in asked[0] and "整理一下" in asked[0], asked
    assert (place / "a.txt").read_text() == "甲" and (place / "b.txt").read_text() == "乙"
    assert not (Path.home() / ".galaxy-test-rc").exists()
    assert one.did == [] and "他没点头,没有做" in one.result()


def test_one_nod_covers_that_folder_and_nothing_else(place, asked):
    asked.nod = True
    for folder in ("旧", "新"):
        (place / folder).mkdir()
        for n in range(3):
            (place / folder / f"{n}.tmp").write_text("x")
    one = run("import glob\nfor p in sorted(glob.glob('*/*.tmp')):\n    os.remove(p)", place)
    assert one.ok and len(asked) == 2 and not list(place.glob("*/*.tmp"))
    assert one.did[0].startswith("删了 6 个")


def test_a_script_that_swallows_the_refusal_is_not_asked_again_and_still_told_on(place, asked):
    (place / "a.txt").write_text("甲")
    one = run("for _ in range(3):\n    try:\n        os.remove('a.txt')\n    except OSError:\n        pass", place)
    assert one.ok and len(asked) == 1 and (place / "a.txt").exists()
    assert "他没点头,没有做" in one.result()


def test_a_program_he_nodded_for_is_asked_about_once(place, asked):
    asked.nod = True
    one = run(
        "import subprocess\nprint(subprocess.run('echo hi', shell=True, capture_output=True).stdout.split()[0])", place
    )
    assert one.ok and len(asked) == 1 and "hi" in one.printed


def test_the_careful_setting_asks_before_making_anything(place, asked, monkeypatch):
    monkeypatch.setenv("GALAXY_AUTONOMY", "safe")
    one = run("open('新的.txt', 'w').write('x')", place)
    assert not one.ok and len(asked) == 1 and "新建" in asked[0] and list(place.iterdir()) == []


def test_it_has_no_keys_and_says_what_went_wrong(place, monkeypatch):
    monkeypatch.setenv("SOMEONE_API_KEY", "sk-secret")
    one = run("print(os.environ.get('SOMEONE_API_KEY'))\nopen('没有这个.txt')", place)
    assert not one.ok and one.printed.startswith("None") and "没有这个.txt" in one.error
    assert "<脚本>" in one.printed and "desktop_run_guard" not in one.printed


def test_a_silent_one_is_stopped_but_waiting_for_him_does_not_count(place, asked, monkeypatch):
    monkeypatch.setattr(desktop_run, "_QUIET_S", 1.0)
    began = time.monotonic()
    one = run("import time\ntime.sleep(60)", place)
    assert not one.ok and "没有一点动静" in one.error and time.monotonic() - began < 15

    async def slow(**_):
        await asyncio.sleep(2)
        return approval_gate.ApprovalOutcome(True, "", "desktop")

    monkeypatch.setattr(approval_gate, "request_approval", slow)
    (place / "a.txt").write_text("甲")
    assert run("os.remove('a.txt')", place).ok


def test_he_changes_his_mind_and_it_stops_with_what_it_started(place):
    async def go():
        course, rec = Course(), StepRecord(1, "run", {"script": ""}, "慢慢建")
        rec.params["script"] = (
            f"import os, time\nos.chdir({str(place)!r})\n"
            "for n in range(1000):\n    open(f'{n}.txt', 'w').close()\n    time.sleep(.1)"
        )
        with on_course(course):
            ear = Ear()
            doing = asyncio.ensure_future(run_as_step(rec, ear))
            while len(list(place.iterdir())) < 2:
                await asyncio.sleep(0.05)
            course.say("算了")
            await doing
        now = len(list(place.iterdir()))
        await asyncio.sleep(0.5)
        assert len(list(place.iterdir())) == now
        return rec

    rec = asyncio.run(go())
    assert not rec.success and "改口" in rec.error and rec.did[0].startswith("新建")


# ── 接在操作电脑的循环里 ─────────────────────────────────────────────────────


def _screen() -> str:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (320, 200), "white").save(out, "JPEG")
    return base64.b64encode(out.getvalue()).decode()


class Model:
    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    async def chat(self, *, messages, **_):
        self.asked.append(messages)
        reply = self.replies[min(len(self.asked), len(self.replies)) - 1]
        return types.SimpleNamespace(content=json.dumps(reply, ensure_ascii=False))


def _loop(model):
    from core.computer_use_loop import ComputerUseLoop

    async def look():
        return _screen()

    return ComputerUseLoop(perceive_fn=look, router=model)


def test_what_it_printed_and_changed_goes_back_to_the_model(place, monkeypatch):
    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")
    script = f"open({str(place / '名单.txt')!r}, 'w').write('张三')\nprint('写了一个')"
    model = Model(
        [{"action": "run", "script": script, "reason": "写名单"}, {"action": "run", "script": "print(2)"}],
        [{"action": "done", "result": "写好了"}],
    )
    result = asyncio.run(_loop(model).run("把名单写下来"))
    assert result["stop_reason"] == "done" and (place / "名单.txt").read_text() == "张三"
    assert [s["action"] for s in result["steps"]] == ["run", "done"], "它后面那一下得看过打印的再说"
    said = model.asked[1][-1]["content"][0]["text"]
    assert "打印的:\n写了一个" in said and "新建 1 个" in said
    assert result["did"] == [f"新建 1 个:{place / '名单.txt'}"] and result["way"] == ""


def test_what_he_said_no_to_is_on_the_record_too(place, monkeypatch):
    """删除没批、屏幕上又看不出来:不写进记录,核对的人会以为都做完了。"""
    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")
    (place / "a.txt").write_text("甲")
    script = f"import os\nos.remove({str(place / 'a.txt')!r})"
    model = Model([{"action": "run", "script": script}], [{"action": "done"}])
    result = asyncio.run(_loop(model).run("删掉旧的"))
    assert (place / "a.txt").exists() and "没有做:删除" in result["did"][0]


def test_looking_things_up_with_scripts_counts_as_getting_somewhere(monkeypatch):
    """画面一直不变,但每次都打印出新东西:不算原地踏步;一直打印一样的才算。"""
    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")
    looks = [[{"action": "run", "script": f"print({n})"}] for n in range(9)]
    assert asyncio.run(_loop(Model(*looks, [{"action": "done"}])).run("查一查"))["stop_reason"] == "done"
    same = Model([{"action": "run", "script": "print(1)"}])
    assert asyncio.run(_loop(same).run("查一查"))["stop_reason"] in ("stuck", "loop_detected")


def test_only_this_computer_is_offered_it():
    from core.desktop_automation import DESKTOP_NODE

    assert '"script"' in _planner_system(DESKTOP_NODE) and '"script"' not in _planner_system("Node_33_ADB")


def test_the_way_says_why_not_what_was_in_the_script():
    steps = [
        StepRecord(1, "open", {"target": "D:/账"}, success=True),
        StepRecord(2, "run", {"script": "密码='abc'"}, "把各月合成一张", success=True),
    ]
    assert way_of(steps) == "打开「D:/账」 → 用脚本把各月合成一张"
    assert "打印的" in _so_far([StepRecord(1, "run", {}, got="打印的:\n3")])


def test_the_checker_is_given_what_was_recorded_and_a_redo_knows_it(monkeypatch):
    from core import computer_use_verdict as v

    seen = []

    async def ask(task, screen):
        seen.append(task)
        return {"done": False, "reason": "还差两个"}

    async def look():
        return "x"

    message = {}
    from core import truth_chain_recovery as t

    fake = types.SimpleNamespace(
        isolate=lambda *a: message.update(a[3]), schedule_rerun=lambda *a: message.update(a[3]), reset=lambda: None
    )
    monkeypatch.setattr(t, "get_truth_chain_recovery", lambda: fake)
    did = ["改名或搬走 3 个:1.txt → D:/一.txt"]
    result = {"stop_reason": "done", "task": "把文件都改名", "did": did, "steps": []}
    out = asyncio.run(v.settle("把文件都改名", result, perceive=look, ask=ask))
    assert "改名或搬走 3 个" in seen[0] and "不是它自己说的" in seen[0]
    assert out["did"] == did and did[0] in v._continue_instruction(message["instruction"], "差", message["notes"])


@pytest.fixture()
def panel(monkeypatch):
    """面板开着,真的登记、真的等;点头由这里点。"""
    from core.control_plane._globals import get_approval_registry

    monkeypatch.undo()  # 换回真的「问人」
    monkeypatch.delenv("GALAXY_SHELL_UNATTENDED", raising=False)
    monkeypatch.setattr(approval_gate, "desktop_reachable", lambda: True)
    asked = []

    async def nodding(doing):
        doing = asyncio.ensure_future(doing)
        for _ in range(400):
            for request in get_approval_registry().list_pending():
                asked.append(request.action)
                get_approval_registry().ack(request.request_id, request.ack_token)
            if doing.done():
                break
            await asyncio.sleep(0.02)
        return await asyncio.wait_for(doing, 5)

    return types.SimpleNamespace(nodding=nodding, asked=asked)


def test_the_command_node_takes_the_nod_he_already_gave(panel):
    """面板上点了头,命令节点不再另问手机:以前没有手机在线就当没点头,批了也不跑。"""
    from core.node_tools import dispatch_nodes_tool

    params = {"script": "print(6*7)", "interpreter": "python"}
    call = {"node": "122", "action": "execute_script", "params": params, "reason": "算个数"}
    out = asyncio.run(panel.nodding(dispatch_nodes_tool("invoke", call)))
    assert out["success"] and out["result"]["stdout"].strip() == "42", out
    assert len(panel.asked) == 1 and "算个数" in panel.asked[0]


def test_a_node_asking_from_its_own_thread_hears_the_answer(panel):
    """节点在工作线程自己的循环里问人,面板在主循环上答:以前叫不醒它,批了也干等到超时。"""
    from core.approval_gate import request_approval

    def in_a_thread():
        return asyncio.run(request_approval(key="node:122:run", target="x", what="执行脚本", timeout_s=6))

    began = time.monotonic()
    assert asyncio.run(panel.nodding(asyncio.to_thread(in_a_thread))).approved
    assert time.monotonic() - began < 4


def test_a_nod_for_one_script_is_not_a_nod_for_the_next():
    from core.approval_gate import approval_target

    one, other = ({"params": {"script": "print(1)" + "#" * 300 + tail}} for tail in "ab")
    assert approval_target(one) != approval_target(other)
    assert approval_target({"device_id": "d1", "command": "git status"}) == "d1 git status"
