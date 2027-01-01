"""本机的 MiniCPM-o 5.5(``core.omni_engine`` + ``core.voice_omni_talk`` + ``scripts/setup_omni_talk.py``)。

引擎换成替身:帧的形状、顺序、哪些会被拒绝,照着它的源码(``tools/server/ws_handler.cpp``)来。
真跑的是:一秒一份地送、收声音和字、开口停口、插话、本机替它开口、跟不上时换回本机拼的那套,以及档位怎么选它。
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


@pytest.fixture
async def backend(monkeypatch):
    b = Backend()
    async with websockets.serve(b, "127.0.0.1", 0) as srv:
        url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}/backend"
        monkeypatch.setattr(engine, "_engine", types.SimpleNamespace(url=url, stop=lambda: None))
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
    engine.record({"keeps_up": True, "n_cpu_moe": n_cpu_moe})


class Process:
    made: list = []

    def __init__(self, n_cpu_moe, threads):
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
    engine.follow(True)
    engine.follow(False)
    assert len(Process.made) == 1 and Process.made[0].stopped and not engine.talk_url()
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
    assert not fast["error"] and fast["spoke_s"] > 5 and fast["behind"] <= 2 and setup.verdict(fast) == ""
    backend.plan, backend.slow = ["讲"] * 60, 0.3
    slow = await setup.talk(url, quiet, seconds=60)
    assert slow["behind"] >= vot.TOO_FAR_BEHIND and "落后" in setup.verdict(slow)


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
