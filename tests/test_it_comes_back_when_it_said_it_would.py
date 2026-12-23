"""到点提醒、到点做事(core/schedule.py):定得下、存得住、到点真的来、没做成会说。"""

from __future__ import annotations

import asyncio
import importlib
import time
from datetime import datetime, timedelta

import pytest

from core import schedule


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    schedule.reset_schedule()
    yield
    schedule.reset_schedule()


@pytest.fixture
def told(monkeypatch):
    heard = []

    async def _tell(text, **kw):
        heard.append((text, kw))

    monkeypatch.setattr("core.speaking_up.tell_person", _tell)
    return heard


@pytest.fixture
def agent(monkeypatch):
    """到点时智能体收到什么;``agent.answer`` 是它回什么。"""

    class _Agent:
        asked: list = []
        answer: object = {"success": True, "response": "今天没有大新闻"}

        async def handle_request(self, **kw):
            self.asked.append(kw)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    one = _Agent()
    one.asked = []
    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", lambda: one)
    return one


def _tool(action, **args):
    return asyncio.run(schedule.dispatch_schedule_tool(action, args))


def _run_at(ts):
    async def go():
        n = schedule.fire_due(ts)
        await asyncio.gather(*schedule._running)
        return n

    return asyncio.run(go())


# ── 时间 ──


@pytest.mark.parametrize(
    "every, after, expected",
    [
        ("0 8 * * *", "2026-03-05T07:59", "2026-03-05T08:00"),
        ("0 8 * * *", "2026-03-05T08:00", "2026-03-06T08:00"),
        ("30 9 * * 1-5", "2026-03-06T10:00", "2026-03-09T09:30"),  # 周五过了 → 周一
        ("*/20 * * * *", "2026-03-05T07:41", "2026-03-05T08:00"),
        ("0 9 * * 7", "2026-03-05T00:00", "2026-03-08T09:00"),  # 7 也是周日
        ("0 0 29 2 *", "2026-03-05T00:00", "2028-02-29T00:00"),
        ("0 9 1 * 1", "2026-03-03T00:00", "2026-03-09T09:00"),  # 日和星期都写了:对上一个就算
        ("5 4/6 * * *", "2026-03-05T04:06", "2026-03-05T10:05"),
    ],
)
def test_the_next_time_is_what_cron_says(every, after, expected):
    assert schedule.next_time(every, datetime.fromisoformat(after)) == datetime.fromisoformat(expected)


@pytest.mark.parametrize("every", ["0 8 *", "61 8 * * *", "a b c d e", "0 0 31 2 *", "*/0 * * * *", "0 9-8 * * *"])
def test_a_repeat_that_makes_no_sense_is_refused(every):
    out = _tool("set", what="x", every=every)
    assert out["success"] is False and out["error"]


@pytest.mark.parametrize(
    "args, says",
    [
        ({"what": "开会"}, "给一个"),
        ({"what": "开会", "after_minutes": 5, "every": "0 8 * * *"}, "只给一个"),
        ({"what": "开会", "at": "2020-01-01T08:00"}, "已经过了"),
        ({"what": "开会", "at": "明天"}, "本地时间"),
        ({"what": "", "after_minutes": 5}, "what"),
        ({"what": "x", "after_minutes": -1}, "大于 0"),
    ],
)
def test_what_cannot_be_set_says_why(args, says):
    out = _tool("set", **args)
    assert out["success"] is False and says in out["error"]
    assert _tool("list")["result"]["items"] == []


# ── 存得住 ──


def test_it_survives_a_restart_and_can_be_cancelled():
    made = _tool("set", what="关火", after_minutes=20)["result"]
    schedule.reset_schedule()  # 相当于重启
    items = _tool("list")["result"]["items"]
    assert [i["what"] for i in items] == ["关火"]
    assert _tool("cancel", id=made["id"])["result"]["cancelled"] == "关火"
    schedule.reset_schedule()
    assert _tool("list")["result"]["items"] == []
    assert _tool("cancel", id=made["id"])["success"] is False


# ── 到点 ──


def test_a_reminder_needs_no_model_and_happens_once(told, agent):
    _tool("set", what="该关火了", after_minutes=20)
    assert _run_at(time.time() + 60) == 0, "没到点不动"
    assert _run_at(time.time() + 21 * 60) == 1
    assert told[0][0] == "该关火了" and agent.asked == []
    assert _run_at(time.time() + 60 * 60) == 0 and len(told) == 1


def test_a_task_goes_to_the_agent_and_the_answer_comes_back(told, agent):
    _tool("set", what="看看新闻讲给我", kind="do", every="0 8 * * *")
    due = schedule.get_schedule().items()[0]["next_at"]
    _run_at(due + 1)
    assert "看看新闻讲给我" in agent.asked[0]["message"] and agent.asked[0]["source"] == "schedule"
    assert told[0][0] == "今天没有大新闻" and told[0][1]["recorded"] is True, "对话里已经记过,不记两遍"
    again = schedule.get_schedule().items()[0]
    assert again["next_at"] == pytest.approx(due + 86400, abs=3700) and again["last_outcome"] == "做完了"


@pytest.mark.parametrize("answer", [{"success": False, "error": "没有可用的模型"}, RuntimeError("没有可用的模型")])
def test_a_task_that_fails_says_so(told, agent, answer):
    agent.answer = answer
    _tool("set", what="整理周报", kind="do", after_minutes=1)
    _run_at(time.time() + 61)
    assert "整理周报" in told[0][0] and "没有可用的模型" in told[0][0]


def test_what_was_missed_while_it_was_off_comes_once_and_says_so(told):
    schedule.get_schedule().add("喝水", at=datetime.now() - timedelta(hours=3))
    schedule.get_schedule().add("站起来", every="0 * * * *", id="hourly")
    item = schedule.get_schedule()._items["hourly"]
    item["next_at"] = time.time() - 5 * 3600  # 错过了五次
    _run_at(time.time())
    assert sorted(t[0][:2] for t in told) == ["喝水", "站起"] and all("本来是" in t[0] for t in told)
    assert schedule.get_schedule().items()[0]["next_at"] > time.time()


def test_a_long_task_does_not_hold_up_the_next_reminder(told, monkeypatch):
    gate = asyncio.Event()

    class _Slow:
        async def handle_request(self, **_kw):
            await gate.wait()
            return {"success": True, "response": "慢的做完了"}

    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", lambda: _Slow())
    schedule.get_schedule().add("慢", kind="do", at=datetime.now() - timedelta(seconds=1))
    schedule.get_schedule().add("快", at=datetime.now() - timedelta(seconds=1))

    async def go():
        schedule.fire_due()
        await asyncio.sleep(0.05)
        assert [t[0] for t in told] == ["快"]
        gate.set()
        await asyncio.gather(*schedule._running)

    asyncio.run(go())
    assert [t[0] for t in told] == ["快", "慢的做完了"]


def test_what_was_asked_on_a_phone_comes_back_to_that_phone(told, agent, monkeypatch):
    class _FromPhone:
        desktop_originated, origin_device_id = False, "phone-1"

    monkeypatch.setattr("core.liminal_activity.current_runtime_session", lambda: _FromPhone())
    _tool("set", what="查快递", kind="do", after_minutes=1)
    _run_at(time.time() + 61)
    assert agent.asked[0]["device_id"] == "phone-1" and told[0][1]["device_id"] == "phone-1"


# ── 说到人那里 ──


def _speaking(monkeypatch, *, reached, holding=False):
    from core import speaking_up

    spoken, recorded = [], []

    async def _notify(args, **_kw):
        return {"success": reached}

    async def _record(text, **_kw):
        recorded.append(text)

    class _Policy:
        @staticmethod
        def is_holding():
            return holding

    monkeypatch.setattr("core.interaction.agent_message.dispatch_notify_tool", _notify)
    monkeypatch.setattr("core.speech_output.speak_response", lambda text, **_kw: spoken.append(text))
    monkeypatch.setattr("core.voice_dialog_policy.get_dialog_policy", lambda: _Policy)
    monkeypatch.setattr(speaking_up, "put_in_conversation", _record)
    return speaking_up, spoken, recorded


@pytest.mark.parametrize(
    "device, reached, holding, aloud",
    [
        ("", False, False, True),
        ("phone-1", True, False, False),
        ("phone-1", False, False, True),
        ("", False, True, False),
    ],
)
def test_it_is_said_once_where_the_person_is(monkeypatch, device, reached, holding, aloud):
    mod, spoken, recorded = _speaking(monkeypatch, reached=reached, holding=holding)
    asyncio.run(mod.tell_person("到点了", source="schedule", device_id=device))
    assert recorded == ["到点了"], "对话里总有"
    assert bool(spoken) is aloud, "手机送到了就不在电脑上念;没送到要念;说了先别说话就不念"


# ── 计时器、日历走同一处 ──


def test_a_timer_really_rings(told):
    node = importlib.import_module("nodes.Node_23_Time.main").time_manager
    node.create_timer("泡面", 180)
    assert 170 < node.get_timer("泡面")["remaining"] <= 180
    _run_at(time.time() + 181)
    assert "泡面" in told[0][0] and node.get_timer("泡面") is None


def test_a_calendar_event_reminds_ahead_and_follows_changes(told, tmp_path, monkeypatch):
    main = importlib.import_module("nodes.Node_123_Calendar.main")
    monkeypatch.setattr(main, "CALENDAR_FILE", str(tmp_path / "c.json"))
    calendar = main.CalendarManager()
    start = datetime.now().replace(microsecond=0) + timedelta(hours=2)
    event = calendar.create_event(title="评审", start_time=start, end_time=start + timedelta(hours=1))
    item = schedule.get_schedule().items()[0]
    assert item["next_at"] == (start - timedelta(minutes=15)).timestamp() and "评审" in item["what"]
    calendar.update_event(event.id, start_time=start + timedelta(days=1), recurrence="weekly")
    (item,) = schedule.get_schedule().items()
    assert datetime.fromtimestamp(item["next_at"]).isoweekday() == (start + timedelta(days=1)).isoweekday()
    calendar.delete_event(event.id)
    assert schedule.get_schedule().items() == []


# ── 接上了 ──


def test_the_model_has_it_and_the_system_keeps_looking():
    from core.agent.toolbox import Toolbox
    from core.openclawd import get_openclawd
    from core.periodic_maintenance import PeriodicMaintenance, register_core_sweeps

    shown = {t["function"]["name"] for t in Toolbox(schedule.SCHEDULE_TOOLS).tools}
    assert shown == {"schedule__set", "schedule__list", "schedule__cancel"}, "一直在手里,不用先搜"
    out = asyncio.run(get_openclawd()._dispatch_tool_call("schedule__set", {"what": "喝水", "after_minutes": 1}))
    assert out["success"] is True, out
    maintenance = PeriodicMaintenance()
    register_core_sweeps(maintenance)
    assert maintenance._sweeps["schedule.fire_due"].every_s <= 10
