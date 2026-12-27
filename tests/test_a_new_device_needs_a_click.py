"""新设备配对:电脑上点了「接入」才发令牌。真的走配对接口、批准登记册和批准接口,同一个事件循环里跑。"""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from core import agent_card, pairing_consent, peer_trust
from core.control_plane import _globals


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_PEER_TRUST_PATH", str(tmp_path / "peers.json"))
    monkeypatch.setattr(pairing_consent, "HOLD_S", 0.05)
    for reset in (
        agent_card.reset_pairing_code_registry,
        agent_card.reset_pairing_attempt_throttle,
        pairing_consent.reset_pairing_consent,
        peer_trust.reset_peer_trust_book,
    ):
        reset()
    _globals.get_approval_registry()._pending.clear()
    yield
    pairing_consent.reset_pairing_consent()
    peer_trust.reset_peer_trust_book()


@pytest.fixture
async def api():
    from core.routes import approvals, pairing

    app = FastAPI()
    app.include_router(pairing.create_router())
    app.include_router(approvals.create_router())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pc") as client:
        yield client


async def invite(api):
    return (await api.get("/api/v1/pair/card")).json()


async def claim(api, *, device_id="phone-1", **proof):
    return await api.post("/api/v1/pair/claim", json={"device_id": device_id, "name": "小米17", **proof})


async def cards(api):
    return (await api.get("/api/v1/approvals")).json()["approvals"]


async def click(api, yes=True, **body):
    (card,) = await cards(api)
    act = {"action": "approve", "token": card["ack_token"]} if yes else {"action": "deny"}
    assert (await api.post(f"/api/v1/approvals/{card['request_id']}", json={**act, **body})).json()["ok"]
    return card


async def test_no_token_until_someone_clicks(api):
    code = (await invite(api))["code"]
    first = await claim(api, code=code)
    assert first.status_code == 202 and first.json()["pending"] and "capability_token" not in first.json()
    assert peer_trust.get_peer_trust_book().get("phone-1") is None
    again = await claim(api, code=code)
    assert again.status_code == 202
    card = await click(api)
    assert "小米17" in card["context"]["what"] and "phone-1" in card["context"]["target"]
    got = (await claim(api, code=code)).json()
    assert got["success"] and got["capability_token"] and got["peer"]["trust"] == "trusted"
    assert await cards(api) == []


async def test_a_click_while_it_waits_answers_right_away(api, monkeypatch):
    monkeypatch.setattr(pairing_consent, "HOLD_S", 5)
    waiting = asyncio.ensure_future(claim(api, code=(await invite(api))["code"]))
    while not await cards(api):
        await asyncio.sleep(0.01)
    await click(api)
    assert (await asyncio.wait_for(waiting, 2)).json()["success"]


async def test_saying_no_means_no(api):
    code = (await invite(api))["code"]
    await claim(api, code=code)
    await click(api, yes=False)
    got = await claim(api, code=code)
    assert got.status_code == 403 and "capability_token" not in got.json()
    assert peer_trust.get_peer_trust_book().get("phone-1") is None


async def test_nobody_clicking_means_no(api, monkeypatch):
    monkeypatch.setattr(pairing_consent, "ASK_S", 1.0)
    code = (await invite(api))["code"]
    await claim(api, code=code)
    await asyncio.sleep(1.2)
    assert (await claim(api, code=code)).status_code == 403


async def test_calling_itself_trusted_changes_nothing(api):
    got = await claim(api, code=(await invite(api))["code"], trust="trusted", auto_accept=["*"])
    assert got.status_code == 202


async def test_one_invitation_lets_in_one_device(api):
    card = await invite(api)
    await claim(api, link=card["link"])
    await click(api)
    assert (await claim(api, link=card["link"])).json()["success"]
    for proof in ({"link": card["link"]}, {"code": card["code"]}):
        assert (await claim(api, device_id="别人的手机", **proof)).status_code == 400
    assert await cards(api) == []


async def test_a_lost_reply_can_be_asked_for_again(api):
    code = (await invite(api))["code"]
    await claim(api, code=code)
    await click(api)
    tokens = {(await claim(api, code=code)).json()["capability_token"] for _ in range(2)}
    assert len(tokens) == 1


async def test_a_device_you_already_said_yes_to_is_not_asked_again(api):
    peer_trust.get_peer_trust_book().upsert("phone-1", trust="trusted", auto_accept=["messaging.*"], note="我的")
    got = (await claim(api, code=(await invite(api))["code"])).json()
    assert got["success"] and got["peer"]["auto_accept"] == ["messaging.*"] and got["peer"]["note"] == "我的"


async def test_a_blocked_device_stays_out(api):
    peer_trust.get_peer_trust_book().upsert("phone-1", trust="blocked")
    assert (await claim(api, code=(await invite(api))["code"])).status_code == 403
    assert peer_trust.trust_of("phone-1").value == "blocked"


async def test_it_can_only_be_said_yes_to_once(api):
    """批过一台设备,不会变成「以后都放行」。"""
    from core.autonomy_policy import get_grant_store

    await claim(api, code=(await invite(api))["code"])
    await click(api, grant="always")
    assert get_grant_store().check_key("pair:phone-1", "", "") is None


async def test_the_computer_client_keeps_asking_with_the_same_code(monkeypatch):
    from device_client import pairing

    monkeypatch.setattr(pairing.time, "sleep", lambda _s: None)
    replies = [{"pending": True}, {"pending": True}, {"success": True, "capability_token": "t"}]
    sent = []
    pairing.pair(
        "ABC123",
        "pc:9000",
        {"device_id": "mac-1"},
        post=lambda url, body: (sent.append(body["code"]), replies.pop(0))[1],
    )
    assert sent == ["ABC123"] * 3


async def test_installing_for_you_asks_before_it_starts(monkeypatch):
    from core.device_onboarding import join_paths, remote_install
    from core.device_onboarding.models import Candidate

    async def no(*_):
        return False, "你在面板上拒绝了"

    async def install(*_a, **_k):
        raise AssertionError("没点头就动手了")

    monkeypatch.setattr(pairing_consent, "ask_person", no)
    monkeypatch.setattr(remote_install, "install_and_pair", install)
    here = {"is_computer": True, "remote_login": True}
    cand = Candidate("c", "mdns", "k", name="书房电脑", addresses=["10.0.0.9"], properties=here)
    out = await join_paths.RemoteInstallPath().join(cand, {"username": "u", "password": "p"})
    assert "没有批准" in str(out.to_dict() if hasattr(out, "to_dict") else vars(out))


def test_hearing_its_own_broadcast_is_not_a_new_device(monkeypatch):
    from core.device_onboarding import service
    from core.lan_discovery import LanDiscovery

    seen = []
    monkeypatch.setattr(service.get_onboarding_service(), "observe", lambda obs: seen.append(obs.key))
    lan = LanDiscovery()
    for kind in ("_galaxy._tcp.local.", "_galaxy-aip3._tcp.local.", "_ssh._tcp.local."):
        lan.ingest_service(kind, f"local.{kind}", "127.0.0.1", 9000)
    assert seen == []
    lan.ingest_service("_galaxy-aip3._tcp.local.", "phone._galaxy-aip3._tcp.local.", "192.0.2.7", 9000)
    assert seen == ["phone._galaxy-aip3._tcp.local."]


# ── 同一个 Wi-Fi 里不用码:两边核对数字 ─────────────────────────────────────────


SECRET = "s" * 24


def nearby(api, ip="192.168.1.20", port=5000):
    """从局域网里某台机器来的请求。"""
    app = api._transport.app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, port)), base_url="http://pc")


async def test_on_the_same_wifi_no_code_is_needed_but_the_numbers_must_match(api):
    async with nearby(api) as phone:
        first = await claim(phone, ask=SECRET)
        assert first.status_code == 202 and "capability_token" not in first.json()
        number = first.json()["number"]
        card = await click(api)
        assert len(number) == 4 and number in card["context"]["what"] and card["context"]["verb"] == "接入"
        got = (await claim(phone, ask=SECRET)).json()
        assert got["success"] and got["capability_token"] and "number" not in got


async def test_the_number_comes_back_right_away(api, monkeypatch):
    monkeypatch.setattr(pairing_consent, "HOLD_S", 30)
    async with nearby(api) as phone:
        first = await asyncio.wait_for(claim(phone, ask=SECRET), 2)
        assert first.json()["number"]
        waiting = asyncio.ensure_future(claim(phone, ask=SECRET))
        await asyncio.sleep(0.05)
        await click(api)
        assert (await asyncio.wait_for(waiting, 2)).json()["success"]


async def test_only_the_one_that_asked_gets_the_token(api):
    async with nearby(api) as phone:
        await claim(phone, ask=SECRET)
        await click(api)
        # 同一台机器上另一个程序,知道设备号但拿不出那串随机数:重新算一次请求,重新问
        got = await claim(phone, ask="x" * 24)
        assert got.status_code == 202 and "capability_token" not in got.json()


@pytest.mark.parametrize("ip", ["8.8.8.8", "127.0.0.1", "100.64.0.9", "fd7a:115c:a1e0::9"])
async def test_from_anywhere_else_a_code_is_needed(api, ip):
    async with nearby(api, ip) as stranger:
        assert (await claim(stranger, ask=SECRET)).status_code == 403
    assert await cards(api) == []


async def test_what_a_proxy_passes_on_does_not_count_as_the_same_wifi(api):
    async with nearby(api) as proxy:
        body = {"device_id": "phone-1", "name": "x", "ask": SECRET}
        got = await proxy.post("/api/v1/pair/claim", json=body, headers={"X-Forwarded-For": "203.0.113.9"})
        assert got.status_code == 403


async def test_borrowing_a_trusted_device_id_still_asks(api):
    peer_trust.get_peer_trust_book().upsert("phone-1", trust="trusted")
    async with nearby(api) as phone:
        assert (await claim(phone, ask=SECRET)).status_code == 202
    assert len(await cards(api)) == 1


async def test_a_blocked_device_cannot_ask_and_a_short_secret_is_refused(api):
    peer_trust.get_peer_trust_book().upsert("phone-1", trust="blocked")
    async with nearby(api) as phone:
        assert (await claim(phone, ask=SECRET)).status_code == 403
        assert (await claim(phone, device_id="phone-2", ask="123456")).status_code == 400


async def test_pressing_connect_again_replaces_the_question(api):
    async with nearby(api) as phone:
        await claim(phone, ask=SECRET)
        await claim(phone, ask="z" * 24)
        await asyncio.sleep(0.05)
        assert len(await cards(api)) == 1
        assert (await claim(phone, ask=SECRET)).status_code == 403


async def test_nobody_can_flood_the_computer_with_questions(api):
    for i in range(pairing_consent.MAX_NEARBY):
        async with nearby(api, f"192.168.1.{30 + i}") as d:
            assert (await claim(d, device_id=f"d-{i}", ask=SECRET)).status_code == 202
    async with nearby(api, "192.168.1.99") as d:
        assert (await claim(d, device_id="d-99", ask=SECRET)).status_code == 429
    async with nearby(api) as phone:  # 一台反复来的,过了次数就先歇着
        codes = [(await claim(phone, ask=f"{i:024d}")).status_code for i in range(12)]
    assert codes[-1] == 429 and len(await cards(api)) <= pairing_consent.MAX_NEARBY
