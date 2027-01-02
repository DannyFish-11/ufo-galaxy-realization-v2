"""说着话的时候它一直看得见、有话会自己说;没人说话就越看越慢,再久就不看。"""

from __future__ import annotations

import asyncio
import time
import types

import pytest

import core.ambient_yield as ay
import core.speaking_up as su
import core.voice_duplex_dialog as vdd
from core.voice_call_agent import CallAgent


class Player:
    speaking, queued = False, 0

    def start(self): ...
    def stop(self): ...
    def unduck(self): ...


class Session:
    output_rate, connected, closed_by_us = 24000, True, True

    def __init__(self):
        self.notes, self.adapter = [], types.SimpleNamespace(image_edge=1280)

    async def events(self):
        await asyncio.sleep(3600)
        yield

    async def send_note(self, text):
        self.notes.append(text)
        return True

    async def close(self): ...


@pytest.fixture
async def talk(monkeypatch):
    monkeypatch.setattr(vdd, "_LOOK_PACE", ((0.3, 0.03), (0.8, 0.2)))
    s = Session()
    d = vdd.DuplexDialog(s, reopen=None, on_end=lambda _: None, player=Player(), agent=CallAgent("", "t", s))
    d.looks = []

    async def look():
        d.looks.append(time.monotonic())

    d.look = look
    await d.start()
    yield d
    await d.close()


async def test_it_looks_often_while_talking_then_less_then_not_at_all(talk):
    await asyncio.sleep(0.2)
    assert talk.looks == []  # 还没人说过话:不发
    talk._talk_goes_on()
    t0 = talk._talked_at
    await asyncio.sleep(1.2)
    busy = [t for t in talk.looks if t - t0 < 0.3]
    idle = [t for t in talk.looks if 0.3 <= t - t0 < 1.05]
    assert len(busy) >= 5 and 1 <= len(idle) <= 4
    assert not [t for t in talk.looks if t - t0 > 1.05]
    talk._talk_goes_on()  # 又开口了:马上再看
    await asyncio.sleep(0.05)
    assert talk.looks[-1] - talk._talked_at < 0.05


async def test_what_it_wants_to_say_goes_through_the_same_voice(talk, monkeypatch):
    spoken = []
    monkeypatch.setattr("core.speech_output.speak_response", lambda *a, **k: spoken.append(a))
    monkeypatch.setattr(su, "put_in_conversation", lambda *a, **k: asyncio.sleep(0))
    talk.agent._user_speaking = True
    await su.tell_person("文件收好了", source="schedule")
    assert talk.session.notes == []  # 人正说着:等他说完
    talk.agent._user_speaking = False
    await talk.agent._flush_notes()
    assert "文件收好了" in talk.session.notes[0] and spoken == []
    assert talk.looks  # 开口之前先看一眼

    await talk.close()  # 不在实时对话里:照旧念出来
    await su.tell_person("到点了", source="schedule")
    assert spoken == [("到点了",)]


async def test_asked_to_keep_quiet_it_only_writes(talk, monkeypatch):
    monkeypatch.setattr(su, "put_in_conversation", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(su, "be_quiet", lambda source: True)
    await su.tell_person("文件收好了", source="schedule")
    assert talk.session.notes == []


async def test_it_pays_more_attention_while_you_are_there(talk, monkeypatch):
    monkeypatch.setattr("core.local_brain_policy.local_brain_wanted", lambda: (False, ""))
    now = time.monotonic()
    talk._talked_at = now - 60
    assert ay._rest_after(1.0) == ay._IN_TALK_REST_S
    talk._talked_at = now - 2 * ay._IN_TALK_S  # 人走开了:照旧隔几分钟
    assert ay._rest_after(1.0) == ay._CLOUD_REST_S
    monkeypatch.setattr(ay, "_foreground_busy", lambda: False)
    loop = types.SimpleNamespace(yielded=0, _rest_until=0.0, _deferred=False)
    talk._talked_at = time.monotonic()
    assert ay.AmbientYieldMixin._should_yield_now(loop)  # 话音刚落:由说话的模型接
    talk._talked_at = time.monotonic() - 60
    assert not ay.AmbientYieldMixin._should_yield_now(loop)


async def test_the_decider_knows_what_was_just_said(talk):
    from core.ambient_decider import LLMRouterDecider
    from core.ambient_types import AmbientObservation

    talk.agent._remember("user", "你看我手里这个是什么")
    text = LLMRouterDecider()._build_messages(AmbientObservation())[0]["content"]
    assert "用户：你看我手里这个是什么" in text
