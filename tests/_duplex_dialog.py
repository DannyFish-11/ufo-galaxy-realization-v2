"""双工对话测试共用的替身(会话、播放器)。真连接、真播放时序的用例见
``test_a_realtime_conversation_sounds_right.py``。"""

from __future__ import annotations


class FakeSession:
    def __init__(self, answers=0, responding=False):
        self.answers, self.responding = answers, responding
        self.interrupts, self.closed_by_us, self.last_error, self.output_rate = 0, False, "", 24000

    def is_answering(self, answer):
        return self.responding and self.answers == answer

    async def interrupt(self, answer=None):
        self.interrupts += 1
        return True


class FakePlayer:
    def __init__(self, queued=0, played=0):
        self.queued, self.played, self.dropped_until = queued, played, 0
        self.ducked_calls = self.unducked_calls = 0
        self.calls = []

    @property
    def speaking(self):
        return self.played < self.queued

    def duck(self):
        self.ducked_calls += 1

    def unduck(self):
        self.unducked_calls += 1
        self.calls.append("unduck")

    def flush(self):
        self.played = self.queued
        self.calls.append("flush")

    def drop_until(self, mark):
        self.dropped_until = mark
        self.played = max(self.played, mark)


def make_dialog(session, player):
    from core.voice_duplex_dialog import DuplexDialog

    async def reopen(_old):
        return None

    return DuplexDialog(session, reopen=reopen, on_end=lambda halted: None, player=player)
