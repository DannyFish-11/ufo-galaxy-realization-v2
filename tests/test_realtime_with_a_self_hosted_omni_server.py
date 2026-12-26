"""和自建的全模态服务(vLLM-Omni 跑 MiniCPM-o)实时说话:它与 OpenAI 官方不同的三处。

* 不说清采样率它就当 16000 收 —— 我们传的是 24000,人声会慢一半、低沉;
* 画面随声音那条通道走,不收 ``input_image``;
* 不把人说的话写成文字发回来 —— 自己听写,不然这句话进不了共享的上下文。

服务端按它线上解帧的规则应答(不认的就报错),听写用替身。
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

pytest.importorskip("numpy")
websockets = pytest.importorskip("websockets")

import core.modality_bridge as mb  # noqa: E402
from core.voice_duplex_adapters import DuplexEventType, get_adapter  # noqa: E402
from core.voice_duplex_session import DuplexSession, DuplexSessionConfig  # noqa: E402

MIC = 16000


class OmniServer:
    def __init__(self):
        self.rate = 16000  # 它的默认值
        self.pcm = b""
        self.pictures = []

    async def __aenter__(self):
        self._srv = await websockets.serve(self._handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self._srv.sockets[0].getsockname()[1]}/v1/realtime"
        return self

    async def __aexit__(self, *_):
        self._srv.close()
        await self._srv.wait_closed()

    async def _handle(self, ws):
        self.ws = ws
        await self.send({"type": "session.created"})
        async for raw in ws:
            m = json.loads(raw)
            if m["type"] == "session.update":
                self.rate = m["session"].get("sample_rate_hz", self.rate)
                await self.send({"type": "session.updated"})
            elif m["type"] == "input_audio_buffer.append":
                self.pcm += base64.b64decode(m.get("audio", ""))
                self.pictures += m.get("video_frames", [])
            elif m["type"] == "conversation.item.create":
                if any(p.get("type") == "input_image" for p in m["item"].get("content", [])):
                    await self.send({"type": "error", "error": {"message": "input_image not supported"}})

    async def send(self, *msgs):
        for m in msgs:
            await self.ws.send(json.dumps(m))


@pytest.fixture
def asr(monkeypatch):
    heard = []

    def _transcribe(pcm16, rate):
        heard.append((pcm16, rate))
        return f"第{len(heard)}句"

    monkeypatch.setattr(mb, "transcribe_quickly", _transcribe)
    return heard


async def _open(srv):
    sess = DuplexSession(DuplexSessionConfig(url=srv.url, api_key="", sample_rate=MIC))
    assert await sess.connect()
    return sess


async def _words(sess, seconds=0.4):
    """这段时间里收到的「人说了什么」。"""
    out = []
    while True:
        ev = await sess.next_event(timeout=seconds)
        if ev is None:
            return out
        if ev.type is DuplexEventType.FINAL_TRANSCRIPT:
            out.append(ev.text)


STARTED = {"type": "input_audio_buffer.speech_started"}
STOPPED = {"type": "input_audio_buffer.speech_stopped"}


def _theirs(text):
    return {"type": "conversation.item.input_audio_transcription.completed", "transcript": text}


def test_the_voice_keeps_its_speed(asr):
    async def go():
        async with OmniServer() as srv:
            sess = await _open(srv)
            await sess.send_audio(b"\x00\x10" * MIC)  # 一秒
            await asyncio.sleep(0.1)
            assert len(srv.pcm) / 2 / srv.rate == pytest.approx(1.0, abs=0.02)
            await sess.close()

    asyncio.run(go())


def test_pictures_get_there(asr):
    async def go():
        async with OmniServer() as srv:
            sess = await _open(srv)
            assert sess.supports_video_uplink()
            assert await sess.send_video_frame(b"\xff\xd8jpeg")
            await asyncio.sleep(0.1)
            assert [base64.b64decode(p) for p in srv.pictures] == [b"\xff\xd8jpeg"]
            assert not sess.last_error
            await sess.close()

    asyncio.run(go())


def test_what_the_person_said_is_written_down_here(asr):
    async def go():
        async with OmniServer() as srv:
            sess = await _open(srv)
            await sess.send_audio(b"\x01\x00" * MIC * 2)  # 开口前的两秒
            await srv.send(STARTED)
            await asyncio.sleep(0.05)
            await sess.send_audio(b"\x02\x00" * MIC)
            await srv.send(STOPPED)
            assert await _words(sess) == ["第1句"]
            pcm, rate = asr[0]
            assert rate == MIC
            assert pcm.count(b"\x02\x00") == MIC  # 说的那一秒一个样本不少
            assert 0.7 < pcm.count(b"\x01\x00") / MIC < 0.9  # 往前只多取一小段
            await srv.send(STARTED, STOPPED)
            assert await _words(sess) == ["第2句"]
            await sess.close()

    asyncio.run(go())


def test_if_the_server_does_give_the_words_its_version_wins_and_nothing_doubles(asr):
    async def go():
        async with OmniServer() as srv:
            sess = await _open(srv)
            await sess.send_audio(b"\x01\x00" * MIC)
            await srv.send(STARTED, STOPPED)
            assert await _words(sess) == ["第1句"]
            await srv.send(
                {"type": "conversation.item.input_audio_transcription.delta", "delta": "你"}, _theirs("你好")
            )
            assert await _words(sess) == []  # 同一句,不给第二遍
            await srv.send(STARTED, STOPPED, _theirs("第二句"))
            assert await _words(sess) == ["第二句"]
            assert len(asr) == 1
            await sess.close()

    asyncio.run(go())


def test_no_words_when_the_recogniser_is_not_ready(monkeypatch):
    """引擎还在下载:这一句没有文字,而不是给一句空的(那等于说人没讲话,不打断)。"""
    monkeypatch.setattr(mb, "transcribe_quickly", lambda *a: None)

    async def go():
        async with OmniServer() as srv:
            sess = await _open(srv)
            await sess.send_audio(b"\x01\x00" * MIC)
            await srv.send(STARTED, STOPPED)
            assert await _words(sess) == []
            await sess.close()

    asyncio.run(go())


def test_the_official_cloud_is_untouched():
    a = get_adapter("openai_realtime")
    s = a.session_update(DuplexSessionConfig(url="wss://api.openai.com/v1/realtime", api_key="k"))["session"]
    assert a.transcribes_user and "sample_rate_hz" not in s
    assert a.video_frame(b"x")["item"]["content"][0]["type"] == "input_image"
