"""私有网络在自己的面板上管:名单从哪来、手机认得出、填了管理密钥能一键全办、没填的如实说。

用 Tailscale 官方账号时,名单由这台电脑自己的节点(或装着的客户端)说,不用去 Tailscale 的网页。
"""

from __future__ import annotations

import json
import types

import pytest

from core import headscale_join as hj
from core import tailnet_membership as tm
from core import tailnet_node, tailnet_self_join

PHONE = {"id": "n1", "name": "galaxy-phone-3f9a1c", "os": "android", "ips": ["100.64.0.20"], "online": True}
LAPTOP = {"id": "n2", "name": "desktop-a1", "os": "windows", "ips": ["100.64.0.21"], "online": True}


@pytest.fixture
def official(monkeypatch, tmp_path):
    for k in ("GALAXY_HEADSCALE_URL", "GALAXY_HEADSCALE_API_KEY", "GALAXY_TAILSCALE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    here = types.SimpleNamespace(running=True, peers=[PHONE, LAPTOP], ip="100.64.0.1")
    monkeypatch.setattr(tailnet_node, "get_tailnet_node", lambda: here)
    tm.invalidate_cache()
    yield here
    tm.invalidate_cache()


def test_the_roster_comes_from_this_computers_own_node_and_phones_are_recognised(official):
    devices = [{"device_id": "android-3F9A1C22-77"}]
    out = tm.annotate(devices)
    assert out["configured"] and devices[0]["tailnet"]["ips"] == ["100.64.0.20"]
    assert [(n["name"], n["os"]) for n in out["tailnet_only"]] == [("desktop-a1", "windows")]
    official.peers = None  # 还没报过:是「不知道」,不是「一台都没有」
    tm.invalidate_cache()
    assert tm.annotate(devices)["configured"] is False


def test_a_reinstalled_phone_and_the_agents_own_old_entry(official):
    from core.agent_identity import network_name

    old = {**PHONE, "id": "n0", "ips": ["100.64.0.19"], "online": False}
    again = {**PHONE, "id": "n9", "name": "galaxy-phone-3f9a1c-1"}
    mine = {**LAPTOP, "id": "n8", "name": network_name(), "online": False}
    official.peers = [old, again, mine]
    devices = [{"device_id": "android-3f9a1c22"}]
    left = tm.annotate(devices)["tailnet_only"]
    assert devices[0]["tailnet"]["node_id"] == "n9", "同名的认在线的那条"
    assert network_name() not in [n["name"] for n in left], "智能体自己换电脑前的那条不是别的设备"


def test_the_roster_from_an_installed_tailscale_client(official, monkeypatch):
    official.running = False
    peer = {"ID": "n2", "HostName": "desktop-a1", "OS": "windows", "TailscaleIPs": ["100.64.0.21"], "Online": True}
    shared = {**peer, "ID": "n3", "ShareeNode": True}
    status = {"BackendState": "Running", "Peer": {"a": peer, "b": shared}}
    monkeypatch.setattr(tm.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(tailnet_self_join, "_run", lambda _: types.SimpleNamespace(stdout=json.dumps(status)))
    assert [(n.name, n.os, n.online) for n in tm.roster(fresh=True)] == [("desktop-a1", "windows", True)]


def test_without_a_management_key_removal_says_what_stays(official):
    out = tm.forget_device("android-3f9a1c22")
    assert out["tailnet_removed"] is False and out["reason"] == "no_management_key"
    assert "连不上智能体" in out["how_to_fix"] and out["node"]["node_id"] == "n1"


def test_with_a_management_key_devices_join_and_leave_without_a_web_page(official, monkeypatch):
    calls = []

    def call(method, url, headers, body):
        calls.append((method, url, headers["Authorization"], body))
        return {"key": "tskey-auth-1"} if method == "POST" else {}

    monkeypatch.setenv("GALAXY_TAILSCALE_API_KEY", "tskey-api-9")
    monkeypatch.setattr(hj, "_default_http_json", call)
    grant = hj.issue_join_key()
    assert (grant.auth_key, grant.control_url) == ("tskey-auth-1", hj.OFFICIAL_URL)
    made = calls[0][3]["capabilities"]["devices"]["create"]
    assert made == {"reusable": False, "ephemeral": False, "preauthorized": True} and calls[0][3]["expirySeconds"] > 0
    assert tm.forget_device("android-3f9a1c22")["tailnet_removed"] is True
    assert calls[1][:3] == ("DELETE", "https://api.tailscale.com/api/v2/device/n1", "Bearer tskey-api-9")
