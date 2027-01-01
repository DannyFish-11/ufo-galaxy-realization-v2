"""设备认的是智能体,不是它跑在哪台电脑上:换一台电脑、带着数据目录过去,名字、令牌、信任都还在。"""

from __future__ import annotations

import hashlib
import hmac
import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import agent_identity as ai
from core import capability_token as ct


@pytest.fixture
def computer(monkeypatch, tmp_path):
    """换一台电脑 = 换一个数据目录的位置,程序重新起。"""

    def at(name):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / name))
        ct.reset_secret_cache()
        ct.reset_revoked_cache()

    monkeypatch.delenv("GALAXY_MESH_SECRET", raising=False)
    at("old")
    (tmp_path / "old" / "galaxy_mesh_key").write_text("ab" * 32)
    yield at
    ct.reset_secret_cache()
    ct.reset_revoked_cache()


def _token(device="phone-1"):
    return ct.issue_token(device, ["chat"])


def test_the_same_data_on_another_computer_is_the_same_agent(computer, tmp_path):
    me, name, token = ai.agent_id(), ai.network_name(), _token()
    lost = _token("lost-watch")
    ct.revoke_subject("lost-watch")
    shutil.copytree(tmp_path / "old", tmp_path / "new")
    computer("new")
    assert (ai.agent_id(), ai.network_name()) == (me, name) and name == f"galaxy-agent-{me[:6]}"
    assert ct.verify_token(token).valid, "带着数据搬过去,设备手里的令牌应当照样认"
    assert not ct.verify_token(lost).valid, "收回过的搬家之后不能又活过来"
    (tmp_path / "stranger").mkdir()
    (tmp_path / "stranger" / "galaxy_mesh_key").write_text("cd" * 32)
    computer("stranger")
    assert ai.agent_id() != me and not ct.verify_token(token).valid


def test_it_proves_itself_without_the_token_leaving_the_device(computer, monkeypatch):
    from core import lan_address
    from core.routes.pairing import create_router

    monkeypatch.setattr(lan_address, "is_this_computer", lambda h: h == "192.168.1.5")
    app = FastAPI()
    app.include_router(create_router())
    client = TestClient(app)
    _, claims, signature = _token().split(".")
    nonce = "n" * 24

    def ask(host):
        return client.post("/api/v1/pair/prove", json={"claims": claims, "nonce": nonce, "host": host})

    answer = ask("192.168.1.5").json()
    # 设备那一侧就是这样核对的(安卓、手表同一算法)
    want = hmac.new(signature.encode(), f"galaxy-agent-proof:{nonce}@192.168.1.5".encode(), hashlib.sha256).digest()
    assert answer["proof"] == ct._b64e(want) and answer["agent_id"] == ai.agent_id()
    assert signature not in str(answer)
    # 别人把设备的问题转过来问:地址不是这台电脑的,不答
    assert ask("192.168.1.66").status_code == 409


def test_a_new_key_reads_back_the_same_after_a_restart(computer, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "_with_the_data", lambda name: str(tmp_path / "fresh" / name))
    monkeypatch.setattr(ct.os, "urandom", lambda n: b" " + b"x" * (n - 2) + b"\n")  # 头尾碰巧是空白
    ct.reset_secret_cache()
    token = _token()
    ct.reset_secret_cache()
    assert ct.verify_token(token).valid
