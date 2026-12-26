"""对着电脑说的一句话,要完整地、作为一句送进去。

此前:认定「在说话」之前的两三百毫秒丢掉(「帮我打开浏览器」少了「帮我」);停顿一下就当说完;满 3 秒硬切。
真 Whisper 实测,一句 6 秒的话成了两个回合,两半都听错。
"""

from __future__ import annotations

import asyncio

import pytest

np = pytest.importorskip("numpy")

import core.multimodal.audio_capture_service as acs  # noqa: E402
from core.multimodal.audio_features import AudioState  # noqa: E402
from core.multimodal.signal_quality import SignalQuality  # noqa: E402
from core.multimodal.utterance import UtteranceCutter  # noqa: E402

RATE = 16000
BLOCK = 1600


def _blocks(plan):
    """[(值, 秒, 是否判为说话)] → 一块块 0.1 秒的声音。"""
    for value, seconds, speaking in plan:
        for _ in range(round(seconds * 10)):
            yield np.full(BLOCK, value, dtype=np.float32), speaking


def _cut(plan):
    cutter = UtteranceCutter()
    return [u for x, sp in _blocks(plan) if (u := cutter.feed(x, RATE, sp)) is not None]


def _seconds(x, value):
    return round(int(np.sum(np.isclose(x, value))) / RATE, 1)


def test_the_first_word_is_kept():
    # 开口 0.3 秒之后才认定在说话:那 0.3 秒(0.1)也得在
    (said,) = _cut([(0.0, 2, False), (0.1, 0.3, False), (0.2, 1, True), (0.0, 1, False)])
    assert _seconds(said, 0.1) == 0.3 and _seconds(said, 0.2) == 1.0


def test_a_short_pause_is_still_the_same_sentence():
    (said,) = _cut([(0.2, 1, True), (0.0, 0.4, False), (0.3, 1, True), (0.0, 1, False)])
    assert _seconds(said, 0.2) == 1.0 and _seconds(said, 0.3) == 1.0
    assert _seconds(said, 0.0) >= 0.4  # 停顿也留在原位


def test_a_long_sentence_is_not_cut_at_three_seconds():
    (said,) = _cut([(0.2, 12, True), (0.0, 1, False)])
    assert _seconds(said, 0.2) == 12.0


def test_two_sentences_are_two():
    a, b = _cut([(0.2, 1, True), (0.0, 2, False), (0.3, 1, True), (0.0, 1, False)])
    assert _seconds(a, 0.3) == 0 and _seconds(b, 0.2) == 0


def test_endless_sound_is_handed_over_in_pieces_the_recogniser_can_take():
    pieces = _cut([(0.2, 60, True), (0.0, 1, False)])
    assert all(len(p) <= 28.2 * RATE for p in pieces) and _seconds(np.concatenate(pieces), 0.2) == 60.0


# ── 它正在念的时候有人说话 ─────────────────────────────────────────────────────


def _state(x, speaking):
    return AudioState(energy=0.5, is_speaking=speaking, samples=x, sample_rate=RATE)


async def _talk_over(monkeypatch, *, speaking_aloud, own_voice):
    monkeypatch.setattr(acs, "_it_is_speaking", lambda: speaking_aloud)
    svc = acs.AudioCaptureService()
    svc._loop = asyncio.get_running_loop()
    peeks, finals = [], []

    async def _final(text):
        finals.append(text)

    svc.on_voice_input = _final
    svc.on_talking_over = lambda text: peeks.append(text) or own_voice

    class _Asr:
        def transcribe(self, audio, sample_rate=RATE, language="zh"):
            return f"{len(audio) / RATE:.1f}"

    import core.modality_bridge  # noqa: F401 — 头一次载入要一会儿,别算进说话的时间里

    svc.add_whisper_callback(_Asr())
    for x, sp in _blocks([(0.2, 3, True), (0.0, 1, False)]):
        svc._asr_callbacks[-1](_state(x, sp), SignalQuality.ok(freshness_ms=1))
        await asyncio.sleep(0.02)
    for _ in range(250):
        if finals:
            break
        await asyncio.sleep(0.02)
    return peeks, finals


@pytest.mark.asyncio
async def test_it_is_asked_to_stop_before_the_person_has_finished(monkeypatch):
    peeks, finals = await _talk_over(monkeypatch, speaking_aloud=True, own_voice=False)
    assert peeks == ["2.0"]
    assert len(finals) == 1 and float(finals[0]) >= 3.0  # 整句照样完整送到


@pytest.mark.asyncio
async def test_its_own_voice_does_not_glue_itself_to_what_the_person_says_next(monkeypatch):
    _, finals = await _talk_over(monkeypatch, speaking_aloud=True, own_voice=True)
    assert len(finals) == 1 and float(finals[0]) < 2.0


@pytest.mark.asyncio
async def test_no_extra_listening_when_it_is_quiet(monkeypatch):
    peeks, _ = await _talk_over(monkeypatch, speaking_aloud=False, own_voice=False)
    assert peeks == []


# ── 听写引擎把自己的提示语当成听到的话 ─────────────────────────────────────────


@pytest.mark.parametrize(
    "first, second, expected",
    [
        ("以下是普通话的句子。", "打开", "打开"),
        ("这句话是普通话的句子。", "", ""),
        ("帮我打开浏览器。", "不该再听", "帮我打开浏览器。"),
    ],
)
def test_the_recognisers_hint_is_never_taken_for_speech(first, second, expected):
    from types import SimpleNamespace as NS

    from core.asr.whisper_asr import WhisperASR

    asked = []

    class _Model:
        def transcribe(self, audio, **kw):
            asked.append(kw["initial_prompt"])
            text = first if len(asked) == 1 else second
            return [NS(text=text)], NS(language="zh", language_probability=1.0)

    asr = WhisperASR.__new__(WhisperASR)
    asr.model = _Model()
    assert asr.transcribe(np.zeros(RATE, dtype=np.float32)) == expected
