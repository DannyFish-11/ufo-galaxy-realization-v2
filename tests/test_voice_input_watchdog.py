"""说了话没反应时,要说清断在哪一步 —— 控制台上看得见,面板上也写一句。

所有者真机:麦克风像是开着,对它说话没有反应,哪里都没有一句话说为什么。实时对话时这道诊断只写进日志文件;
而且只在开机后 20 秒看一次,那时人往往还没开口。
"""

from __future__ import annotations

import asyncio
import logging
import types

import numpy as np
import pytest

import core.multimodal.audio_capture_service as acs


@pytest.fixture
def told(monkeypatch):
    said = []
    monkeypatch.setattr("core.lumiv_websocket_bridge.emit_conversation", lambda role, text, **_: said.append(text))
    return said


def _watch(caplog, monkeypatch, *, seconds=0.06, **counters):
    """看一小会儿;返回 (控制台上看得见的, 全部)。"""
    monkeypatch.setenv("GALAXY_VOICE_DIAG_S", "0.01")
    svc = acs.AudioCaptureService()
    svc._pipeline = types.SimpleNamespace(device_name="USB 麦克风")
    values = {"_chunks_seen": 200, "_loudest": 0.01, **{f"_{k}": v for k, v in counters.items()}}
    for name, value in values.items():
        assert hasattr(svc, name), name
        setattr(svc, name, value)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(svc._voice_input_watchdog(), seconds)

    with caplog.at_level(logging.INFO, logger=acs.logger.name):
        asyncio.run(go()) if not svc.words_heard() else asyncio.run(svc._voice_input_watchdog())
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING], caplog.text


@pytest.mark.parametrize(
    "counters, says",
    [
        ({"chunks_seen": 0}, "麦克风没打开"),
        ({"loud_unspoken": 12}, "多半是选错了麦克风"),
        ({"speech_chunks": 50}, "没能转成文字"),
    ],
)
def test_it_says_where_it_stops_once_and_on_the_panel_too(caplog, monkeypatch, told, counters, says):
    warned, _ = _watch(caplog, monkeypatch, **counters)
    assert len(warned) == 1 and says in warned[0], warned  # 看了好几遍,只说一遍
    assert len(told) == 1 and says in told[0]


def test_a_microphone_that_gives_nothing_at_all_points_to_the_windows_switch(caplog, monkeypatch, told):
    """真麦克风总有一点底噪;一点都没有 = 静音键,或 Windows 没让桌面应用用麦克风。等够一分钟才说,只上控制台。"""
    assert _watch(caplog, monkeypatch, loudest=0.0)[0] == []
    monkeypatch.setattr(acs, "_SILENT_FOR_S", 0.02)
    (line,) = _watch(caplog, monkeypatch, loudest=0.0)[0]
    assert "Let desktop apps access your microphone" in line and "USB 麦克风" in line
    assert told == []


def test_a_quiet_room_is_not_lectured(caplog, monkeypatch, told):
    assert _watch(caplog, monkeypatch)[0] == [] and told == []


def test_once_a_sentence_was_heard_it_stops_watching(caplog, monkeypatch, told):
    warned, everything = _watch(caplog, monkeypatch, speech_chunks=50, transcripts=3)
    assert warned == [] and "语音输入正常" in everything


def test_disabled(monkeypatch):
    monkeypatch.setenv("GALAXY_VOICE_DIAG_S", "0")
    asyncio.run(acs.AudioCaptureService()._voice_input_watchdog())


def test_realtime_talk_is_counted_like_any_other(told):
    """实时语音把声音直接送出去,不在这里转写 —— 块、说话声照样数得到,听清几句由对话那边报。"""
    svc = acs.AudioCaptureService()
    heard = []
    svc.add_asr_callback(lambda state, quality: heard.append(state))
    quality = types.SimpleNamespace(freshness_ms=0.0, is_usable=True, flag=None)
    for loud, speaking in ((0.0, False), (0.1, True), (0.1, False)):
        samples = np.full(512, loud, dtype=np.float32)
        svc._on_audio_chunk(types.SimpleNamespace(samples=samples, sample_rate=16000, is_speaking=speaking), quality)
    assert len(heard) == svc._chunks_seen == 3
    assert svc._speech_chunks == svc._loud_unspoken == 1 and svc._loudest == pytest.approx(0.1)
