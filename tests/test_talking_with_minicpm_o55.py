"""本机的 MiniCPM-o 5.5(``core.omni_engine`` + ``core.voice_omni_talk`` + ``scripts/setup_omni_talk.py``)。

引擎换成替身:帧的形状、顺序、哪些会被拒绝,照着它的源码(``tools/server/ws_handler.cpp``)来。
真跑的是:一秒一份地送、收声音和字、开口停口、插话、它自己把事交给智能体并用自己的声音回报、本机替它开口、
跟不上时换回本机拼的那套,以及档位怎么选它。
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import types

import pytest

np = pytest.importorskip("numpy")
websockets = pytest.importorskip("websockets")

import core.model_catalog as mc  # noqa: E402
import core.omni_engine as engine  # noqa: E402
import core.voice_duplex_session as vds  # noqa: E402
import core.voice_local_talk as vlt  # noqa: E402
import core.voice_omni_talk as vot  # noqa: E402
import scripts.setup_omni_talk as setup  # noqa: E402
from core.voice_duplex_adapters import DuplexEventType as T  # noqa: E402
from core.voice_duplex_capability import duplex_capability  # noqa: E402
from core.voice_duplex_session import open_realtime  # noqa: E402

O45, O55 = "openbmb/minicpm-o4.5", engine.TAG


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for k in ("PROVIDER", "API_KEY", "URL", "MODEL"):
        monkeypatch.delenv(f"GALAXY_REALTIME_{k}", raising=False)
    for layer in ("_from_panel", "_from_vault"):
        monkeypatch.setattr(f"core.secret_resolution.{layer}", lambda _k: "")
    monkeypatch.setattr(vds, "_native_audio_on", lambda: False)
    monkeypatch.setattr(vlt, "why_not", lambda: "")
    monkeypatch.setattr(engine, "home", lambda: tmp_path / "engine")
    monkeypatch.setattr(engine, "weights_dir", lambda: tmp_path / "weights")
    monkeypatch.setattr(engine, "_engine", None)
    monkeypatch.setattr(engine, "_gave_up", "")
    monkeypatch.setattr(engine, "_wanted", False)


# ── 引擎的替身 ────────────────────────────────────────────────────────────


class Backend:
    """``/backend``。``plan`` 按份给出每一秒做什么:文字 = 说这句,None = 听着;用完了就一直听。

    声音比字晚一份到 —— 真引擎就是这样(合成在另一个线程里)。
    """

    def __init__(self):
        self.plan, self.units, self.init, self.slow, self.busy, self.late = [], [], None, 0.0, False, []

    async def __call__(self, ws):
        send = lambda **m: ws.send(json.dumps({"session_id": "s", **m}))  # noqa: E731
        first = json.loads(await ws.recv())
        if first.get("type") != "session.init" or self.busy:
            return await send(type="session.closed", reason="session_limit_reached" if self.busy else "invalid_init")
        self.init = first["payload"]
        await send(type="session.created")
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] != "input.append" or "input" not in msg:
                return await send(type="session.closed", reason="unexpected_message_type")
            unit = msg["input"]
            self.units.append(unit)
            await asyncio.sleep(self.slow)
            ref = {"input_id": unit["input_id"], "unit_index": len(self.units) - 1, "response_id": "r"}
            for old in self.late:
                sound = base64.b64encode(np.full(2400, 0.25, "<f4").tobytes()).decode()
                await send(type="response.output.delta", kind="audio", audio=sound, **old)
            words = None if unit["force_listen"] or not self.plan else self.plan.pop(0)
            self.late = [ref] if words else []
            if words:
                await send(type="response.output.delta", kind="text", text=words, **ref)
                await send(type="response.done", text=words, audio=None, reason="turn_end", **ref)
            else:
                await send(type="response.output.delta", kind="listen", **ref)


class AgentBackend(Backend):
    """同一个 ``/backend``,``fc_duplex`` 的会话。``plan`` 里的一秒:文字 = 说这句(句号结尾 = 这段说完),
    字典 = 说着话调这个工具,None = 听着。外面递进来的(工具结果、插进来的消息)在下一份开头才算收到。"""

    OLD = {"system_prompt", "instructions", "tools", "tts_ref", "ref_audio_base64"}

    def __init__(self):
        super().__init__()
        self.told, self.calls, self.came = [], {}, []

    async def __call__(self, ws):
        send = lambda **m: ws.send(json.dumps(m))  # noqa: E731
        self.init = json.loads(await ws.recv())["payload"]
        if not self.init.get("fc_duplex") or self.OLD & self.init.keys():
            return await send(type="session.closed", reason="invalid_init")
        await send(type="session.created", session_id="s")
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input.tool_result":
                if msg["tool_call_id"] not in self.calls:
                    return await send(type="session.closed", reason="tool_result_error")
                self.calls[msg["tool_call_id"]] = msg["content"]
                self.came.append("result")
                continue
            if msg["type"] == "input.standalone_event":
                self.told.append(msg["content"])
                self.came.append("note")
                continue
            if msg["type"] != "input.append":
                return await send(type="session.closed", reason="unexpected_message_type")
            unit, n = msg["input"], len(self.units)
            if self.init["input_mode"] == "omni" and len(unit.get("video_frames") or []) != 1:
                return await send(type="session.closed", reason="input_mode_error")
            self.units.append(unit)
            came, self.came = self.came, []
            await send(type="response.unit.started", input_id=unit["input_id"], unit_index=n, tool_events=came)
            await asyncio.sleep(self.slow)
            for old in self.late:
                sound = base64.b64encode(np.full(2400, 0.25, "<f4").tobytes()).decode()
                await send(type="response.spoken.delta", unit_index=old, audio=sound, sample_rate=24000)
            now = self.plan.pop(0) if self.plan else None
            self.late = [n] if isinstance(now, str) else []
            if self.late:
                await send(type="response.spoken.delta", unit_index=n, steps=[{"kind": "text", "text": now}])
            why = "listen" if not self.late else "turn_eos" if now.endswith("。") else "slot_eos"
            await send(type="response.spoken.end", unit_index=n, reason=why)
            if isinstance(now, dict):
                name = f"tc_{len(self.calls) + 1:06d}"
                self.calls[name] = None
                await send(type="response.tool_call.begin", tool_call_id=name, unit_index=n)
                await send(type="response.tool_call.done", tool_call_id=name, unit_index=n, full_text="…", **now)
            await send(type="response.non_spoken.end", unit_index=n, reason="no_action")
            await send(type="response.unit.committed", unit_index=n)
            steps = 30 if isinstance(now, dict) else 1
            await send(type="response.unit.metrics", unit_index=n, non_spoken_steps=steps, generate_ms=steps * 30)


async def _serve(b, monkeypatch, **more):
    async with websockets.serve(b, "127.0.0.1", 0) as srv:
        url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}/backend"
        monkeypatch.setattr(engine, "_engine", types.SimpleNamespace(url=url, stop=lambda: None, **more))
        yield b


@pytest.fixture
async def backend(monkeypatch):
    async for b in _serve(Backend(), monkeypatch):
        yield b


@pytest.fixture
async def acting(monkeypatch):
    async for b in _serve(AgentBackend(), monkeypatch, tool_tokens=20):
        yield b


@pytest.fixture
def parts(monkeypatch, tmp_path):
    """本机那半边的听写、模型、合成。"""
    p = types.SimpleNamespace(heard=[], replies=[], asked=[])

    async def chat(messages, *, stream, **_):
        p.asked.append(messages)
        reply = p.replies.pop(0)
        stream.feed(reply)
        return types.SimpleNamespace(content=reply)

    async def ready():
        return object()

    names = itertools.count()

    async def synth(text):
        path = tmp_path / f"{next(names)}.pcm"
        path.write_text(text, encoding="utf-8")
        return str(path)

    monkeypatch.setattr("core.modality_bridge._get_asr", lambda: object())
    monkeypatch.setattr("core.modality_bridge.transcribe_quickly", lambda *_: p.heard.pop(0) if p.heard else "")
    monkeypatch.setattr("core.speech_output.speech_engine_ready", ready)
    monkeypatch.setattr("core.speech_output.synthesize_to_file", synth)
    monkeypatch.setattr("core.modality_bridge._decode_audio_to_pcm", lambda raw, rate: np.full(rate // 20, 0.1, "f4"))
    monkeypatch.setattr("core.llm.route_authority.get_llm_route_authority", lambda: types.SimpleNamespace(chat=chat))
    return p


async def _open():
    sess = await open_realtime(lambda cfg: setattr(cfg, "instructions", "你是 Galaxy"))
    if isinstance(sess, vot.OmniTalk):
        sess._vad.process_frame = lambda f: types.SimpleNamespace(is_speaking=bool(np.abs(f).max() > 0.1))
    return sess


async def _hears(sess, seconds, loud=False, fast=0.004):
    frame = np.full(1600, 9000 if loud else 3, "<i2").tobytes()
    for _ in range(round(seconds * 10)):
        await sess.send_audio(frame)
        await asyncio.sleep(fast)


async def _events(sess, settle=0.15):
    out = []
    while (ev := await sess.next_event(timeout=settle)) is not None:
        out.append(ev)
    return out


# ── 一场对话 ──────────────────────────────────────────────────────────────


async def test_it_hears_sees_and_answers_by_itself(backend, parts):
    parts.heard = ["今天几号"]
    sess = await _open()
    assert isinstance(sess, vot.OmniTalk) and backend.init["mode"] == "full_duplex" and backend.init["use_tts"]
    assert backend.init["instructions"] == "你是 Galaxy"
    await sess.send_video_frame(b"jpeg")
    await _hears(sess, 1.0, loud=True)
    backend.plan = ["今天", "五号。"]
    await _hears(sess, 6.0)
    got = await _events(sess)
    await sess.close()

    assert len(backend.units) == 7 and [bool(u.get("video_frames")) for u in backend.units] == [True] + [False] * 6
    assert base64.b64decode(backend.units[0]["video_frames"][0]) == b"jpeg"
    assert len(np.frombuffer(base64.b64decode(backend.units[0]["audio"]), "<f4")) == 16000
    kinds = [e.type for e in got]
    assert kinds.count(T.USER_SPEECH_STARTED) == kinds.count(T.USER_SPEECH_STOPPED) == 1
    assert [e.text for e in got if e.type is T.FINAL_TRANSCRIPT] == ["今天几号"]
    assert "".join(e.text for e in got if e.type is T.ASSISTANT_TEXT_DELTA) == "今天五号。"
    sounds = [e for e in got if e.type is T.ASSISTANT_AUDIO_DELTA]
    assert len(sounds) == 2 and len(base64.b64decode(sounds[0].audio_b64)) == 2400 * 2  # 换成了 16 位
    # 晚到的那块声音也在「说完了」之前
    assert kinds.count(T.RESPONSE_DONE) == 1 and kinds.index(T.RESPONSE_DONE) > max(
        i for i, k in enumerate(kinds) if k is T.ASSISTANT_AUDIO_DELTA
    )
    assert {"role": "assistant", "content": "今天五号。"} in sess._history


async def test_being_interrupted_makes_it_listen_until_he_is_done(backend, parts):
    backend.plan = ["很久很久", "以前,", "有一座山", "山里有庙"]
    sess = await _open()
    await _hears(sess, 2.0)
    await _events(sess)
    assert sess.responding and await sess.interrupt()
    assert not await sess.interrupt()  # 已经停了
    await _hears(sess, 2.0, loud=True)
    assert [u["force_listen"] for u in backend.units] == [False, False, True, True]
    got = await _events(sess)
    assert not [e for e in got if e.type is T.ASSISTANT_AUDIO_DELTA]  # 叫停之前那几份,声音晚到了也不要
    await _hears(sess, 2.0)
    assert not backend.units[-1]["force_listen"]  # 他说完了,又由它自己决定开不开口
    await sess.close()


async def test_news_from_the_agent_is_spoken_by_this_computer_while_it_listens(backend, parts):
    parts.replies = ["报告写好了。"]
    sess = await _open()
    await _hears(sess, 1.0)
    backend.plan = ["我来插一句"]
    assert await sess.send_note("报告写完了,告诉他")
    await _hears(sess, 1.0, fast=0)
    got = await _events(sess)
    assert [u["force_listen"] for u in backend.units] == [False, True]
    assert "报告写好了。" in "".join(e.text for e in got if e.type is T.ASSISTANT_TEXT_DELTA)
    assert [e for e in got if e.type is T.ASSISTANT_AUDIO_DELTA] and got[-1].type is T.RESPONSE_DONE
    assert all(u.keys() <= {"audio", "input_id", "force_listen", "video_frames"} for u in backend.units)
    await sess.close()


async def test_it_hands_the_work_over_itself_and_reports_in_its_own_voice(acting, parts, monkeypatch):
    """电脑旁说一句「帮我打开记事本」:它答应着就把事交了,智能体做完,由它自己说 —— 没有旁听、没有第二个声音。"""
    import core.voice_call_agent as vca

    asked = []

    class Runtime:
        async def handle_request(self, **req):
            asked.append(req)
            return {"success": True, "response": "记事本打开了"}

    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", Runtime)
    monkeypatch.setattr(vca, "_judge", None)  # 谁也不许再去猜他要不要做事
    parts.heard = ["帮我打开记事本"]
    sess = await open_realtime(lambda cfg: vca.configure_call_session(cfg, device_id=""))
    sess._vad.process_frame = lambda f: types.SimpleNamespace(is_speaking=bool(np.abs(f).max() > 0.1))
    assert [t["function"]["name"] for t in acting.init["system"]["tools"]] == [t["name"] for t in vca.CALL_TOOLS]
    assert "agent_do" in acting.init["system"]["segments"][0]["text"]
    assert acting.init["config"]["sliding_window_mode"] == "kv_surgery"  # 不说的话,窗口一满它就断
    assert acting.init["config"]["non_spoken_budget_while_listening"] == 20

    agent = vca.CallAgent("", "desktop", sess, source=vca.DESKTOP_SOURCE)
    got = []

    async def follow():
        async for ev in sess.events():
            got.append(ev)
            await agent.on_event(ev)

    ears = asyncio.ensure_future(follow())
    do = {"call": {"name": "agent_do", "arguments": {"what": "打开记事本"}}}
    acting.plan = ["好,", do, "我来。"]
    await _hears(sess, 1.0, loud=True)
    await _hears(sess, 7.0, fast=0.01)
    assert await asyncio.to_thread(_wait, lambda: acting.told)
    acting.plan = ["记事本打开了。"]
    await _hears(sess, 5.0, fast=0.01)
    await sess.close()
    ears.cancel()

    (req,) = asked
    assert req["source"] == "voice_duplex" and req["message"] == "打开记事本\n(他的原话:「帮我打开记事本」)"
    assert acting.calls["tc_000001"]["ok"]
    assert "【回报】" in acting.told[0] and "记事本打开了" in acting.told[0]
    assert not parts.asked  # 本机的模型没替它开过口
    assert [t["content"] for t in agent.transcript if t["role"] == "assistant"] == ["好,我来。", "记事本打开了。"]
    assert all(len(u["video_frames"]) == 1 for u in acting.units)


async def test_it_does_a_simple_thing_itself_and_passes_on_what_it_cannot(acting, parts, monkeypatch):
    """「点保存」它自己点;没点成的连同试过什么交给智能体。没测过它会用的机器上,这个工具根本不给它。"""
    import core.voice_call_agent as vca
    from core import desktop_simple

    def tools(device_id=""):
        cfg = types.SimpleNamespace(provider="omni_talk", url="", instructions="", tools=None)
        vca.configure_call_session(cfg, device_id=device_id)
        return [t["name"] for t in cfg.tools]

    assert "screen_do" not in tools()
    monkeypatch.setattr(engine, "measured", lambda: {"does_simple_things": True})
    assert "screen_do" in tools() and "screen_do" not in tools("phone-1")  # 在手机上说的,动的不是他面前那台

    asked, done = [], []

    class Runtime:
        async def handle_request(self, **req):
            asked.append(req["message"])
            return {"success": True, "response": "好了"}

    async def do(what, target, text):
        done.append((what, target, text))
        return desktop_simple.Done(target == "保存", f"点了「{target}」" if target == "保存" else f"没找到「{target}」")

    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", Runtime)
    monkeypatch.setattr(desktop_simple, "do", do)
    monkeypatch.setattr(vca, "WORDS_WITHIN_S", 0.05)
    call = lambda target: {"call": {"name": "screen_do", "arguments": {"do": "点", "target": target}}}  # noqa: E731
    acting.plan = [call("保存"), call("保存"), call("导出")]
    sess = await _open()
    agent = vca.CallAgent("", "desktop", sess, source=vca.DESKTOP_SOURCE)

    async def follow():
        async for ev in sess.events():
            if ev.type is T.TOOL_CALL and ev.tool_call_id != "tc_000001":
                agent._spoke_at = vca.time.time()  # 后两次是他说了话的
            await agent.on_event(ev)

    ears = asyncio.ensure_future(follow())
    await _hears(sess, 5.0, fast=0.01)
    await asyncio.to_thread(_wait, lambda: asked)
    await sess.close()
    ears.cancel()
    assert not acting.calls["tc_000001"]["ok"] and "没说话" in acting.calls["tc_000001"]["result"]
    assert acting.calls["tc_000002"] == {"ok": True, "result": "点了「保存」"}
    assert "交给执行部分" in acting.calls["tc_000003"]["status"]
    assert done == [("点", "保存", ""), ("点", "导出", "")]
    assert len(asked) == 1 and "导出" in asked[0] and "没找到" in asked[0]


async def test_each_second_shows_the_last_picture_or_a_black_one(acting, parts):
    sess = await _open()
    await _hears(sess, 1.0)
    await sess.send_video_frame(b"jpeg")
    await _hears(sess, 2.0)
    await _events(sess)
    await sess.close()
    shown = [base64.b64decode(u["video_frames"][0]) for u in acting.units]
    assert shown[0][:2] == b"\xff\xd8" and shown[1:] == [b"jpeg", b"jpeg"]


async def test_stopping_it_drops_the_rest_of_that_sentence_only(acting, parts):
    """没法逼它只听:叫停以后,那一句剩下的几秒都不要;说到头了,新的一句照常出来。"""
    acting.plan = ["很久", "以前", "有座山", "山里有庙。", None, "你说。"]
    sess = await _open()
    await _hears(sess, 2.0)
    await _events(sess)
    assert sess.responding and await sess.interrupt()
    await _hears(sess, 7.0)
    got = await _events(sess)
    await sess.close()
    assert "".join(e.text for e in got if e.type is T.ASSISTANT_TEXT_DELTA) == "你说。"
    assert len([e for e in got if e.type is T.ASSISTANT_AUDIO_DELTA]) == 1


async def test_a_call_it_wrote_wrong_gets_an_answer_instead_of_silence(acting, parts):
    from core.voice_call_agent import CallAgent

    acting.plan = [{"error": "invalid tool call XML"}]
    sess = await _open()
    await _hears(sess, 1.0)
    agent = CallAgent("", "desktop", sess, source="voice_duplex")
    for ev in await _events(sess):
        await agent.on_event(ev)
    await _hears(sess, 1.0)
    await _events(sess)
    await sess.close()
    assert acting.calls["tc_000001"] == {"ok": False, "error": "没有这个工具:"}


async def test_what_it_thought_of_itself_is_not_taken_as_his_word(acting, parts, monkeypatch):
    """他没开口、或者开了口还没听写出来:模型交过来的只是它自己的意思,不能当成人在点头。"""
    import core.voice_call_agent as vca
    from core.device_onboarding.conversation import his_words, interpret_reply

    sess = await _open()
    sess.config.tools = vca.CALL_TOOLS
    monkeypatch.setattr(vca, "WORDS_WITHIN_S", 0.05)
    agent = vca.CallAgent("", "desktop", sess, source=vca.DESKTOP_SOURCE)
    assert await agent._as_he_said("接入那台电视") == ("接入那台电视", "device_call")
    agent._said, agent._said_at = "好", 0.0  # 很久以前说的
    assert (await agent._as_he_said("好"))[1] == "device_call"
    await agent.on_event(vds.DuplexEvent(T.FINAL_TRANSCRIPT, text="好"))
    message, source = await agent._as_he_said("确认接入那台电视")
    assert source == "voice_duplex" and interpret_reply(his_words(message)) is True
    assert (await agent._as_he_said("也接入那个音箱"))[1] == "device_call"  # 一声「好」只答应一件事
    await agent.on_event(vds.DuplexEvent(T.FINAL_TRANSCRIPT, text="先等等"))
    message, _ = await agent._as_he_said("好")  # 模型替他说了「好」
    assert interpret_reply(his_words(message)) is not True
    await agent.on_event(vds.DuplexEvent(T.USER_SPEECH_STARTED))
    assert (await agent._as_he_said("好"))[1] == "device_call"
    await sess.close()


async def test_when_it_cannot_keep_up_our_own_takes_over(backend, parts):
    backend.slow = 0.5
    sess = await _open()
    await _hears(sess, vot.TOO_FAR_BEHIND + 2.0, fast=0)
    got = await _events(sess)
    assert got[-1].type is T.SESSION_CLOSED and not sess.connected and not sess.closed_by_us
    assert engine.talk_url() == "" and "跟不上" in sess.last_error
    assert type(await _open()) is vlt.LocalTalk  # 对话重连时拿到的就是它
    engine.follow(True, again=False)
    assert engine._gave_up  # 开着的时候不会自己又去试


async def test_a_second_call_gets_our_own_while_it_is_taken(backend, parts):
    backend.busy = True
    assert type(await _open()) is vlt.LocalTalk


def test_it_is_offered_as_free_and_local(monkeypatch):
    monkeypatch.setattr(engine, "_engine", types.SimpleNamespace(url="ws://127.0.0.1:9/backend", stop=lambda: None))
    cap = duplex_capability()
    assert cap.available and cap.source == "native_local" and not cap.metered


# ── 档位 ──────────────────────────────────────────────────────────────────


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(mc, "_STATE_FILE", tmp_path / "model_state.json")
    for k in ("GALAXY_MODEL_TIER", "OLLAMA_MODEL", "GALAXY_PERCEPTION_MODEL", "GALAXY_LOCAL_BRAIN"):
        monkeypatch.setenv(k, "")
    monkeypatch.setattr(engine, "ready", lambda: state.ready)
    state.ready = False
    return state


def test_picking_tier_b_uses_it_only_where_it_was_measured_to_keep_up(state):
    mc.save_tier("B")
    assert mc.active_tags("B") == [O45]
    state.ready = True
    mc.save_tier("B")
    assert mc.active_tags("B") == [O55] and mc.main_brain() == O45  # 文字还是能答文字的那个
    assert mc.model_for_role(mc.SLOT_REASONING, "B") == O45
    mc.save_tier("B", main_brain=O45)
    assert mc.active_tags("B") == [O45]
    mc.save_tier("B", main_brain=O55)
    assert mc.active_tags("B") == [O55]
    mc.save_tier("C")
    assert O55 not in mc.active_tags("C") and O55 not in mc.choice_order()


def test_with_it_on_the_card_text_goes_to_the_cloud(state, monkeypatch):
    from core.local_brain_policy import local_brain_wanted

    monkeypatch.delenv("OLLAMA_MODEL")
    mc.save_tier("B", main_brain=O55)
    mc.mark_chosen_on_purpose()
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    assert not local_brain_wanted(has_cloud=True)[0]
    assert local_brain_wanted(has_cloud=False)[0]  # 没有云端:4.5 照样拉起来答文字


def test_what_is_missing_says_how_to_get_it(state):
    from core.runtime_readiness import slot_runtime_gaps

    mc.save_tier("B", main_brain=O55)
    assert "scripts/setup_omni_talk.py" in slot_runtime_gaps("B")[0]["detail"]


async def test_the_panel_cannot_pick_it_before_it_was_measured(state):
    from core.routes.models import SlotSelectRequest, TierSelectRequest, select_slot, select_tier

    mc.save_tier("B")
    for got in (
        await select_tier(TierSelectRequest(tier="B", main_brain=O55)),
        await select_slot(SlotSelectRequest(role="perception", model=O55)),
    ):
        assert not got["success"] and "setup_omni_talk" in got["error"]
    assert mc.active_tags("B") == [O45]


# ── 起停 ──────────────────────────────────────────────────────────────────


def _install(n_cpu_moe=7):
    exe = engine.home() / "build" / "bin" / ("llama-omni-server" + (".exe" if engine.os.name == "nt" else ""))
    for p in [exe, *(engine.weights_dir() / w for w in (engine.MAIN, *engine.PARTS))]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    engine.record({"keeps_up": True, "n_cpu_moe": n_cpu_moe, "tool_tokens": 12})


class Process:
    made: list = []

    def __init__(self, n_cpu_moe, threads, tool_tokens):
        self.tool_tokens = tool_tokens
        self.n_cpu_moe, self.error, self.url, self.stopped = n_cpu_moe, "没显存", "ws://x/backend", False
        Process.made.append(self)

    def start(self):
        return self.starts

    def stop(self):
        self.stopped = True


def _wait(check):
    import time

    for _ in range(200):
        if check():
            return True
        time.sleep(0.01)
    return False


def test_the_engine_follows_the_tier(monkeypatch):
    monkeypatch.setattr(engine, "OmniEngine", Process)
    monkeypatch.setattr(Process, "made", [])
    monkeypatch.setattr(Process, "starts", True, raising=False)
    told = []
    assert not engine.ready()
    _install()
    assert engine.ready()
    engine.follow(True, changed=lambda: told.append(1))
    assert _wait(lambda: told) and engine.talk_url() and Process.made[0].n_cpu_moe == 7
    assert engine.tool_tokens() == 12
    engine.follow(True)
    engine.follow(False)
    assert len(Process.made) == 1 and Process.made[0].stopped and not engine.talk_url() and not engine.tool_tokens()
    monkeypatch.setattr(Process, "starts", False)
    engine.follow(True)
    assert _wait(lambda: engine._gave_up) and not engine.talk_url()


def test_a_failed_speed_test_means_not_ready():
    _install()
    engine.record({"keeps_up": False})
    assert engine.installed() and not engine.ready()


# ── 测速 ──────────────────────────────────────────────────────────────────


async def test_the_speed_test_tells_fast_from_slow(backend, monkeypatch):
    monkeypatch.setattr(setup, "UNIT_S", 0.05)
    url, quiet = engine._engine.url, np.zeros(0, "f4")
    backend.plan = ["讲"] * 60
    fast = await setup.talk(url, quiet, seconds=60)
    assert not fast["error"] and fast["spoke_s"] > 5 and setup.verdict(fast) == ""
    backend.plan, backend.slow = ["讲"] * 60, 0.3
    slow = await setup.talk(url, quiet, seconds=60)
    assert slow["behind"] >= vot.TOO_FAR_BEHIND and "落后" in setup.verdict(slow)


async def test_the_speed_test_also_sees_whether_it_hands_work_over(acting, monkeypatch):
    monkeypatch.setattr(setup, "UNIT_S", 0.05)
    url, quiet = engine._engine.url, np.zeros(0, "f4")
    open_it = {"call": {"name": "screen_do", "arguments": {"do": "打开", "target": "记事本"}}}
    look_up = {"call": {"name": "agent_do", "arguments": {"what": "查一下明天的天气"}}}
    acting.plan = [open_it, look_up] + ["讲"] * 58
    got = await setup.talk(url, quiet, 20, seconds=60)
    assert got["does_simple_things"] and "自己做" in setup._words({**got, "why_not": "", "tool_tokens": 20})
    assert got["handed"] and not got["error"] and got["spoke_s"] > 5 and acting.calls["tc_000001"] == {"ok": True}
    assert (30, 900.0) in got["wrote"]
    acting.plan, acting.units = ["讲"] * 60, []
    lazy = await setup.talk(url, quiet, 20, seconds=60)
    assert not lazy["does_simple_things"] and "没把该交的事交出去" in setup.verdict(
        {**lazy, "behind": 1, "slow_unit_s": 0.01, "silent_s": 0}
    )


async def test_one_run_loads_the_engine_talks_and_puts_it_away(acting, monkeypatch):
    made, url = [], engine._engine.url

    class Loaded:
        error = ""

        def __init__(self, n, tool_tokens):
            self.url, self.asked, self.stopped = url, (n, tool_tokens), False
            made.append(self)

        def start(self):
            return not self.error

        def stop(self):
            self.stopped = True

    async def question(text):
        assert "打开记事本" in text
        return np.zeros(0, "f4")

    monkeypatch.setattr(setup, "UNIT_S", 0.05)
    monkeypatch.setattr(setup.talk, "__defaults__", (0, 60))
    monkeypatch.setattr(setup, "_question", question)
    monkeypatch.setattr(setup, "gpu", lambda: {"free": 6000, "total": 8192})
    monkeypatch.setattr(setup, "_layers_on_gpu", lambda free: 30)
    monkeypatch.setattr(engine, "OmniEngine", Loaded)
    acting.plan = [{"call": {"name": "agent_do", "arguments": {"what": "打开记事本"}}}] + ["讲"] * 59
    run, n_next = await asyncio.to_thread(setup._one_run, engine.ALL_EXPERTS, 45)
    assert run["handed"] and not run["error"] and run["vram_free_mb"] == 6000 and n_next == 30
    assert made[0].asked == (engine.ALL_EXPERTS, 45) and made[0].stopped
    Loaded.error = "显存不够"
    run, _ = await asyncio.to_thread(setup._one_run, 30, 0)
    assert "显存不够" in run["why_not"] and made[1].stopped


def test_it_tries_handing_over_first_then_gives_it_less_to_write_then_goes_without(monkeypatch):
    tried = []

    def one_run(good):
        def run(n, tokens):
            tried.append((n, tokens))
            ok = good(n, tokens)
            wrote = [(1, 200.0)] * 20 + [(40, 1600.0)] * 5  # 听一秒要 200 毫秒,写一个字 40 毫秒
            return {
                **{"n_cpu_moe": n, "tool_tokens": tokens, "why_not": "" if ok else "慢", "error": ""},
                **{"unit_s": 0.4, "slow_unit_s": 0.5, "answer_s": 1, "wrote": wrote if tokens else []},
            }, (30 if n == engine.ALL_EXPERTS else 0)

        return run

    _install()
    monkeypatch.setattr(setup, "_one_run", one_run(lambda n, t: 0 < t < 45))
    assert setup.measure() and tried == [(engine.ALL_EXPERTS, 45), (30, 20)]
    assert engine.measured()["tool_tokens"] == 20 and engine.ready() and "wrote" not in engine.measured()
    tried.clear()
    monkeypatch.setattr(setup, "_one_run", one_run(lambda n, t: t == 0))
    assert setup.measure() and tried[-1] == (30, 0) and engine.measured()["tool_tokens"] == 0
    monkeypatch.setattr(setup, "_one_run", one_run(lambda n, t: False))
    assert not setup.measure() and not engine.ready()


def test_gaps_in_the_voice_count_against_it():
    even = setup.summary([0.4] * 10, [(i, 1.0) for i in range(10)], 0.0)
    assert even["silent_s"] == 0 and even["spoke_s"] == 10 and not setup.verdict({**even, "behind": 1})
    holes = setup.summary([0.4] * 10, [(i * 1.5, 1.0) for i in range(10)], 0.0)
    assert "断了" in setup.verdict({**holes, "behind": 1})
    assert "没开口" in setup.verdict({**setup.summary([0.4], [], 0.0), "behind": 0})


def test_spare_memory_on_the_card_takes_some_experts_back():
    _install()
    (engine.home() / "engine.log").write_text("print_info: n_layer               = 40\n", encoding="utf-8")
    with open(engine.weights_dir() / engine.MAIN, "wb") as f:
        f.truncate(20000 * 1024**2)  # 稀疏文件,不真占盘
    assert setup._layers_on_gpu(1000) == 0  # 没富余
    assert setup._layers_on_gpu(setup.SPARE_VRAM_MB + 450 * 4 + 10) == 36
