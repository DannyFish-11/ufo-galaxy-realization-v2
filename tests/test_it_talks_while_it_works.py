"""一边做事一边说话,做不完自己接着做:真的走 handle_request 和调工具那条路,只有大脑是假的。"""

import asyncio
import json
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import carry_on, change_of_mind, desktop_presence_runtime, side_talk, speaking_up
from core.desktop_presence_runtime import DesktopPresenceRuntime


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(side_talk, "OUTAGE_WAITS_S", (0.0, 0.0))
    carry_on.reset_unfinished()
    yield tmp_path / "unfinished.json"
    carry_on.reset_unfinished()


@pytest.fixture
def told(monkeypatch):
    out = []

    async def tell(text, **kw):
        out.append(text)

    monkeypatch.setattr(speaking_up, "tell_person", tell)
    return out


@pytest.fixture
def judged(monkeypatch):
    """旁听的那个小模型:认几个词;问过几次记下来。"""
    from core import voice_call_agent

    asked = []

    async def judge(text, context, running):
        asked.append((text, running))
        return {"换": "change", "别": "stop", "办": "do"}.get(text[0], "")

    monkeypatch.setattr(voice_call_agent, "_judge", judge)
    return asked


class Hands:
    @carry_on.keeps_steps
    async def use(self, tool_name, arguments):
        await asyncio.sleep(0)
        return {"success": tool_name != "fails", "result": arguments}


@pytest.fixture
def runtime(monkeypatch):
    """真门口 + 真车道;``runtime.brain(message, notes)`` 是假大脑。"""
    rt = DesktopPresenceRuntime()
    rt.turns = []

    async def dispatch(**kw):
        notes = "\n".join(side_talk.notes_now())
        rt.turns.append((kw["message"], notes))
        return await rt.brain(kw["message"], notes)

    monkeypatch.setattr(rt, "_dispatch", dispatch)
    monkeypatch.setattr(desktop_presence_runtime, "get_desktop_presence_runtime", lambda: rt)
    return rt


def ask(rt, text, source="chat", session_id="s-side"):
    return asyncio.create_task(rt.handle_request(message=text, source=source, session_id=session_id))


async def settle(n=40):
    for _ in range(n):
        await asyncio.sleep(0.005)


def long_job(rt, answers=None):
    """「大活」一直做到 ``rt.finish``;别的话当场答。"""
    rt.finish = asyncio.Event()

    async def brain(message, notes):
        if message != "大活":
            return {"success": True, "response": f"答:{message}"}
        await Hands().use("look", {"at": 1})
        await rt.finish.wait()
        return {"success": True, "response": "大活做完了"}

    rt.brain = brain


async def test_a_word_is_answered_while_the_job_goes_on(runtime, judged):
    long_job(runtime)
    job = ask(runtime, "大活")
    await settle()
    out = await asyncio.wait_for(ask(runtime, "今天天气不错"), 3)
    assert out["response"] == "答:今天天气不错" and not job.done()
    assert "大活" in runtime.turns[-1][1] and "look" in runtime.turns[-1][1], "它知道后台在做什么、做到哪"
    runtime.finish.set()
    assert (await job)["response"] == "大活做完了"


async def test_two_words_in_a_row_keep_their_order_and_cost_no_extra_question(runtime, judged):
    gate, order = asyncio.Event(), []

    async def brain(message, notes):
        if message == "一":
            await gate.wait()
        order.append(message)
        return {"success": True, "response": message}

    runtime.brain = brain
    first, second = ask(runtime, "一"), ask(runtime, "二")
    await settle()
    assert order == []
    gate.set()
    await asyncio.gather(first, second)
    assert order == ["一", "二"] and judged == []


async def test_saying_stop_stops_it_without_asking_a_model(runtime, judged):
    long_job(runtime)
    job = ask(runtime, "大活")
    await settle()
    await asyncio.wait_for(ask(runtime, "停下。"), 3)
    assert (await job)["stopped"] and judged == []
    assert "已经替他停下了" in runtime.turns[-1][1]
    assert "别重复去做" not in runtime.turns[-1][1]


async def test_a_change_of_mind_reaches_the_running_job(runtime, judged):
    heard = []

    async def brain(message, notes):
        if message != "大活":
            return {"success": True, "response": "好"}
        await Hands().use("look", {"at": 1})
        while not change_of_mind.changed():
            await asyncio.sleep(0.01)
        change_of_mind.take_in(heard)
        return {"success": True, "response": "改好了"}

    runtime.brain = brain
    job = ask(runtime, "大活")
    await settle()
    await ask(runtime, "换成红的")
    assert (await asyncio.wait_for(job, 3))["response"] == "改好了" and "换成红的" in heard[0]["content"]
    assert "已经转过去了" in runtime.turns[-1][1]


async def test_a_job_too_busy_to_hear_is_done_over(runtime, judged, told, monkeypatch):
    monkeypatch.setattr(side_talk, "HEAR_WITHIN_S", 0.05)
    long_job(runtime)
    job = ask(runtime, "大活")
    await settle()
    old = runtime.brain

    async def brain(message, notes):
        if "换成红的" in notes and message == "大活":
            return {"success": True, "response": "红的做好了"}
        return await old(message, notes)

    runtime.brain = brain
    await ask(runtime, "换成红的")
    assert (await asyncio.wait_for(job, 3))["stopped"]
    await settle()
    assert len(told) == 1 and told[0].startswith("红的做好了")


def stretches(rt, total, each, ends="步数用完"):
    """要做 ``total`` 步、一趟只够 ``each`` 步的事。"""
    rt.done = []

    async def brain(message, notes):
        for _ in range(each):
            if len(rt.done) == total:
                return {"success": True, "response": "全做完了"}
            await Hands().use("step", {"n": len(rt.done)})
            rt.done.append(len(rt.done))
        side_talk.not_finished(ends)
        return {"success": True, "response": "还差一些"}

    rt.brain = brain


async def test_what_does_not_fit_in_one_go_goes_on_by_itself(runtime, told, fresh):
    stretches(runtime, total=7, each=3)
    out = await ask(runtime, "七步的事")
    assert "我接着在后台做" in out["response"], "手表、手机上问的等不了那么久:先说给他"
    await settle()
    assert runtime.done == list(range(7)) and told == ["全做完了"]
    assert [m for m, _ in runtime.turns] == ["七步的事"] * 3
    assert "上一趟停下时你自己交代的:还差一些" in runtime.turns[1][1] and '"n": 5' in runtime.turns[2][1]
    carry_on.get_unfinished().saved()
    assert json.loads(fresh.read_text(encoding="utf-8"))["items"] == []


async def test_a_step_repeated_over_and_over_is_stuck_not_progress(runtime, told):
    async def brain(message, notes):
        await Hands().use("step", {"n": 1})
        side_talk.not_finished("步数用完")
        return {"success": True, "response": "还没好"}

    runtime.brain = brain
    await ask(runtime, "转圈的事")
    await settle()
    assert len(runtime.turns) == 2 and "卡住" in told[0]


async def test_stop_also_stops_the_later_stretches(runtime, told, judged):
    stretches(runtime, total=10**6, each=3)
    monkey = runtime.brain

    async def slow(message, notes):
        if message != "没完的事":
            return {"success": True, "response": "停了"}
        await asyncio.sleep(0.02)
        return await monkey(message, notes)

    runtime.brain = slow
    await ask(runtime, "没完的事")
    await settle(20)
    await ask(runtime, "停下")
    n = len(runtime.done)
    await settle(30)
    assert len(runtime.done) == n and told == []


@pytest.mark.parametrize("down,answer", [(2, "全做完了"), (9, "模型一直连不上")])
async def test_a_job_waits_out_a_model_that_went_away(runtime, told, down, answer):
    left = [down]
    stretches(runtime, total=4, each=9)
    works = runtime.brain

    async def brain(message, notes):
        if len(runtime.done) == 2 and left[0]:
            left[0] -= 1
            side_talk.not_finished(side_talk.MODEL_GONE)
            return {"success": True, "response": "模型不可用"}
        if len(runtime.done) < 2:
            for n in range(2):
                await Hands().use("step", {"n": n})
                runtime.done.append(n)
            return await brain(message, notes)
        return await works(message, notes)

    runtime.brain = brain
    await ask(runtime, "四步的事")
    await settle()
    assert answer in told[0]


@pytest.fixture
def cloud(monkeypatch):
    """配了云端;``cloud.up`` 说它此刻通不通。断着的时候谁问都是「模型连不上」。"""
    from core import multi_llm_router

    there = types.SimpleNamespace(up=False)
    deepseek = types.SimpleNamespace(source_type="api", spare=False)
    router = types.SimpleNamespace(providers={"deepseek": deepseek})
    monkeypatch.setattr(multi_llm_router, "get_llm_router", lambda: router)
    monkeypatch.setattr(side_talk, "OUTAGE_WAITS_S", (30.0,))

    async def brain(message, notes):
        if not there.up:
            side_talk.not_finished(side_talk.MODEL_GONE)
            return {"success": True, "response": "云端这会儿连不上"}
        return {"success": True, "response": f"答:{message}"}

    there.brain = brain
    return there


async def test_what_he_asked_while_the_cloud_was_down_is_kept_and_done_later(runtime, told, judged, cloud, fresh):
    runtime.brain = cloud.brain
    out = await ask(runtime, "订周六的票")
    assert out["response"].startswith("云端这会儿连不上") and "通了就接着办" in out["response"], "当场照实说,并且说留着"
    await settle()
    carry_on.get_unfinished().saved()
    kept = json.loads(fresh.read_text(encoding="utf-8"))["items"]
    assert [e["message"] for e in kept] == ["订周六的票"], "写在盘上:这时重启也丢不了"

    await ask(runtime, "要靠窗的")
    await settle()
    assert len(carry_on.get_unfinished().in_hand()) == 1, "断着的时候说的几句一起留着,不攒成一串"

    cloud.up = True
    side_talk.model_may_be_back()
    await settle()
    assert told == ["答:订周六的票"]
    assert "没能答他" in runtime.turns[-1][1] and "要靠窗的" in runtime.turns[-1][1]
    assert carry_on.get_unfinished().in_hand() == []


async def test_a_job_cut_off_half_way_waits_as_long_as_it_takes(runtime, told, cloud, monkeypatch):
    monkeypatch.setattr(side_talk, "OUTAGE_WAITS_S", (0.0, 0.01))

    async def brain(message, notes):
        if not any("step" in n for _, n in runtime.turns):
            await Hands().use("step", {"n": 1})
        return await cloud.brain(message, notes)

    runtime.brain = brain
    await ask(runtime, "半路断的事")
    while len(runtime.turns) < 8:
        await asyncio.sleep(0.01)
    assert told == [], "试了好多次也没算了"
    cloud.up = True
    await settle()
    assert told == ["答:半路断的事"] and "step" in runtime.turns[-1][1]


async def test_saying_stop_while_the_cloud_is_down_still_stops_it(runtime, told, judged, cloud):
    runtime.brain = cloud.brain
    await ask(runtime, "订周六的票")
    await settle()
    out = await ask(runtime, "停下")
    await settle()
    assert out["response"] == "停下了。" and carry_on.get_unfinished().in_hand() == []
    cloud.up = True
    side_talk.model_may_be_back()
    await settle()
    assert told == []


async def test_no_model_at_all_is_said_at_once(runtime, told):
    async def brain(message, notes):
        side_talk.not_finished(side_talk.MODEL_GONE)
        return {"success": True, "response": "没配模型"}

    runtime.brain = brain
    assert (await ask(runtime, "你好"))["response"] == "没配模型" and len(runtime.turns) == 1


async def test_someone_elses_agent_does_not_go_on_by_itself(runtime, told):
    stretches(runtime, total=7, each=3)
    await ask(runtime, "外面来的", source="outside_agent")
    await settle()
    assert len(runtime.turns) == 1 and told == []


async def test_after_a_crash_in_a_later_stretch_it_still_goes_on(runtime, told, monkeypatch, fresh):
    monkeypatch.setattr(carry_on, "WAIT_FOR_PERSON_S", 0.0)
    stuck = asyncio.Event()

    async def brain(message, notes):
        await Hands().use("step", {"n": len(runtime.turns)})
        if len(runtime.turns) == 2:
            await stuck.wait()
        if len(runtime.turns) == 1:
            side_talk.not_finished("步数用完")
        return {"success": True, "response": "接上做完了"}

    runtime.brain = brain
    await ask(runtime, "长事")
    await settle()
    carry_on.get_unfinished().saved()
    saved = fresh.read_text(encoding="utf-8")
    await runtime.stop_current_activity()
    await settle(5)
    carry_on.get_unfinished().saved()
    fresh.write_text(saved, encoding="utf-8")
    carry_on.reset_unfinished()
    carry_on.pick_up()
    await asyncio.gather(*carry_on._running)
    assert told == ["接上做完了"] and '"n": 1' in runtime.turns[-1][0] and '"n": 2' in runtime.turns[-1][0]


# ── 循环自己 ─────────────────────────────────────────────────────────────


async def test_the_loop_that_does_the_work_hears_a_change(monkeypatch):
    from core.agent.react_loop import run_react_tool_loop

    course, did = change_of_mind.Course(), []
    call = lambda n, d: {"id": n, "function": {"name": "book", "arguments": json.dumps({"day": d})}}  # noqa: E731
    replies = [([call("a", "明天"), call("b", "明天返程")], ""), ([call("c", "后天")], ""), ([], "订好了后天的")]

    async def llm(messages):
        calls, text = replies.pop(0)
        return types.SimpleNamespace(tool_calls=calls, content=text, provider="p")

    async def dispatch(name, args):
        did.append(args["day"])
        if len(did) == 1:
            course.say("不对,是后天")
        return {"success": True, "result": "ok"}

    said = [{"role": "user", "content": "订明天的票"}]
    with change_of_mind.on_course(course):
        out = await run_react_tool_loop(
            messages=said, llm_call=llm, dispatch_tool=dispatch, max_iterations=6, hears=True
        )
    assert did == ["明天", "后天"] and out.final_response.content == "订好了后天的" and course.unheard == []


async def test_it_stops_between_steps_before_the_time_runs_out(monkeypatch):
    """快到点了就在两步之间收住:到点硬切的话,正在做的那一步做没做成谁也不知道。"""
    from core.agent import react_loop
    from core.human_wait import run_within

    monkeypatch.setattr(react_loop, "WRAP_UP_BEFORE_S", 0.3)
    finished = []

    async def llm(messages):
        if "不能再调用工具" in str(messages[-1]["content"]):
            return types.SimpleNamespace(tool_calls=None, content="做了几步,还差几步", provider="p")
        call = {"id": f"c{len(finished)}", "function": {"name": "step", "arguments": json.dumps({"n": len(finished)})}}
        return types.SimpleNamespace(tool_calls=[call], content="", provider="p")

    async def dispatch(name, args):
        await asyncio.sleep(0.1)
        finished.append(args["n"])
        return {"success": True}

    loop = react_loop.run_react_tool_loop(
        messages=[{"role": "user", "content": "长事"}],
        llm_call=llm,
        dispatch_tool=dispatch,
        max_iterations=99,
        hears=True,
    )
    out = await run_within(loop, 2.0)
    assert out.final_response.content == "做了几步,还差几步" and 2 <= len(finished) <= 18


async def test_a_long_step_keeps_its_own_time(monkeypatch):
    from core import tool_permissions
    from core.human_wait import run_within

    monkeypatch.setattr(tool_permissions, "_long_running_s", lambda name, args: 0.4 if name == "long" else 0.0)

    async def step(s):
        await asyncio.sleep(s)
        return {"success": True}

    def run(name, s):
        return run_within(tool_permissions.within_its_own_limit(name, {}, step(s)), 0.1)

    assert (await run("long", 0.25))["success"]
    assert "执行超时" in (await run("long", 0.6))["error"]
    with pytest.raises(asyncio.TimeoutError):
        await run("short", 0.25)


# ── 面板那一格 ───────────────────────────────────────────────────────────


def panel(runtime, monkeypatch, wait_s, *says):
    import core.routes.chat as chat_mod

    monkeypatch.setenv("GALAXY_CHAT_TIMEOUT_S", str(wait_s))
    app = FastAPI()
    app.include_router(chat_mod.create_router(service_manager=None, config=None))
    out = []
    with TestClient(app) as client:
        for text in says:
            with client.stream("POST", "/api/v1/chat/stream", json={"message": text, "session_id": "s-panel"}) as r:
                out.append([json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")])
        time.sleep(1.0)  # 面板那头已经收完了,后台的还在做
    return out


def test_the_panel_hands_it_to_the_background_and_hears_when_it_is_done(runtime, told, judged, monkeypatch):
    monkeypatch.setattr(side_talk, "FLOWING_S", 0.0)

    async def brain(message, notes):
        if message != "大活":
            await asyncio.sleep(1.2)
            return {"success": True, "response": "在"}
        await Hands().use("look", {"at": 1})
        await asyncio.sleep(1.2)
        return {"success": True, "response": "大活做完了"}

    runtime.brain = brain
    first, second = panel(runtime, monkeypatch, 0.5, "大活", "在吗")
    done = [f for f in first if f["type"] == "done"][0]
    assert done["background"] and "后台接着做" in done["response"] and first[-1]["phase"] == "silent"
    assert [t for t in told if t.startswith("大活做完了")], "没有被掐掉,做完说了"
    assert any(f["type"] == "done" for f in second)


# ── 从手机、手表上交代的 ─────────────────────────────────────────────────


@pytest.fixture
def phone(monkeypatch):
    """装着桥接 Agent 的一台手机:发给它的每一条记在 ``phone.got``。"""
    from core import a2a_link, phone_bridge

    out = types.SimpleNamespace(got=[], online=True)

    async def send(device_id, kind, body=None, **kw):
        out.got.append((kind, body))
        return None, out.online

    monkeypatch.setattr(a2a_link, "send", send)
    monkeypatch.setattr(phone_bridge, "_conversation", lambda: "s-side")
    monkeypatch.setattr(phone_bridge, "_bridges", {})
    phone_bridge._bridge("phone-1").installed = True

    async def says(text, **more):
        env = types.SimpleNamespace(msg_id=text, task_id="", trace_id="", body={"text": text, **more})
        await phone_bridge._converse("phone-1", env, text)

    async def stops(text):
        await phone_bridge._on_conversation("phone-1", types.SimpleNamespace(msg_id="x", body={"stop": text}))

    out.says, out.stops = says, stops
    out.heard = lambda: [b["text"] for _, b in out.got]
    return out


async def test_photos_and_files_come_along_with_the_sentence(runtime, phone, monkeypatch, tmp_path):
    """手机上跟着一句话发的照片:大脑真看得到(摆正了的),文件知道在哪;别的设备的、没交完的不算。"""
    import io

    from PIL import Image

    from core import file_passing

    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(file_passing, "inbox", lambda: tmp_path / "inbox")
    file_passing.reset_file_passing()
    passing, folder = file_passing.get_file_passing(), tmp_path / "inbox"
    folder.mkdir()

    def came(name, data, device="phone-1", outcome="done"):
        t = passing.open(device, to_device=False, name=name, size=len(data), tell=False)
        (folder / name).write_bytes(data)
        t.saved_as, t.outcome = str(folder / name), outcome
        return t.id

    exif = Image.Exif()
    exif[0x0112] = 6  # 竖着拍的:像素是横的,靠这一格转过来
    shot = io.BytesIO()
    Image.new("RGB", (4000, 3000), "red").save(shot, "JPEG", exif=exif)
    ids = [
        came("照片.jpg", shot.getvalue()),
        came("合同.pdf", b"%PDF-1.4"),
        came("别人的.jpg", shot.getvalue(), device="phone-2"),
        came("没传完.jpg", b"", outcome=""),
    ]
    asked = []

    async def dispatch(**kw):
        asked.append(kw)
        return {"success": True, "response": "看到了"}

    monkeypatch.setattr(runtime, "_dispatch", dispatch)
    await phone.says("这是什么", files=ids)
    await phone.says("", files=ids[1:2])
    file_passing.reset_file_passing()

    first, second = asked
    said = first["message"]
    assert said.startswith("这是什么\n") and "照片.jpg" in said and "合同.pdf" in said
    assert "别人的" not in said and "没传完" not in said and "2 份没收到" in said
    (seen,) = first["multimodal_context"].images
    import base64

    w, h = Image.open(io.BytesIO(base64.b64decode(seen.data))).size
    assert h > w and h <= 2048, "没摆正,或者没缩小"
    assert "合同.pdf" in second["message"] and second["multimodal_context"] is None


async def test_the_phone_is_told_to_wait_only_when_it_has_to(runtime, judged, phone):
    long_job(runtime)
    job = ask(runtime, "大活")
    await settle()
    await phone.says("今天天气不错")
    assert phone.heard() == ["答:今天天气不错"], "当场就答的,别说「轮到你再说」"

    thinking = asyncio.Event()

    async def slow(message, notes):
        await thinking.wait()
        return {"success": True, "response": message}

    runtime.finish.set()
    await job
    runtime.brain = slow
    first = ask(runtime, "一")
    await settle()
    second = asyncio.create_task(phone.says("二"))
    await settle()
    assert "还在想" in phone.heard()[-1]
    thinking.set()
    await asyncio.gather(first, second)
    assert phone.heard()[-1] == "二"


async def test_a_job_stopped_from_elsewhere_ends_plainly_on_the_phone(runtime, judged, phone):
    long_job(runtime)
    job = asyncio.create_task(phone.says("大活"))
    await settle()
    await ask(runtime, "停下")
    await job
    assert phone.heard() == ["停下了。"]


async def test_a_job_done_over_says_so_on_the_phone(runtime, judged, phone, told, monkeypatch):
    monkeypatch.setattr(side_talk, "HEAR_WITHIN_S", 0.05)
    long_job(runtime)
    job = asyncio.create_task(phone.says("大活"))
    await settle()
    await ask(runtime, "换成红的")
    await asyncio.wait_for(job, 3)
    assert "重新做" in phone.heard()[-1]
    await runtime.stop_current_activity()


@pytest.mark.parametrize("online", [True, False])
async def test_a_finished_job_lands_in_the_phones_own_conversation(phone, monkeypatch, online):
    phone.online = online
    assert await speaking_up._on_device("phone-1", "长" * 3000) is online, "没连着:连上补发,这会儿先在电脑上说"
    kind, body = phone.got[0]
    assert kind == "conversation" and body["text"] == "长" * 3000 and not body.get("progress")


async def test_a_long_result_still_reaches_the_watch(monkeypatch):
    """手表的消息动作最多收 500 字;原先超过一个字就整条不发,做完了手表上什么都没有。"""
    from core.device_boundaries import check_params
    from core.interaction import agent_message
    from tests.device_self_frames import watch_self

    action, sent = watch_self(["notify"])["actions"][0], []

    async def notify(args):
        sent.append(args["text"])
        return {"success": check_params(action, {"text": args["text"]}) is None}

    monkeypatch.setattr(agent_message, "message_action", lambda did: action)
    monkeypatch.setattr(agent_message, "dispatch_notify_tool", notify)
    assert await speaking_up._on_device("watch-1", "长" * 900)
    assert len(sent[0]) == 500 and sent[0].endswith("…"), "手表同步对话时按这个记号换成整句"
    assert await speaking_up._on_device("watch-1", "短的") and sent[1] == "短的"


async def test_the_stop_button_on_the_phone_stops_that_one_and_nothing_else(runtime, judged, phone):
    long_job(runtime)
    job = asyncio.create_task(phone.says("大活"))
    await settle()
    aside = asyncio.create_task(phone.says("今天天气不错"))
    await asyncio.gather(aside, phone.stops("没说过的"))
    assert not job.done()
    await phone.stops("大活")
    await asyncio.wait_for(job, 3)
    assert phone.heard() == ["答:今天天气不错"], "手机自己按的,不用再回一句「停下了」"


async def test_a_stop_that_overtakes_the_start_still_counts(runtime, judged, phone):
    long_job(runtime)
    job = asyncio.create_task(phone.says("大活"))
    await asyncio.sleep(0)
    await phone.stops("大活")
    await asyncio.wait_for(job, 3)
    assert phone.heard() == []


async def test_progress_names_the_sentence_it_belongs_to(runtime, judged, phone):
    """手机同时等着几句,进度要认得出是哪一句的。"""
    from core.phone_bridge import note_to_device

    async def asks_first(message, notes):
        note_to_device("phone-1", "这一步要你点头")
        return {"success": True, "response": "好"}

    runtime.brain = asks_first
    await phone.says("删掉旧照片")
    await settle()
    note = next(b for _, b in phone.got if b.get("progress"))
    assert note["in_reply_to"] == "删掉旧照片"


# ── 手机自己能做的,当场就做 ─────────────────────────────────────────────


@pytest.fixture
def written(monkeypatch):
    """记进对话主线的每一句。"""
    from core import session_memory_facade

    out = []

    async def record(**kw):
        out.append((kw["role"], kw["content"]))

    monkeypatch.setattr(session_memory_facade, "record_session_turn", record)
    return out


async def takes(text):
    from core import phone_bridge

    await phone_bridge._on_conversation("phone-1", types.SimpleNamespace(msg_id="y", body={"take": text}))


async def test_what_the_phone_can_do_alone_is_left_to_it_before_the_center_acts(runtime, judged, phone, written):
    async def thinking(message, notes):
        await asyncio.sleep(30)

    runtime.brain = thinking
    said = asyncio.create_task(phone.says("打开手电"))
    await asyncio.sleep(0)
    await takes("打开手电")  # 比中心开始想还早也算数
    await asyncio.wait_for(said, 3)
    await settle()
    assert phone.got == [("conversation", {"in_reply_to": "打开手电", "taken": True})]
    assert written[0] == ("user", "打开手电") and "手机自己在做" in written[1][1], "中心知道说过什么、谁在做"


async def test_the_words_left_to_the_phone_are_written_down_once(runtime, judged, phone, written):
    """被停下的那一轮自己也会记下原话(core/agent/kernel.py),让出去的由让的那边记。"""
    from core.agent.kernel import AgentKernel

    async def thinking(message, notes):
        try:
            await asyncio.sleep(30)
        finally:
            await AgentKernel._record_session(None, "s", message, "")

    runtime.brain = thinking
    said = asyncio.create_task(phone.says("打开手电"))
    await settle()
    await takes("打开手电")
    await asyncio.wait_for(said, 3)
    await settle()
    assert [w for w in written if w[0] == "user"] == [("user", "打开手电")]


async def test_the_phone_does_not_wait_behind_what_the_center_is_thinking_about(runtime, judged, phone, written):
    async def thinking(message, notes):
        await asyncio.sleep(30)

    runtime.brain = thinking
    first = asyncio.create_task(phone.says("想个难题"))
    await settle()
    second = asyncio.create_task(phone.says("打开手电"))
    await settle()
    await takes("打开手电")
    await asyncio.wait_for(second, 3)
    assert not first.done(), "前面那句照样在想"
    await phone.stops("想个难题")
    await asyncio.wait_for(first, 3)


async def test_what_the_center_already_started_stays_with_the_center(runtime, judged, phone, written):
    long_job(runtime)
    job = asyncio.create_task(phone.says("大活"))
    await settle()
    await takes("大活")
    await settle()
    runtime.finish.set()
    await asyncio.wait_for(job, 3)
    await takes("大活")
    await settle()
    assert phone.heard() == ["大活做完了"] and written == [], "不会两边各做一遍"
