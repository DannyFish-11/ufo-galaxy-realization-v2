"""电脑不装 Tailscale 也能进自建内网:用仓库自带的节点(``tailnet/`` + ``core/tailnet_node.py``)。

真的程序和真的 headscale 怎么跑一遍见 ``tailnet/README.md``;这里用一个照它的约定说话的替身,钉住管理这一侧:
该用它时用它、第一次带钥匙以后凭身份、退了自己重起、连上了地址马上能发给设备、停得掉。
"""

from __future__ import annotations

import asyncio
import json
import lzma
import os
import stat
import sys
import time
import types

import pytest

from core import headscale_join as hj
from core import tailnet_node, tailnet_self_join
from core.tailscale_manager import TailscaleManager

URL = "https://hs.example.internal"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="替身是一段 shebang 脚本")

PROGRAM = """#!{python}
import json, os, pathlib, sys
home = pathlib.Path(os.environ["GALAXY_TAILNET_DIR"])
key = os.environ.get("TS_AUTHKEY", "")
with open(home.parent / "runs", "a") as f:
    f.write(json.dumps([key, os.environ["GALAXY_TAILNET_CONTROL"], os.environ["GALAXY_TAILNET_UPSTREAM"]]) + "\\n")
state = home / "tailscaled.state"
if (home.parent / "removed").exists() and not key:
    print(json.dumps({{"state": "error", "message": "node not found"}}), flush=True)
    sys.exit(1)
state.write_text("identity")
print("not json", flush=True)
print(json.dumps({{"state": "ready", "ip": "100.64.0.9"}}), flush=True)
sys.stdin.read()
"""


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("GALAXY_HEADSCALE_URL", URL)
    monkeypatch.setenv("GALAXY_HEADSCALE_API_KEY", "k")
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GALAXY_GATEWAY_PORT", "9123")
    monkeypatch.delenv("GALAXY_TLS_CERT", raising=False)
    monkeypatch.setattr(tailnet_self_join.shutil, "which", lambda _: None)  # 没装 Tailscale
    monkeypatch.setattr(tailnet_node, "BIN_DIR", tmp_path / "bin")
    monkeypatch.setattr(tailnet_node, "FIRST_RETRY_S", 0.05)
    node = tailnet_node.TailnetNode()
    monkeypatch.setattr(tailnet_node, "_node", node)
    yield tmp_path
    node.stop()


@pytest.fixture
def packed(home):
    """随仓库带的那种:压缩着。"""
    import platform

    machine = platform.machine().lower()
    name = f"galaxy-tailnet-{platform.system().lower()}-{tailnet_node._ARCH.get(machine, machine)}.xz"
    (home / "bin").mkdir()
    (home / "bin" / name).write_bytes(lzma.compress(PROGRAM.format(python=sys.executable).encode()))
    return home


def _issue(keys=iter(range(1, 100))):
    return types.SimpleNamespace(auth_key=f"key-{next(keys)}")


def _runs(home):
    return [json.loads(x) for x in (home / "tailnet" / "runs").read_text().splitlines()]


def _until(what, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.02)
    return False


def test_it_joins_without_a_tailscale_client_and_the_address_reaches_devices(packed):
    out = tailnet_self_join.ensure_joined(issue=_issue)
    assert out["state"] == "joined" and out["ips"] == ["100.64.0.9"], out
    key, control, upstream = _runs(packed)[0]
    assert key.startswith("key-") and control == URL and upstream == "http://127.0.0.1:9123"
    assert tailnet_self_join.current_state()["state"] == "running"
    assert tailnet_self_join.desktop_gate() is None, "电脑在网里了,配对该发钥匙"

    manager = object.__new__(TailscaleManager)
    manager.__dict__.update(ts_ip=None, ts_hostname=None, _available=False, _callbacks=[], _monitoring=False)
    assert asyncio.run(manager._check_tailscale()) == "100.64.0.9"
    assert manager.get_connection_url(9123) == "ws://100.64.0.9:9123"


def test_after_the_first_time_it_needs_no_key_unless_the_node_was_removed(packed):
    node = tailnet_node.get_tailnet_node()
    assert tailnet_self_join.ensure_joined(issue=_issue)["state"] == "joined"
    node._process.kill()
    assert _until(lambda: len(_runs(packed)) == 2 and node.ip), "退了要自己重起"
    assert _runs(packed)[1][0] == "", "凭存下的身份回来,不再要钥匙"

    (packed / "tailnet" / "removed").touch()  # 在 headscale 上把这台电脑删了
    node._process.kill()
    assert _until(lambda: len(_runs(packed)) >= 4 and node.ip)
    assert _runs(packed)[-1][0].startswith("key-")


def test_starting_up_does_not_wait_for_an_unreachable_server(packed, monkeypatch):
    monkeypatch.setattr(tailnet_self_join, "STARTUP_WAIT_S", 0.2)
    monkeypatch.setattr(tailnet_self_join, "GATE_WAIT_S", 0.2)

    def slow():
        time.sleep(2)
        raise hj.JoinUnavailable("headscale_unreachable", "确认 headscale 在运行")

    t = time.monotonic()
    out = asyncio.run(tailnet_self_join.autojoin_at_startup(issue=slow))
    assert out["state"] == "joining" and time.monotonic() - t < 1.5
    assert tailnet_self_join.desktop_gate()["reason"] == "desktop_not_on_tailnet", "还没连上就不发钥匙"
    assert _until(lambda: "headscale_unreachable" in tailnet_node.get_tailnet_node().error)


def test_pairing_right_after_startup_waits_for_the_computer_to_get_in(packed, monkeypatch):
    monkeypatch.setattr(tailnet_self_join, "STARTUP_WAIT_S", 0)

    def a_moment():
        time.sleep(0.5)
        return _issue()

    assert asyncio.run(tailnet_self_join.autojoin_at_startup(issue=a_moment))["state"] == "joining"
    assert tailnet_self_join.desktop_gate() is None


def test_stopping_the_gateway_stops_it(packed):
    tailnet_self_join.ensure_joined(issue=_issue)
    node = tailnet_node.get_tailnet_node()
    child = node._process
    node.stop()
    assert child.poll() is not None and not node.running and node.ip is None


def test_without_a_program_for_this_system_the_installed_client_is_used(home):
    assert not tailnet_node.available()
    assert tailnet_self_join.ensure_joined(issue=_issue)["state"] == "no_tailscale"


def test_the_unpacked_program_is_replaced_when_the_repo_carries_a_new_one(packed):
    first = tailnet_node._program()
    assert first.stat().st_mode & stat.S_IXUSR and tailnet_node._program() == first
    file = next((packed / "bin").iterdir())
    file.write_bytes(lzma.compress(b"#!/bin/sh\n"))
    second = tailnet_node._program()
    assert second != first and second.read_bytes() == b"#!/bin/sh\n" and not first.exists()


@pytest.mark.usefixtures("someone_clicks_yes")
def test_a_device_gets_the_address_even_if_the_card_was_shown_before_the_computer_was_in(packed, monkeypatch):
    """名片先出、电脑后进网:配对那一刻给出去的地址里要有内网那条,否则设备有钥匙却不知道往哪拨。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.routes import pairing

    monkeypatch.setattr(pairing, "_tailnet_join_for", lambda *_: asyncio.sleep(0, {}))
    app = FastAPI()
    app.include_router(pairing.create_router())
    with TestClient(app) as client:
        code = client.get("/api/v1/pair/card").json()["code"]
        tailnet_self_join.ensure_joined(issue=_issue)
        got = client.post("/api/v1/pair/claim", json={"code": code, "device_id": "android-1", "tailnet": "embedded"})
    urls = {c["kind"]: c["url"] for c in got.json()["candidates"]}
    assert urls.get("tailscale", "").startswith("ws://100.64.0.9:9123/ws/device/"), got.json()
