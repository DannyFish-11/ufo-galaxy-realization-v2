"""测试共用:一份会说 HA 那几句话的假 Home Assistant(REST + WebSocket 同一个端口)。"""

import threading
import time

import uvicorn
from fastapi import FastAPI, Request, WebSocket


def _state(entity_id, state, name):
    return {"entity_id": entity_id, "state": state, "attributes": {"friendly_name": name}}


STATES = [
    _state("light.living", "off", "客厅灯"),
    _state("cover.curtain", "closed", "窗帘"),
    _state("lock.door", "locked", "大门"),
    _state("media_player.speaker", "idle", "音箱"),
    _state("sensor.temp", "23", "温度"),
    _state("scene.movie", "unknown", "观影"),
    # 下面这些不是家里的设备
    _state("sun.sun", "above_horizon", "太阳"),
    _state("zone.home", "0", "家"),
    _state("person.me", "home", "我"),
    _state("conversation.home_assistant", "unknown", "对话"),
    _state("automation.night", "on", "夜间"),
    _state("sensor.sun_next_dawn", "2026-12-27T00:00:00", "下次天亮"),
]
DEVICES = [{"id": "dev-sun", "entry_type": "service"}, {"id": "dev-temp", "entry_type": None}]
ENTITIES = [
    {"entity_id": "sensor.sun_next_dawn", "device_id": "dev-sun"},
    {"entity_id": "sensor.temp", "device_id": "dev-temp"},
    {"entity_id": "light.living", "device_id": None},
]


class FakeHomeAssistant:
    def __init__(self):
        self.posts = []
        app = FastAPI()

        @app.get("/api/states")
        async def states():
            return STATES

        @app.post("/api/services/{domain}/{service}")
        async def service(domain: str, service: str, request: Request):
            self.posts.append((f"{domain}/{service}", await request.json()))
            return []

        @app.websocket("/api/websocket")
        async def ws(sock: WebSocket):
            await sock.accept()
            await sock.send_json({"type": "auth_required"})
            await sock.receive_json()
            await sock.send_json({"type": "auth_ok"})
            answers = {"config/device_registry/list": DEVICES, "config/entity_registry/list": ENTITIES}
            try:
                while True:
                    m = await sock.receive_json()
                    result = answers.get(m["type"])
                    await sock.send_json({"id": m["id"], "type": "result", "success": True, "result": result})
            except Exception:  # noqa: BLE001 — 对方断开
                return

        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
        threading.Thread(target=self._server.run, daemon=True).start()
        while not self._server.started:
            time.sleep(0.02)
        self.url = f"http://127.0.0.1:{self._server.servers[0].sockets[0].getsockname()[1]}"

    def stop(self):
        self._server.should_exit = True
