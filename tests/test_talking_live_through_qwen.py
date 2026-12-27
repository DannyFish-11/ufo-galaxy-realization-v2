"""用阿里 Qwen-Omni 实时说话:真 WebSocket,服务端照它线上的规矩应答 —— 不收的就报错断开。

规矩取自阿里自己的 dashscope SDK 2.1.8:地址里要带型号、声音格式嵌在 ``audio`` 里、收 16 kHz 发 24 kHz、
对话里只能插工具结果(没有文字消息)、画面要先有过声音且只收小于 256 KB 的 JPEG。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json

import pytest

websockets = pytest.importorskip("websockets")
Image = pytest.importorskip("PIL.Image")

import core.voice_duplex_session as vds  # noqa: E402
from core.voice_duplex_adapters import DuplexEventType  # noqa: E402
from core.voice_duplex_session import DuplexSessionConfig, open_realtime  # noqa: E402

KEYS = ("OPENAI_API_KEY", "QWEN_API_KEY", "DASHSCOPE_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "STEP_API_KEY")
TOOL = {"name": "agent_do", "description": "交出去做", "parameters": {"type": "object", "properties": {}}}


class Qwen:
    def __init__(self):
        self.got, self.pcm, self.pictures, self.path, self.auth = [], b"", [], "", ""

    async def __aenter__(self):
        self._srv = await websockets.serve(self._handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self._srv.sockets[0].getsockname()[1]}/api-ws/v1/realtime"
        return self

    async def __aexit__(self, *_):
        self._srv.close()
        await self._srv.wait_closed()

    async def _handle(self, ws):
        self.ws = ws
        self.path = ws.request.path
        self.auth = ws.request.headers.get("Authorization", "")
        await self.say({"type": "session.created"})
        async for raw in ws:
            m = json.loads(raw)
            self.got.append(m)
            wrong = self._wrong(m)
            if wrong:
                await self.say({"type": "error", "error": {"message": wrong}})
            elif m["type"] == "session.update":
                await self.say({"type": "session.updated"})

    def _wrong(self, m):
        kind = m["type"]
        if kind == "session.update":
            s = m["session"]
            if s["audio"]["input"]["format"] != {"type": "pcm", "sample_rate": 16000}:
                return "input format"
            if s["audio"]["output"]["format"] != {"type": "pcm", "sample_rate": 24000} or "voice" in s:
                return "output format"
            if any(set(t) != {"type", "function"} for t in s.get("tools", [])):
                return "tools"
        elif kind == "input_audio_buffer.append":
            self.pcm += base64.b64decode(m["audio"])
        elif kind == "input_image_buffer.append":
            if not self.pcm:
                return "image before audio"
            if len(m["image"]) > 256 * 1024 or base64.b64decode(m["image"])[:2] != b"\xff\xd8":
                return "image"
            self.pictures.append(m["image"])
        elif kind == "conversation.item.create":
            if m["item"]["type"] != "function_call_output":
                return "only function_call_output"
        elif kind not in ("response.create", "response.cancel"):
            return f"unknown {kind}"
        return ""

    async def say(self, *msgs):
        for m in msgs:
            await self.ws.send(json.dumps(m))

    def of(self, kind):
        return [m for m in self.got if m["type"] == kind]


@pytest.fixture
def only_qwen(monkeypatch):
    for k in KEYS + (
        "GALAXY_REALTIME_PROVIDER",
        "GALAXY_REALTIME_API_KEY",
        "GALAXY_REALTIME_URL",
        "GALAXY_REALTIME_MODEL",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(vds, "_native_audio_on", lambda: False)
    for layer in ("_from_panel", "_from_vault"):  # 只看这里给的
        monkeypatch.setattr(f"core.secret_resolution.{layer}", lambda _k: "")
    monkeypatch.setenv("QWEN_API_KEY", "sk-test")


def _aim(monkeypatch, provider, url):
    old = vds._CLOUDS[provider]
    cloud = vds._Cloud(old.registry, old.keys, old.voice, url)
    monkeypatch.setattr(vds, "_CLOUDS", {**vds._CLOUDS, provider: cloud})


def _prepare(cfg):
    cfg.instructions, cfg.tools = "你是 Galaxy", [TOOL]


async def _events(sess, n, timeout=2.0):
    out = []
    while len(out) < n:
        ev = await sess.next_event(timeout=timeout)
        assert ev is not None, [e.type for e in out]
        if ev.type is not DuplexEventType.SESSION_OPEN:
            out.append(ev)
    return out


async def test_the_key_already_in_the_panel_is_enough(only_qwen, monkeypatch):
    async with Qwen() as srv:
        _aim(monkeypatch, "qwen_realtime", srv.url + "?model={model}")
        sess = await open_realtime(_prepare)
        assert sess is not None and sess.config.provider == "qwen_realtime"
        await sess.send_audio(b"\x00\x10" * 1600)
        await asyncio.sleep(0.1)
        assert "model=qwen3.8-omni-flash-realtime" in srv.path and srv.auth == "Bearer sk-test"
        assert len(srv.pcm) == 3200 and sess.output_rate == 24000
        assert not sess.last_error
        await sess.close()


async def test_it_sees_big_pictures_once_there_has_been_sound(only_qwen, monkeypatch):
    noise = Image.effect_noise((1280, 800), 90).convert("RGB")
    png = io.BytesIO()
    noise.save(png, "PNG")
    async with Qwen() as srv:
        _aim(monkeypatch, "qwen_realtime", srv.url + "?model={model}")
        sess = await open_realtime(_prepare)
        assert not await sess.send_video_frame(png.getvalue(), "image/png")  # 还没有过声音
        await sess.send_audio(b"\0" * 640)
        assert await sess.send_video_frame(png.getvalue(), "image/png")
        await asyncio.sleep(0.2)
        assert len(srv.pictures) == 1 and not sess.last_error
        await sess.close()


async def test_it_talks_uses_tools_and_is_told_things(only_qwen, monkeypatch):
    async with Qwen() as srv:
        _aim(monkeypatch, "qwen_realtime", srv.url + "?model={model}")
        sess = await open_realtime(_prepare)
        await asyncio.sleep(0.05)
        await srv.say(
            {"type": "conversation.item.input_audio_transcription.completed", "transcript": "帮我查天气"},
            {"type": "response.audio_transcript.delta", "delta": "好的"},
            {"type": "response.audio.delta", "delta": "AAAA"},
            {
                "type": "response.output_item.added",
                "item": {"type": "function_call", "call_id": "c1", "name": "agent_do"},
            },
            {"type": "response.function_call_arguments.done", "call_id": "c1", "arguments": '{"what": "查天气"}'},
        )
        heard, text, sound, call = await _events(sess, 4)
        assert (heard.text, text.text, sound.audio_b64) == ("帮我查天气", "好的", "AAAA")
        assert (call.tool_name, call.tool_args) == ("agent_do", {"what": "查天气"})
        assert await sess.send_tool_result("c1", "agent_do", {"ok": True})
        assert await sess.send_note("【回报】明天晴")
        await asyncio.sleep(0.1)
        told = srv.of("response.create")[-1]["response"]["instructions"]
        assert "你是 Galaxy" in told and "明天晴" in told  # 这一次的说明会顶掉会话的:两样都要在
        assert not sess.last_error
        await sess.close()


async def test_when_the_first_one_cannot_be_reached_the_next_one_answers(only_qwen, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    async with Qwen() as srv:
        _aim(monkeypatch, "openai_realtime", "ws://127.0.0.1:9/{model}")
        _aim(monkeypatch, "qwen_realtime", srv.url + "?model={model}")
        sess = await open_realtime(_prepare)
        assert sess is not None and sess.config.provider == "qwen_realtime"
        await sess.close()
        monkeypatch.setenv("GALAXY_REALTIME_PROVIDER", "openai_realtime")  # 指定了就不换
        assert await open_realtime(_prepare) is None


def test_an_address_of_ones_own_gets_the_model(only_qwen, monkeypatch):
    monkeypatch.setenv("GALAXY_REALTIME_PROVIDER", "qwen_realtime")
    monkeypatch.setenv("GALAXY_REALTIME_URL", "wss://w1.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime")
    assert DuplexSessionConfig.from_env().url.endswith("/realtime?model=qwen3.8-omni-flash-realtime")


def test_nothing_starts_without_a_key(only_qwen, monkeypatch):
    monkeypatch.delenv("QWEN_API_KEY")
    from core.voice_duplex_capability import duplex_capability

    assert not duplex_capability().available
