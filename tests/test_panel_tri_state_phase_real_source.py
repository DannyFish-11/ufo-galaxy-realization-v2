"""tests/test_panel_tri_state_phase_real_source.py
=====================================================
面板 feed 的相位必须来自 GalaxyPresenceBridge(它同时驱动桌面覆盖层),不能被在场切片里读到的旧值盖回去。

本文件验证:
1. get_current_phase() 本身随 GalaxyPresenceBridge._current_mode 变化。
2. GET /api/v1/panel/feed 的 tri_state_phase 确实反映 GalaxyPresenceBridge
   的真实状态，而不是恒为 "silent"（回归测试：故意让聚合层的死路径继续
   返回 silent，验证最终响应仍然被 bridge 的真实值覆盖）。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch


class TestGetCurrentPhase(unittest.TestCase):
    def test_static_mode_maps_to_silent(self):
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge, get_current_phase

        bridge = GalaxyPresenceBridge.get_instance()
        bridge._current_mode = "static"
        self.assertEqual(get_current_phase(), "silent")

    def test_liminal_mode_passthrough(self):
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge, get_current_phase

        bridge = GalaxyPresenceBridge.get_instance()
        bridge._current_mode = "liminal"
        self.assertEqual(get_current_phase(), "liminal")

    def test_manifest_mode_passthrough(self):
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge, get_current_phase

        bridge = GalaxyPresenceBridge.get_instance()
        bridge._current_mode = "manifest"
        self.assertEqual(get_current_phase(), "manifest")


class TestPanelFeedReflectsRealPhase(unittest.IsolatedAsyncioTestCase):
    async def _get_feed(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from core.routes.panel import create_router

        app = FastAPI()
        app.include_router(create_router())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/v1/panel/feed")
        self.assertEqual(resp.status_code, 200)
        return resp.json()["feed"]

    async def test_feed_reflects_manifest_even_when_aggregation_layer_says_silent(self):
        """回归测试的核心:即使在场切片那条路径仍然
        算出 "silent"（真机上它确实恒为 silent），最终 feed 里的 tri_state_phase
        也必须是 bridge 的真实值 "manifest"，不能被死路径覆盖回去。"""
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge

        bridge = GalaxyPresenceBridge.get_instance()
        bridge._current_mode = "manifest"

        stale = {"tri_state_phase": "silent", "presence_intensity": 0.0, "coherence": 0.0}
        with patch("core.panel_presence.build_presence_slice", return_value=stale):
            feed = await self._get_feed()

        self.assertEqual(
            feed["tri_state_phase"],
            "manifest",
            "面板 feed 的相位必须反映 GalaxyPresenceBridge 的真实状态，" "不能被聚合层那条恒为 silent 的死路径覆盖",
        )

    async def test_feed_reflects_liminal(self):
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge

        bridge = GalaxyPresenceBridge.get_instance()
        bridge._current_mode = "liminal"

        stale = {"tri_state_phase": "silent"}
        with patch("core.panel_presence.build_presence_slice", return_value=stale):
            feed = await self._get_feed()

        self.assertEqual(feed["tri_state_phase"], "liminal")


if __name__ == "__main__":
    unittest.main()
