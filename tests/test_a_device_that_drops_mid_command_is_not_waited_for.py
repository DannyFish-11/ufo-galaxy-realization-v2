"""设备做到一半断开:等它一小会儿,没回来就告诉等着的人,不陪着等到命令超时(多设备实测从 31 秒降到 7.6 秒)。"""

from __future__ import annotations

import asyncio
import time

import pytest

from core.unified import connection_manager as cm


class _Ws:
    def __init__(self):
        self.sent = []

    async def send_json(self, message):
        self.sent.append(message)

    async def send_text(self, text):
        self.sent.append(text)


@pytest.fixture()
def manager(monkeypatch):
    monkeypatch.setattr(cm, "RECONNECT_GRACE_S", 0.2)
    cm.reset_unified_connection_manager()
    yield cm.get_unified_connection_manager
    cm.reset_unified_connection_manager()


def _drop_during_a_command(manager, after):
    async def go():
        m = manager()
        await m.register_connection("phone", _Ws())
        waiting = asyncio.create_task(m.send_command_and_wait("phone", "click", {}, timeout=5))
        await asyncio.sleep(0.05)
        await m.unregister_connection("phone")
        await after(m)
        start = time.monotonic()
        return await waiting, time.monotonic() - start

    return asyncio.run(go())


def test_the_command_ends_with_the_reason_instead_of_waiting_for_the_timeout(manager):
    async def nothing(_m):
        pass

    out, took = _drop_during_a_command(manager, nothing)
    assert "断开" in out["error"] and "不知道" in out["error"], "做没做完谁也不知道,不能说成没做"
    assert took < 2


def test_a_device_that_is_back_in_time_still_delivers_its_result(manager):
    async def back(m):
        await m.register_connection("phone", _Ws())

        async def answer():
            await asyncio.sleep(0.4)
            [command_id] = m._pending_responses
            m.resolve_command_response(command_id, {"success": True})

        m._test_task = asyncio.create_task(answer())

    out, _ = _drop_during_a_command(manager, back)
    assert out == {"success": True}
