"""谁能连上消息总线、连上之后能碰什么(``core/nats_access.py``)。

此前内置的 NATS 监听整个局域网、不要凭据:真跑里一个没有凭据的客户端发一条派发,中心就去调了节点。
"""

from __future__ import annotations

import asyncio
import os
import stat

import pytest

from core import nats_access


@pytest.fixture(autouse=True)
def reloads(monkeypatch, tmp_path):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GALAXY_NATS_URL", raising=False)
    done = []
    monkeypatch.setattr("core.nats_server.reload_config", done.append)
    return done


def _text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_the_center_brings_its_password_to_its_own_bus_only():
    mine = nats_access.connect_options("nats://127.0.0.1:4222")
    assert mine["user"] == "galaxy" and len(mine["password"]) >= 32
    assert nats_access.connect_options("localhost:4222") == mine, "同一份,不是每次一个新的"
    assert nats_access.connect_options("nats://bus.example:4222") == {}, "别的机器的总线不能拿到这份口令"
    assert nats_access.connect_options("nats://me:pw@127.0.0.1:4222") == {}, "地址里自己写了的,听它的"


def test_both_servers_read_the_same_list_and_each_keeps_its_own_storage(tmp_path):
    embedded = nats_access.write_config("/var/lib/galaxy-js")
    nats_access.write_config()  # 容器那一步后写,不能把内置那份的存储目录改掉 —— 改掉了重读会被整个拒绝
    box = nats_access.grant_worker("box")
    first, second = _text(embedded), _text(nats_access.container_config())
    assert 'store_dir: "/var/lib/galaxy-js"' in first and 'store_dir: "/data"' in second
    assert box["password"] in first and box["password"] in second
    assert first.split("authorization")[1] == second.split("authorization")[1]
    if os.name != "nt":
        assert {stat.S_IMODE(os.stat(p).st_mode) for p in (embedded, nats_access.container_config())} == {0o600}


def test_a_worker_may_take_its_own_jobs_and_nothing_else():
    nats_access.grant_worker("box")
    [line] = [ln for ln in _text(nats_access.write_config()).splitlines() if 'user: "box"' in ln]
    publish, subscribe = line.split("publish: ")[1].split("subscribe: ")
    assert '"galaxy.tasks.result.*"' in publish and "galaxy.tasks.dispatch.box" in publish
    assert '"galaxy.tasks.dispatch.' not in publish, "不能给别人派活"
    assert "_INBOX_box.>" in subscribe and "galaxy." not in subscribe, "不能旁听"


def test_pairing_again_replaces_the_password_and_removing_takes_it_back(reloads):
    one, two = nats_access.grant_worker("box"), nats_access.grant_worker("box")
    assert one["password"] != two["password"] and one["password"] not in _text(nats_access.write_config())
    assert nats_access.revoke_worker("box") and not nats_access.revoke_worker("box")
    assert two["password"] not in _text(nats_access.write_config())
    assert len(reloads) == 3, "名单每变一次就让服务器重读一次"


@pytest.mark.parametrize("name", ["galaxy", "a b", "x.>", "", 'q"}', "-a", "a" * 65])
def test_a_name_that_could_widen_the_rights_is_refused(name):
    with pytest.raises(ValueError):
        nats_access.grant_worker(name)


def test_a_bus_on_another_machine_has_no_port_here(monkeypatch):
    assert nats_access.bus_port() == 4222
    monkeypatch.setenv("GALAXY_NATS_URL", "nats://192.0.2.77:4333")
    with pytest.raises(ValueError):
        nats_access.bus_port()


# ── 配对:执行端拿到的是总线上自己那一份,不是设备通道的令牌 ─────────────────────────


def _claim(monkeypatch, device_type, dispatch_on=True):
    from core import agent_card, peer_trust
    from core.routes import pairing

    monkeypatch.setattr("core.master_brain.master_brain_enabled", lambda: dispatch_on)

    peer_trust.reset_peer_trust_book()
    req = pairing.ClaimRequest(code="123456", device_id="box", device_type=device_type)
    card = agent_card.create_agent_card("center")
    try:
        import json

        return json.loads(asyncio.run(pairing._admit(req, "box", card)).body)
    finally:
        peer_trust.reset_peer_trust_book()


def test_a_paired_worker_gets_its_own_bus_access_and_no_device_token(monkeypatch):
    out = _claim(monkeypatch, "worker")
    assert (out["bus"]["user"], out["bus"]["port"]) == ("box", 4222) and out["bus"]["password"]
    assert not out.get("token")


def test_with_task_dispatch_off_the_worker_is_told_so(monkeypatch):
    assert "任务派发" in _claim(monkeypatch, "worker", dispatch_on=False)["bus"]["error"]


def test_a_phone_gets_no_bus_access(monkeypatch):
    assert "bus" not in _claim(monkeypatch, "android")
