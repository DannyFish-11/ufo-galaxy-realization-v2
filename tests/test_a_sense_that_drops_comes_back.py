"""听着听着麦克风断了(拔掉、被占走):自己接回来,来源登记表照实写谁在送东西、主来源换到还在送的那一路。

画面那几路在浏览器里接回来,见 ``electron/renderer/browser-tests/perception.test.js``。
"""

from __future__ import annotations

import asyncio
import types

import numpy as np
import pytest

from core.multimodal import audio_ingest, ingest_runtime, portaudio


class _Sd:
    """会被拔掉的麦克风:``plugged`` 为假时打不开,开着的那条流也不再来声音。"""

    def __init__(self):
        self.plugged, self.opened, self.recounted = True, 0, 0
        self.default = types.SimpleNamespace(device=(0, 0))

    def check_input_settings(self, **_k):
        if not self.plugged:
            raise OSError("no device")

    def query_devices(self):
        return [{"name": "mic", "max_input_channels": 1}] if self.plugged else []

    def query_hostapis(self):
        return []

    def _terminate(self):
        self.recounted += 1

    def _initialize(self):
        pass

    def InputStream(self, *, callback, blocksize, **_k):  # noqa: N802
        if not self.plugged:
            raise OSError("no device")
        sd, self.opened = self, self.opened + 1

        class Stream:
            closed = False

            async def _play(self):
                while not self.closed:
                    if sd.plugged:
                        callback(np.zeros((blocksize, 1), dtype="float32"), blocksize, None, None)
                    await asyncio.sleep(0.02)

            def __enter__(self):
                self.task = asyncio.run_coroutine_threadsafe(self._play(), loop)
                return self

            def __exit__(self, *_a):
                self.closed = True

        return Stream()


loop: asyncio.AbstractEventLoop


@pytest.fixture
def mic(monkeypatch):
    import sys

    sd = _Sd()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr(audio_ingest, "_SOUNDDEVICE_AVAILABLE", True)
    monkeypatch.setattr(audio_ingest, "LOST_AFTER_S", 0.3)
    monkeypatch.setattr("core.multimodal.system_audio_capture_service.ensure_started", lambda *_a: None)
    monkeypatch.setattr(portaudio, "_streams", type(portaudio._streams)())
    audio_ingest.reset_shared_audio_pipeline()
    yield sd
    audio_ingest.reset_shared_audio_pipeline()


async def _until(what, seconds=15.0):
    for _ in range(int(seconds / 0.05)):
        if what():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("等不到")


def test_an_unplugged_microphone_is_picked_up_again(mic, monkeypatch):
    from core.desktop_presence_runtime import get_desktop_presence_runtime
    from core.multimodal.perception_source_registry import PerceptionSourceRegistry

    runtime = get_desktop_presence_runtime()
    registry = PerceptionSourceRegistry()
    monkeypatch.setattr(runtime, "_source_registry", registry)
    ingest_runtime._register_ingest_sources(audio_available=True, registry=registry)
    shell = {"audio_b64": "x", "screen_b64": "y"}  # 桌面外壳那边一直在送声音和屏幕

    async def go():
        global loop
        loop = asyncio.get_running_loop()
        pipeline = audio_ingest.get_shared_audio_pipeline()
        listening = asyncio.create_task(pipeline.run())
        await _until(lambda: pipeline.delivering)
        seen = ingest_runtime._note_what_arrives(shell, {})
        assert registry.primary_audio_id == ingest_runtime.MICROPHONE
        assert registry.primary_video_id == ingest_runtime.SCREEN, "没有摄像头时看屏幕"

        mic.plugged = False
        await _until(lambda: pipeline.lost)
        seen = ingest_runtime._note_what_arrives(shell, seen)
        assert registry.get(ingest_runtime.MICROPHONE).degradation_reasons == ["stopped delivering"]
        assert registry.primary_audio_id == ingest_runtime.SHELL_MICROPHONE, "换到还在送的那一路"

        mic.plugged = True
        await _until(lambda: pipeline.delivering)
        assert mic.opened >= 2 and mic.recounted >= 1, "后来插上的设备要重新数一遍才看得见"
        seen = ingest_runtime._note_what_arrives(shell, seen)
        back = registry.get(ingest_runtime.MICROPHONE)
        assert back.is_active and not back.degradation_reasons

        pipeline.stop()
        await asyncio.wait_for(listening, 5)
        ingest_runtime._note_what_arrives(shell, seen)
        assert not back.is_active and not back.degradation_reasons, "人关掉的不算坏"

    asyncio.run(go())


def test_stopping_while_it_is_gone_really_stops(mic):
    async def go():
        global loop
        loop = asyncio.get_running_loop()
        pipeline = audio_ingest.AudioIngestPipeline()
        listening = asyncio.create_task(pipeline.run())
        await _until(lambda: pipeline.delivering)
        mic.plugged = False
        await _until(lambda: pipeline.lost)
        pipeline.stop()
        await asyncio.wait_for(listening, 5)
        assert not pipeline.lost and not pipeline.delivering

    asyncio.run(go())


def test_devices_are_not_recounted_while_something_else_is_using_one(monkeypatch):
    monkeypatch.setattr(portaudio, "_streams", type(portaudio._streams)())
    playing = portaudio.opened(type("Stream", (), {"closed": False})())
    sd = _Sd()
    assert portaudio.look_again(sd) is False and sd.recounted == 0, "重数会把正在放的声音掐断"
    playing.closed = True
    assert portaudio.look_again(sd) is True and sd.recounted == 1


def test_pausing_perception_is_not_a_failure(monkeypatch, mic):
    from core.desktop_presence_runtime import get_desktop_presence_runtime
    from core.multimodal.perception_source_registry import PerceptionSourceRegistry

    registry = PerceptionSourceRegistry()
    monkeypatch.setattr(get_desktop_presence_runtime(), "_source_registry", registry)
    ingest_runtime._register_ingest_sources(audio_available=True, registry=registry)
    seen = ingest_runtime._note_what_arrives({"screen_b64": "y"}, {})
    ingest_runtime._note_what_arrives({"privacy_paused": True}, seen)
    screen = registry.get(ingest_runtime.SCREEN)
    assert not screen.is_active and not screen.degradation_reasons


def test_a_sense_nobody_opened_is_not_a_broken_one():
    """登记了却没开过的(没开摄像头、没共享屏幕)不算断了的画面;真断了的才算。"""
    from core.multimodal.perception_source_registry import PerceptionSourceRegistry
    from core.realtime_streaming_backbone import build_realtime_stream_runtime_status

    registry = PerceptionSourceRegistry()
    ingest_runtime._register_ingest_sources(audio_available=False, registry=registry)

    def state():
        return build_realtime_stream_runtime_status(source_registry_snapshot=registry.snapshot())["stream_state"]

    assert state() == "discrete_fallback"
    registry.mark_active(ingest_runtime.SCREEN)
    assert state() in ("active", "degraded")
    registry.mark_inactive(ingest_runtime.SCREEN, "stopped delivering")
    assert state() == "unavailable"


def test_a_picture_he_sends_is_looked_at_even_when_the_live_screen_broke():
    from core.openclawd import OpenClawd

    broken = {"stream_state": "unavailable", "stream_fallback_required": True}
    sent = {"requires_native_multimodal": True, "has_request_multimodal": True, "active_modalities": ["image"]}
    brain = OpenClawd.__new__(OpenClawd)
    brain._get_router = lambda: None
    with_picture = brain._select_multimodal_route(canonical_perception=sent, stream_runtime_status=broken)
    only_words = brain._select_multimodal_route(canonical_perception={}, stream_runtime_status=broken)
    assert with_picture["route_type"] != "text_only", with_picture
    assert only_words["route_type"] == "text_only"
