"""tests/test_voice_input_watchdog.py
========================================
语音输入一次性【可见】诊断看门狗:整条链路只在 INFO/DEBUG 打日志,而用户控制台是
WARNING 级 → 麦克风好坏都"看不见"。看门狗按计数在 WARNING 级如实说清死在哪一步。
"""

from __future__ import annotations

import asyncio
import logging

import core.multimodal.audio_capture_service as acs


def _run_watchdog(caplog, monkeypatch, **counters):
    monkeypatch.setenv("GALAXY_VOICE_DIAG_S", "0.01")
    svc = acs.AudioCaptureService()
    svc._has_asr = counters.get("has_asr", True)
    svc._chunks_seen = counters.get("chunks_seen", 0)
    svc._speech_chunks = counters.get("speech_chunks", 0)
    svc._transcripts = counters.get("transcripts", 0)
    svc._loud_unspoken = counters.get("loud_unspoken", 0)
    with caplog.at_level(logging.WARNING):
        asyncio.run(svc._voice_input_watchdog())
    return caplog.text


def test_no_audio(caplog, monkeypatch):
    txt = _run_watchdog(caplog, monkeypatch, chunks_seen=0)
    assert "麦克风一个音频块都没收到" in txt


def test_loud_audio_but_no_speech(caplog, monkeypatch):
    """有人声那么响的块、VAD 却一块都没判成说话 —— 多半是选错设备 / 增益太低,要说。"""
    txt = _run_watchdog(caplog, monkeypatch, chunks_seen=200, speech_chunks=0, loud_unspoken=12)
    assert "VAD 从未判定为说话" in txt


def test_a_quiet_room_is_not_lectured(caplog, monkeypatch):
    """20 秒一直很安静 = 这段时间没人说话,正常 —— 不在控制台上念 WARNING(所有者真机日志)。"""
    txt = _run_watchdog(caplog, monkeypatch, chunks_seen=200, speech_chunks=0, loud_unspoken=0)
    assert "VAD" not in txt and "语音输入" not in txt


def test_speech_but_no_text(caplog, monkeypatch):
    txt = _run_watchdog(caplog, monkeypatch, chunks_seen=200, speech_chunks=50, transcripts=0)
    assert "没转写出文字" in txt


def test_working(caplog, monkeypatch):
    txt = _run_watchdog(caplog, monkeypatch, chunks_seen=200, speech_chunks=50, transcripts=3)
    assert "语音输入正常" in txt


def test_disabled(caplog, monkeypatch):
    monkeypatch.setenv("GALAXY_VOICE_DIAG_S", "0")
    svc = acs.AudioCaptureService()
    with caplog.at_level(logging.WARNING):
        asyncio.run(svc._voice_input_watchdog())
    assert "语音输入" not in caplog.text  # 关掉 → 不打诊断


def test_realtime_voice_does_not_transcribe_here_and_is_not_a_dead_microphone(caplog, monkeypatch):
    """实时语音把声音直接送出去,不经转写:块照样要数到,否则每次开机都说「一个音频块都没收到」。"""
    import types

    import numpy as np

    svc = acs.AudioCaptureService()
    heard = []
    svc.add_asr_callback(lambda state, quality: heard.append(state))
    state = types.SimpleNamespace(samples=np.zeros(512, dtype=np.float32), is_speaking=False)
    svc._on_audio_chunk(state, types.SimpleNamespace(freshness_ms=0.0, is_usable=True, flag=None))
    assert heard and svc._chunks_seen == 1
    assert _run_watchdog(caplog, monkeypatch, chunks_seen=svc._chunks_seen, has_asr=False) == ""
