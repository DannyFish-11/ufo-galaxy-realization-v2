"""tests/test_native_speech_seam.py
=====================================
原生说是引擎链上的一员:接上了就由模型自己说;没接上、档位不对、或者念失败,落到原来那条 TTS 链,绝不哑火。
"""

from __future__ import annotations

import asyncio
import os

import pytest

import core.native_modal as nm
import core.speech_output as so
from core.tts.native_engine import NativeOmniEngine


class _Mouth:
    def __init__(self, error=None):
        self.said, self.error = [], error

    def synthesize(self, text):
        if self.error:
            raise self.error
        self.said.append(text)
        return b"RIFF" + text.encode()


class _Tts:
    def __init__(self):
        self.said, self.played = [], []

    async def synthesize(self, text, output_path=None, voice=None):
        self.said.append(text)
        return ""

    async def _play_audio(self, path):
        self.played.append(path)

    async def stop(self):
        pass


@pytest.fixture(autouse=True)
def _own_engine(monkeypatch):
    monkeypatch.setattr(so, "_engine", None)
    monkeypatch.setattr(so, "_engine_failed", False)
    monkeypatch.setattr(so, "_failed_engine_types", set())
    monkeypatch.setattr(so, "warm_speech_engine", lambda: None)
    monkeypatch.delenv("GALAXY_TTS_ENGINE", raising=False)
    tts = _Tts()
    monkeypatch.setattr("core.tts.EdgeTTSEngine", lambda **k: tts)
    yield tts


def _mode(monkeypatch, mode):
    monkeypatch.setattr("core.modality_bridge.resolve_audio_out", lambda: mode)


@pytest.fixture
def played(monkeypatch):
    heard = []

    async def _play(self, path):
        with open(path, "rb") as f:
            heard.append(f.read())

    monkeypatch.setattr(NativeOmniEngine, "_play_audio", _play)
    return heard


def test_the_model_speaks_when_connected(monkeypatch, played):
    mouth = _Mouth()
    monkeypatch.setattr(nm, "_active_backend", mouth)
    _mode(monkeypatch, "native")
    asyncio.run(so._speak_via_tts_engine("你好呀。今天不错。"))
    assert "".join(mouth.said).replace(" ", "") == "你好呀。今天不错。"
    assert b"".join(played).decode().replace("RIFF", "").replace(" ", "") == "你好呀。今天不错。"


@pytest.mark.parametrize("connected, mode", [(False, "native"), (True, "tts_bridge")])
def test_otherwise_tts_speaks(monkeypatch, connected, mode, _own_engine):
    pytest.importorskip("edge_tts")
    monkeypatch.setattr(nm, "_active_backend", _Mouth() if connected else None)
    _mode(monkeypatch, mode)
    assert so._select_engine() is _own_engine


def test_a_failed_sentence_is_said_by_tts_instead(monkeypatch, played, _own_engine):
    pytest.importorskip("edge_tts")
    monkeypatch.setattr(nm, "_active_backend", _Mouth(RuntimeError("模型没有照稿念")))
    _mode(monkeypatch, "native")
    asyncio.run(so._speak_via_tts_engine("你好呀。"))
    assert _own_engine.said == ["你好呀。"] and not played


def test_audio_files_for_the_api_come_from_the_model_too(monkeypatch, tmp_path):
    monkeypatch.setattr(nm, "_active_backend", _Mouth())
    _mode(monkeypatch, "native")
    monkeypatch.setattr(so, "_apply_watermark_if_required", lambda *a: None)
    out = str(tmp_path / "a.wav")
    assert asyncio.run(so.synthesize_to_file("你好", output_path=out)) == out
    assert os.path.getsize(out) > 4


def test_connecting_reselects_the_voice(monkeypatch):
    """服务是后来才起来的:已经选好的 TTS 要让位,断开后要换回来。"""
    monkeypatch.setattr(so, "_engine", _Tts())
    so.reselect_engine()
    assert so._engine is None
