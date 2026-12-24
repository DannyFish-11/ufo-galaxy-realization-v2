"""设备 / 节点 / 任务 / 系统状态这些查询:没带令牌的人拿不到,拿到的是此刻的样子。

此前有一层「整个响应按网址缓存」排在鉴权前面:主人在面板上看过一次,之后十几秒里没带令牌、带错令牌的人拿得到同一份;
设备断开了,面板还显示在线。这里走真的中间件链。
"""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from core.auth import require_auth
from core.performance import install_performance_middlewares

OWNER = {"Authorization": "Bearer owner-secret"}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("GALAXY_AUTH_ENABLED", "true")
    monkeypatch.setenv("GALAXY_API_TOKEN", "owner-secret")
    state = {"phone": "online"}
    app = FastAPI()
    for path in ("/api/v1/devices", "/api/v1/nodes", "/api/v1/tasks", "/api/v1/system/status"):
        app.get(path, dependencies=[Depends(require_auth)])(lambda: dict(state))
    install_performance_middlewares(app)
    with TestClient(app, client=("192.168.1.50", 5000)) as client:
        yield client, state


@pytest.mark.parametrize("path", ["/api/v1/devices", "/api/v1/nodes", "/api/v1/tasks", "/api/v1/system/status"])
def test_the_owner_looking_first_does_not_let_a_stranger_look(world, path):
    client, state = world
    assert client.get(path).status_code == 401
    assert client.get(path, headers=OWNER).json() == {"phone": "online"}
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    state["phone"] = "disconnected"
    assert client.get(path, headers=OWNER).json() == {"phone": "disconnected"}, "看到的是此刻的"
