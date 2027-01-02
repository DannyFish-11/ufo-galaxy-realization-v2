"""按一下开始听、再按一下不听了;他看得出来它真的听见了。

所有者真机:麦克风像是开着,说了话没反应,面板上也看不出它到底听没听见。开没开只有一处记录(``GALAXY_VOICE``),
面板上的键、空格、设置页改的都是它,当场生效。
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

from core import voice_ears
from core.multimodal.audio_capture_service import AudioCaptureService
from core.multimodal.audio_features import AudioState
from core.multimodal.signal_quality import SignalQuality

RATE = 16000
BLOCK = np.full(RATE // 10, 0.05, dtype=np.float32)
QUIET = np.full(RATE // 10, 0.001, dtype=np.float32)


@pytest.fixture
def shown(monkeypatch):
    frames = []
    monkeypatch.setattr("core.lumiv_websocket_bridge.emit_frame", lambda kind, p: frames.append(p))
    monkeypatch.setattr(voice_ears, "_now", voice_ears._Hearing())
    monkeypatch.setattr(voice_ears, "_loop", None)
    monkeypatch.setattr(voice_ears, "starter", None)
    monkeypatch.setattr(voice_ears, "_turning", None)
    monkeypatch.setenv("GALAXY_VOICE", "true")
    return frames


def _phases(frames):
    return [f["phase"] for i, f in enumerate(frames) if not i or f["phase"] != frames[i - 1]["phase"]]


def _ready(monkeypatch, text="明天早上八点"):
    monkeypatch.setattr("core.modality_bridge.asr_state", lambda: "ready")
    monkeypatch.setattr("core.modality_bridge.transcribe_quickly", lambda *_: text)


def _talk(seconds, *, speaking=True, block=BLOCK):
    for _ in range(round(seconds * 10)):
        voice_ears.feed(block, RATE, speaking, float(np.abs(block).max()))


class _Loop:
    def __init__(self):
        self.running, self.asked = True, []

    async def listen(self, on):
        self.asked.append(on)


def test_the_words_come_out_while_he_is_still_talking(monkeypatch, shown):
    _ready(monkeypatch)

    async def go():
        voice_ears.opened(_Loop())
        _talk(0.5, speaking=False, block=QUIET)
        _talk(1.5)
        await asyncio.sleep(0.05)
        assert shown[-1]["phase"] == "hearing" and shown[-1]["words"] == "明天早上八点"
        assert shown[-1]["level"] >= 3
        _talk(0.6, speaking=False, block=QUIET)
        assert shown[-1]["phase"] == "writing"

    asyncio.run(go())
    assert _phases(shown) == ["opening", "quiet", "hearing", "writing"]


def test_its_own_voice_is_not_shown_as_his_words(monkeypatch, shown):
    _ready(monkeypatch)
    monkeypatch.setattr("core.voice_echo_guard.classify_asr_text", lambda _t: ("self_echo", 1.0, ""))

    async def go():
        voice_ears.opened(_Loop())
        _talk(1.5)
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert not any(f["words"] for f in shown)


def test_an_engine_that_is_not_in_use_is_not_loaded_just_for_this(monkeypatch, shown):
    monkeypatch.setattr("core.modality_bridge.asr_state", lambda: "cold")
    monkeypatch.setattr("core.modality_bridge.transcribe_quickly", lambda *_: pytest.fail("不该去听写"))

    async def go():
        voice_ears.opened(_Loop())
        _talk(2)
        await asyncio.sleep(0.02)

    asyncio.run(go())
    assert shown[-1]["phase"] == "hearing"


def test_open_but_not_a_sound_comes_in(monkeypatch, shown):
    async def go():
        voice_ears.opened(_Loop())
        _talk(3.5, speaking=False, block=BLOCK * 0)
        assert shown[-1]["phase"] != "dead"
        _talk(1, speaking=False, block=BLOCK * 0)
        assert shown[-1]["phase"] == "dead"
        _talk(0.2, speaking=False, block=QUIET)  # 静音键松开了
        assert shown[-1]["phase"] == "quiet"

    asyncio.run(go())


def test_the_key_acts_at_once_and_the_last_press_counts(monkeypatch, shown):
    loop = _Loop()

    async def go():
        voice_ears.opened(loop)
        monkeypatch.setenv("GALAXY_VOICE", "false")
        await voice_ears.follow_switch()
        assert shown[-1] == {"on": False, "phase": "off", "level": 0, "words": "", "why": ""}
        monkeypatch.setenv("GALAXY_VOICE", "true")
        await voice_ears.follow_switch()

    asyncio.run(go())
    assert loop.asked == [False, True]


def test_voice_that_was_off_at_startup_starts_now_or_says_why_not(monkeypatch, shown):
    async def no_mic():
        return False, "没有麦克风"

    monkeypatch.setattr(voice_ears, "starter", no_mic)
    asyncio.run(voice_ears.follow_switch())
    assert shown[0]["phase"] == "opening"
    assert shown[-1]["on"] is False and shown[-1]["why"] == "没有麦克风"


def test_switching_off_mid_sentence_still_hears_that_sentence_out(shown):
    got = []
    svc = AudioCaptureService()

    class _Asr:
        def transcribe(self, pcm, **_):
            return f"{len(pcm) / RATE:.0f} 秒的话"

    async def go():
        svc._loop = asyncio.get_running_loop()
        svc.add_whisper_callback(_Asr())
        svc.on_voice_input = got.append
        for _ in range(10):
            svc._on_audio_chunk(AudioState(samples=BLOCK, sample_rate=RATE, is_speaking=True), SignalQuality.ok())
        await svc.stop()
        svc.end_sentence()
        await asyncio.sleep(0.2)

    asyncio.run(go())
    assert len(got) == 1


def test_pause_sensing_also_closes_these_ears(monkeypatch, shown):
    """岛上写着「麦克风不再采」:那就真的不能再听、再回答。"""
    heard = []
    svc = AudioCaptureService()
    svc.add_asr_callback(lambda *_: heard.append(1))
    monkeypatch.setattr(voice_ears, "paused", lambda: True)
    svc._on_audio_chunk(AudioState(samples=BLOCK, sample_rate=RATE, is_speaking=True), SignalQuality.ok())
    assert not heard and shown[-1]["phase"] == "paused"


def test_a_closed_microphone_does_not_open_by_itself_when_the_conversation_is_rebuilt(monkeypatch, shown):
    from core.voice_loop import VoiceLoop

    class _Capture:
        is_available, started = True, 0

        async def start(self):
            self.started += 1

    capture = _Capture()
    loop = VoiceLoop(object())
    monkeypatch.setenv("GALAXY_VOICE", "false")
    asyncio.run(loop._open_ears(capture))
    assert capture.started == 0
    monkeypatch.setenv("GALAXY_VOICE", "true")
    asyncio.run(loop._open_ears(capture))
    assert capture.started == 1


def test_saving_the_setting_is_the_same_as_pressing_the_key(monkeypatch, tmp_path, shown):
    from core.routes import config as cfg

    called = []

    async def follow():
        called.append(voice_ears.wanted())

    monkeypatch.setattr(cfg, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(voice_ears, "follow_switch", follow)

    async def go():
        await cfg.update_config(cfg.ConfigUpdateRequest(config={"GALAXY_VOICE": "false"}))
        await asyncio.sleep(0)

    asyncio.run(go())
    assert called == [False]
    assert "GALAXY_VOICE=false" in (tmp_path / ".env").read_text(encoding="utf-8")
