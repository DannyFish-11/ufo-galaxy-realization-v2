"""一场实时对话听起来对不对:真 WebSocket、真的按时间放音,服务端按线上的先后和快慢回话。

线上与直觉不同的三件事,这里都照着来:

* 模型生成得比说得快 —— 几秒的回答一下子全到;
* 人那句话的**文字**,比模型对它的回答到得还晚;
* 收 24 kHz,而麦克风采 16 kHz。
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time
import types

import pytest

np = pytest.importorskip("numpy")
websockets = pytest.importorskip("websockets")

import core.lumiv_websocket_bridge as bridge_mod  # noqa: E402
import core.voice_duplex_dialog as dialog_mod  # noqa: E402
from core.voice_duplex_dialog import DuplexDialog  # noqa: E402
from core.voice_duplex_session import DuplexSession, DuplexSessionConfig  # noqa: E402

RATE = 24000
SPEED = 4  # 喇叭放得比真的快几倍,测试不用等


@pytest.fixture
def speaker(monkeypatch):
    """按墙钟取样本的喇叭。"""
    streams = []

    class OutputStream:
        def __init__(self, samplerate, channels, dtype, callback):
            self.rate, self.cb, self.heard, self.on = samplerate, callback, [], False
            streams.append(self)

        def start(self):
            self.on = True
            threading.Thread(target=self._run, daemon=True).start()

        def _run(self):
            n, t0, done = self.rate // 50, time.monotonic(), 0
            while self.on:
                out = np.zeros((n, 1), dtype=np.float32)
                self.cb(out, n, None, None)
                self.heard.append(out[:, 0].copy())
                done += 1
                time.sleep(max(0.0, t0 + done * 0.02 / SPEED - time.monotonic()))

        def stop(self):
            self.on = False

        def close(self):
            self.on = False

        def loud(self, level):
            """听到的、响度约为 ``level`` 的样本数。"""
            x = np.concatenate(self.heard) if self.heard else np.zeros(0)
            return int(np.sum(np.abs(x - level) < 0.01))

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(OutputStream=OutputStream))
    return streams


class Server:
    """说正式版 OpenAI Realtime 的服务端。"""

    def __init__(self):
        self.got, self.conns = [], []
        self.refuse = None

    async def __aenter__(self):
        self._srv = await websockets.serve(self._handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self._srv.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_):
        self._srv.close()
        await self._srv.wait_closed()

    async def _handle(self, ws):
        self.conns.append(ws)
        await ws.send(json.dumps({"type": "session.created"}))
        async for raw in ws:
            msg = json.loads(raw)
            self.got.append(msg)
            if msg["type"] == "session.update":
                if self.refuse:
                    await ws.send(json.dumps({"type": "error", "error": {"message": self.refuse}}))
                    await ws.close()
                    return
                await ws.send(json.dumps({"type": "session.updated"}))
            elif msg["type"] == "response.cancel":
                await ws.send(json.dumps({"type": "response.done"}))

    async def say(self, *frames):
        for f in frames:
            await self.conns[-1].send(json.dumps(f))

    async def answer(self, words, *, level, seconds_each=0.5, done=True):
        """一段回答:每个词半秒,一下子全发出去。"""
        await self.say({"type": "response.created"})
        pcm = (np.full(int(RATE * seconds_each), level) * 32767).astype("<i2").tobytes()
        for w in words:
            await self.say(
                {"type": "response.output_audio_transcript.delta", "delta": w},
                {"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode()},
            )
        if done:
            await self.say({"type": "response.done"})

    def types(self):
        return [m["type"] for m in self.got]


class Memory:
    """对话记录的位置(DuplexPresenceBridge 的替身)。"""

    def __init__(self):
        self.turns, self._now = [], ""

    async def open(self):
        pass

    async def close(self):
        pass

    async def note_user_turn(self, text):
        self.turns.append(("user", text))

    def note_assistant_delta(self, text):
        self._now += text

    async def note_assistant_done(self):
        if self._now:
            self.turns.append(("ai", self._now))
        self._now = ""


@pytest.fixture
def panel(monkeypatch):
    """面板上一条一条的话:流式的几截并成一条,收尾帧合上。"""
    rows = []

    def emit(role, text, **kw):
        if role == "ai" and rows and rows[-1][0] == "ai" and not rows[-1][2]:
            rows[-1] = ("ai", rows[-1][1] + text, kw["final"])
        elif text:
            rows.append((role, text, kw["final"]))

    monkeypatch.setattr(bridge_mod, "emit_conversation", emit)
    return rows


async def until(cond, timeout=8.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "等不到"
        await asyncio.sleep(0.01)


async def connect(server, handle=""):
    s = DuplexSession(DuplexSessionConfig(url=server.url, api_key="k", self_hosted=False, resume_handle=handle))
    return s if await s.connect() else None


@pytest.fixture
async def talk(speaker, panel):
    async with Server() as server:
        ended = []
        memory = Memory()

        async def reopen(old):
            return await connect(server, old.adapter.resume_handle)

        d = DuplexDialog(await connect(server), reopen=reopen, on_end=ended.append, bridge=memory)
        await d.start()
        d.test = types.SimpleNamespace(server=server, ended=ended, memory=memory, panel=panel, out=speaker[-1])
        yield d
        await d.close()


async def test_a_long_answer_is_spoken_in_full_and_at_the_right_pitch(talk):
    t = talk.test
    assert t.out.rate == RATE, "按麦克风的 16k 放 24k 的声音 = 又慢又低沉"
    await t.server.answer("一二三四五六七八", level=0.5)
    await until(lambda: t.memory.turns)
    assert t.out.loud(0.5) == RATE * 4, "一个样本都不能少"
    assert t.memory.turns == [("ai", "一二三四五六七八")]


async def test_words_appear_as_they_are_spoken(talk):
    t = talk.test
    await t.server.answer("一二三四五六七八", level=0.5)
    await until(lambda: t.panel)
    seen = []
    while not t.memory.turns:
        seen.append((t.out.loud(0.5) / RATE / 0.5, len(t.panel[-1][1])))
        await asyncio.sleep(0.02)
    assert max(abs(heard - shown) for heard, shown in seen) <= 1.5, "字和声音差了一个多词"


async def test_the_microphone_reaches_the_model_at_its_own_rate(talk):
    t = talk.test
    x = np.sin(2 * np.pi * 440 * np.arange(16000) / 16000) * 0.5
    for i in range(0, 16000, 1600):
        await talk.send_audio((x[i : i + 1600] * 32767).astype("<i2").tobytes())
    await until(lambda: t.server.types().count("input_audio_buffer.append") == 10)
    y = np.frombuffer(b"".join(base64.b64decode(m["audio"]) for m in t.server.got if "audio" in m), dtype="<i2") / 32767
    assert abs(y.size - RATE) < 10, "一秒还是一秒"
    peak = np.argmax(np.abs(np.fft.rfft(y))) * RATE / y.size
    assert abs(peak - 440) < 2, "音高不变"
    ideal = np.sin(2 * np.pi * 440 * (np.arange(y.size) - 0) / RATE) * 0.5
    assert min(np.abs(y[50:-50] - np.roll(ideal, k)[50:-50]).max() for k in range(-3, 4)) < 0.1, "块与块之间没有接缝"


async def test_the_answer_is_not_cut_by_the_question_it_answers(talk):
    """人那句话的文字在回答开始之后才到:它不是对这段回答的打断。"""
    t = talk.test
    await t.server.say({"type": "input_audio_buffer.speech_started"}, {"type": "input_audio_buffer.speech_stopped"})
    await t.server.answer("今天多云", level=0.5, done=False)
    await asyncio.sleep(0.1)
    await t.server.say(
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": "今天天气怎么样"},
        {"type": "response.done"},
    )
    await until(lambda: len(t.memory.turns) == 2)
    assert "response.cancel" not in t.server.types(), "取消的是对这句话的回答"
    assert t.out.loud(0.5) > RATE * 1.8
    assert [r[:2] for r in t.panel] == [("user", "今天天气怎么样"), ("ai", "今天多云")], "先问后答"


async def test_cutting_in_stops_the_old_answer_and_only_that(talk):
    t = talk.test
    await t.server.answer("一二三四五六七八", level=0.5)
    await until(lambda: t.panel and len(t.panel[-1][1]) >= 2)
    await t.server.say({"type": "input_audio_buffer.speech_started"}, {"type": "input_audio_buffer.speech_stopped"})
    await t.server.answer("好的", level=0.25)
    await t.server.say(
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": "不是这个我要另一个"}
    )
    await until(lambda: len(t.memory.turns) == 3)
    old, asked, new = t.memory.turns
    assert asked == ("user", "不是这个我要另一个") and new == ("ai", "好的")
    assert "一二" in old[1] and len(old[1]) <= 5, "没说出口的不算它说过"
    assert t.out.loud(0.25) >= RATE * 0.9, "新的回答完整说完"
    assert [r[:2] for r in t.panel] == [old, asked, new]


async def test_a_nod_does_not_stop_it(talk):
    t = talk.test
    await t.server.answer("一二三四五六", level=0.5)
    await until(lambda: t.panel)
    await t.server.say(
        {"type": "input_audio_buffer.speech_started"},
        {"type": "input_audio_buffer.speech_stopped"},
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": "嗯"},
    )
    await until(lambda: t.memory.turns)
    assert t.memory.turns == [("ai", "一二三四五六")]


async def test_a_yes_to_its_question_is_an_answer_not_a_nod(talk):
    """它没在说话时的「嗯」是正经回答,要进对话。"""
    t = talk.test
    await t.server.say(
        {"type": "input_audio_buffer.speech_started"},
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": "嗯"},
    )
    await until(lambda: t.memory.turns)
    assert t.memory.turns == [("user", "嗯")]


async def test_a_dropped_connection_comes_back(talk, monkeypatch):
    monkeypatch.setattr(dialog_mod, "_RETRY_S", (0.05, 0.05))
    t = talk.test
    await t.server.conns[0].close()
    await until(lambda: len(t.server.conns) == 2 and talk.session.connected)
    assert await talk.send_audio(b"\x00\x01" * 100)
    await t.server.answer("在", level=0.5)
    await until(lambda: t.memory.turns)
    assert not t.ended


async def test_when_it_cannot_come_back_someone_else_takes_over(talk, monkeypatch):
    """接不回去要说出来(由 VoiceLoop 换成回合制),不能就这么不理人了。"""
    monkeypatch.setattr(dialog_mod, "_RETRY_S", (0.01, 0.01))
    talk.test.server.refuse = "insufficient_quota"
    await talk.test.server.conns[0].close()
    await until(lambda: talk.test.ended)
    assert talk.test.ended == [False]


async def test_a_refused_session_is_not_a_started_one():
    """连上了、然后被告知不能用(协议过期、没额度):不算启动成功,回合制才有机会接手。"""
    async with Server() as server:
        server.refuse = "beta_api_shape_disabled"
        assert await connect(server) is None


async def test_the_voice_loop_goes_back_to_listening_turn_by_turn(monkeypatch):
    from core.voice_loop import VoiceLoop

    loop, calls = VoiceLoop(object(), speak_responses=False), []

    async def turn_based():
        calls.append("turn_based")

    monkeypatch.setattr(loop, "_start_turn_based", turn_based)
    loop._duplex_ended(False)
    await loop._ending
    assert calls == ["turn_based"]
    loop._duplex_ended(True)
    await loop._ending
    assert calls == ["turn_based"], "被中心叫停就是停,不换个方式接着听"


async def _a_loop(monkeypatch, *, duplex_works=True):
    """真的 VoiceLoop,只把「起一问一答」「接实时」换成记账;``url`` 是现在该用的实时地址(空 = 没有)。"""
    import core.voice_duplex_session as session_mod
    from core.voice_loop import VoiceLoop

    t = types.SimpleNamespace(url="", calls=[], loop=VoiceLoop(object(), speak_responses=False))

    class _Mic:
        async def stop(self):
            t.calls.append("mic off")

    async def _turn_based():
        t.calls.append("turn_based")
        t.loop.capture, t.loop._running = _Mic(), True

    async def _duplex(*_):
        t.calls.append("realtime")
        if not duplex_works:
            return False

        async def _close():
            t.calls.append("hang up")

        t.loop._duplex = types.SimpleNamespace(
            session=types.SimpleNamespace(config=types.SimpleNamespace(url=t.url)), close=_close
        )
        t.loop.capture, t.loop._running = _Mic(), True
        return True

    monkeypatch.setattr(t.loop, "_start_turn_based", _turn_based)
    monkeypatch.setattr(t.loop, "_try_start_duplex", _duplex)
    monkeypatch.setattr(session_mod, "duplex_enabled", lambda: bool(t.url))
    monkeypatch.setattr(session_mod.DuplexSessionConfig, "from_env", lambda: types.SimpleNamespace(url=t.url))
    t.loop._home = asyncio.get_running_loop()
    await _turn_based()
    t.calls.clear()
    return t


async def test_it_moves_to_realtime_when_the_omni_server_shows_up_and_back_when_it_leaves(monkeypatch):
    """全模态服务起来得晚、用着用着没了、换档:语音跟着换,不用重启。先接通新的再放下旧的。"""
    t = await _a_loop(monkeypatch)
    t.url = "ws://127.0.0.1:1"
    await asyncio.to_thread(t.loop._omni_changed)  # 真实情况是后台线程来报的
    await until(lambda: t.calls == ["realtime", "mic off"])
    await t.loop._rechoose()
    assert t.calls == ["realtime", "mic off"], "没变就别折腾"
    t.url = ""
    await t.loop._rechoose()
    assert t.calls[2:] == ["mic off", "hang up", "turn_based"]


async def test_a_server_without_realtime_leaves_the_working_way_alone(monkeypatch):
    t = await _a_loop(monkeypatch, duplex_works=False)
    t.url = "ws://127.0.0.1:1"
    await t.loop._rechoose()
    assert t.calls == ["realtime"] and t.loop._running


async def test_after_falling_back_it_tries_realtime_again_later(monkeypatch):
    import core.voice_loop as voice_loop

    monkeypatch.setattr(voice_loop, "_BACK_TO_REALTIME_S", (0.01, 0.01, 0.01))
    t = await _a_loop(monkeypatch)
    t.url = "wss://example.invalid"
    t.loop._duplex_ended(False)
    await until(lambda: "realtime" in t.calls)
    assert t.calls.index("turn_based") < t.calls.index("realtime"), "先保证有人在听"


async def test_it_sees_the_screen_while_being_talked_to(talk):
    from core.perception.desktop_perception_store import get_desktop_perception_store

    t, store = talk.test, get_desktop_perception_store()
    shots = lambda: [m for m in t.server.got if m["type"] == "conversation.item.create"]  # noqa: E731
    picture = base64.b64encode(b"\xff\xd8 screen one").decode()
    store.resume()
    try:
        store.update_frame(picture, mime="image/jpeg", source="screen")
        await asyncio.sleep(0.1)
        assert not shots(), "没人说话时不发:每张图都算钱"
        await t.server.say({"type": "input_audio_buffer.speech_started"})
        await until(shots)
        (part,) = shots()[0]["item"]["content"]
        assert part == {"type": "input_image", "image_url": f"data:image/jpeg;base64,{picture}"}
        assert await talk.look() == 0, "没变就不再发"
        store.pause()
        assert await talk.look() == 0, "按了隐私暂停就什么都看不到"
    finally:
        store.resume()


async def test_it_looks_like_it_is_speaking_exactly_while_the_speaker_sounds(talk, monkeypatch):
    """岛上的声波、桌宠和第三态跟着喇叭:一段回答只张一次嘴,被打断就闭上。"""
    seen = []
    monkeypatch.setattr(bridge_mod, "set_ai_speaking", lambda on: seen.append((on, talk.player.speaking)))
    t = talk.test
    await t.server.answer("一二三四", level=0.5)
    await until(lambda: len(seen) == 2)
    assert seen == [(True, True), (False, False)]

    await t.server.answer("甲乙丙丁戊己庚辛壬癸" * 3, level=0.5)
    await until(lambda: len(seen) == 3)
    await talk.stop_speaking()
    asked = time.monotonic()
    await until(lambda: len(seen) == 4)
    assert seen[3] == (False, False) and time.monotonic() - asked < 1.0


async def test_talking_on_and_on_stops_it_without_waiting_for_the_end(talk):
    """插话说个不停:一秒就闭嘴,不等人说完、更不等文字。"""
    t = talk.test
    await t.server.answer("甲乙丙丁戊己庚辛壬癸" * 3, level=0.5)
    await until(lambda: t.out.loud(0.5) > RATE)
    await t.server.say({"type": "input_audio_buffer.speech_started"})
    await until(lambda: not talk.player.speaking, timeout=2.0)


async def test_a_moving_clock_is_not_a_new_picture():
    Image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw

    def jpeg(*boxes):
        import io

        img, out = Image.new("RGB", (1920, 1080), "white"), io.BytesIO()
        for box in boxes:
            ImageDraw.Draw(img).rectangle(box, fill="black")
        img.save(out, "JPEG")
        return dialog_mod._tiny(base64.b64encode(out.getvalue()).decode())

    same = dialog_mod._same_picture
    assert not same(None, jpeg())
    assert same(jpeg(), jpeg((900, 4, 960, 24))), "岛上的声波在动"
    assert not same(jpeg(), jpeg((300, 300, 800, 600))), "弹出一个窗口"
