"""所有窗口共用一份上下文,但一句话只回到说话的那个窗口:主线更新不推给别的设备。"""

from __future__ import annotations

import asyncio

from core.routes import sessions as sessions_route
from core.session_manager import get_session_manager


def test_a_new_line_in_the_shared_conversation_is_not_sent_to_the_devices_in_it(monkeypatch):
    to_devices, to_panel = [], []

    async def _send_to_device(device_id, msg):
        to_devices.append((device_id, msg))
        return True

    async def _broadcast_status(msg):
        to_panel.append(msg)

    monkeypatch.setattr(sessions_route.connection_manager, "send_to_device", _send_to_device)
    monkeypatch.setattr(sessions_route.connection_manager, "broadcast_status", _broadcast_status)
    sm = get_session_manager()
    monkeypatch.setattr(sm, "_on_update_callback", None)
    sessions_route.create_router()

    async def _go():
        sm._on_update_callback("s1", {"role": "assistant", "content": "只给说话的窗口"}, ["phone-1", "watch-1"])
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(_go())
    assert to_devices == []
    assert [m["type"] for m in to_panel] == ["session_update"]
