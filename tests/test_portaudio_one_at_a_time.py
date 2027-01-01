"""PortAudio 不许两条线程同时进:开麦克风和开回录以前就是同时的,撞上了整个后端没有异常就没了。"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types

import pytest


class _Inside:
    """假的 sounddevice:进来时别人还在里面,就记一笔。"""

    def __init__(self):
        self.now, self.together, self.calls = 0, 0, 0
        self._lock = threading.Lock()

    def visit(self, *_a, **_k):
        with self._lock:
            self.now += 1
            self.calls += 1
            self.together = max(self.together, self.now)
        time.sleep(0.02)
        with self._lock:
            self.now -= 1


@pytest.fixture
def inside(monkeypatch):
    seen = _Inside()
    device = {"name": "x.monitor", "max_input_channels": 1, "hostapi": 0, "default_samplerate": 16000}

    class Stream:
        def __init__(self, **_k):
            seen.visit()

        start = stop = close = seen.visit

        def __enter__(self):
            seen.visit()
            return self

        def __exit__(self, *_a):
            seen.visit()

    def table(rows):
        def ask(*_a, **_k):
            seen.visit()
            return rows

        return ask

    sd = types.SimpleNamespace(
        InputStream=Stream,
        OutputStream=Stream,
        check_input_settings=seen.visit,
        query_devices=table([device]),
        query_hostapis=table([{"name": "ALSA"}]),
        default=types.SimpleNamespace(device=(0, 0)),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    return seen


def test_the_microphone_the_loopback_and_the_speaker_take_turns(inside, monkeypatch):
    from core.multimodal import audio_ingest, system_audio_capture_service
    from core.voice_duplex_player import PcmPlayer

    monkeypatch.setattr(audio_ingest, "_SOUNDDEVICE_AVAILABLE", True)
    monkeypatch.setattr(system_audio_capture_service, "_svc", None)
    monkeypatch.setattr(system_audio_capture_service, "enabled", lambda: True)

    async def run():
        mic = audio_ingest.AudioIngestPipeline()
        speaker = PcmPlayer()
        listening = asyncio.create_task(mic.run())
        for _ in range(3):
            await asyncio.to_thread(speaker.start)
            await asyncio.to_thread(speaker.stop)
        await asyncio.sleep(0.3)
        mic.stop()
        await listening
        svc = system_audio_capture_service.get_system_audio_capture()
        assert svc.running, "回录要真的开过,不然这条什么也没测到"
        await svc.stop()

    asyncio.run(run())
    assert inside.calls > 10
    assert inside.together == 1, "有两条线程同时在 PortAudio 里"
