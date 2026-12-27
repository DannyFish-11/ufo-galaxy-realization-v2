"""扫得到的和接得了的是同一张表;一条接法不通自动换下一条;同一台设备只列一次;Home Assistant 登录一次。"""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest

from core import lan_services
from core.device_onboarding import drivers, ha_client, ha_login, join_paths
from core.device_onboarding.models import HumanStep, JoinOutcome
from core.device_onboarding.service import get_onboarding_service, reset_onboarding_service
from core.lan_discovery import LanDiscovery


@pytest.fixture
def plane(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_ONBOARDING_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("GALAXY_STATE_DIR", str(tmp_path))
    for k in ("HOME_ASSISTANT_URL", "HOME_ASSISTANT_TOKEN", "GALAXY_ONBOARDING_AUTO"):
        monkeypatch.delenv(k, raising=False)
    reset_onboarding_service()
    drivers.reset_driver_book()
    yield get_onboarding_service()
    reset_onboarding_service()
    drivers.reset_driver_book()


def see(service, name, ip, port=80, **txt):
    LanDiscovery().ingest_service(f"{service}.local.", f"{name}.{service}.local.", ip, port, txt)


def listed(plane):
    return {c["name"]: c for c in plane.overview()["candidates"]}


@pytest.mark.parametrize("row", [r for r in lan_services.MDNS if r.ha], ids=lambda r: r.service)
def test_whatever_we_can_join_we_also_listen_for(plane, row):
    assert f"{row.service}.local." in lan_services.service_types()
    see(row.service, "X", "192.168.1.9")
    (cand,) = plane.overview()["candidates"]
    assert cand["join_path"] and cand["properties"]["label"] == row.label
    assert cand["aip_device_type"] != "unknown"


def test_the_name_a_person_gave_it_is_the_one_shown(plane):
    see("_googlecast._tcp", "Chromecast-9f3ab2", "192.168.1.5", fn="客厅电视", md="Chromecast")
    assert "客厅电视" in listed(plane)


def test_a_tv_that_announces_itself_three_ways_is_one_row(plane, monkeypatch):
    from core.device_onboarding import conversation

    said = []
    monkeypatch.setattr(conversation, "note_new_candidate", lambda name, how: said.append(name))
    see("_googlecast._tcp", "cast-1", "192.168.1.5", fn="客厅电视")
    see("_airplay._tcp", "客厅电视", "192.168.1.5")
    see("_androidtvremote2._tcp", "BRAVIA", "192.168.1.5")
    (row,) = plane.overview()["candidates"]
    assert row["properties"]["label"] == "安卓电视"
    assert len(said) == 1, "同一台设备只在对话里说一次"
    plane.ignore(row["candidate_id"])
    assert plane.overview()["candidates"] == []


def test_a_bridge_that_speaks_for_many_things_is_not_merged(plane):
    see("_hap._tcp", "台灯", "192.168.1.6")
    see("_hap._tcp", "插座", "192.168.1.6")
    assert set(listed(plane)) == {"台灯", "插座"}


def test_something_never_seen_going_away_is_not_a_new_row(plane):
    LanDiscovery().service_removed("_hue._tcp.local.", "没见过._hue._tcp.local.")
    assert plane.overview()["candidates"] == []


def test_txt_cannot_claim_to_be_a_computer_we_could_log_in_to(plane):
    see("_googlecast._tcp", "X", "192.168.1.7", is_computer="1", remote_login="1", service_type="_ssh._tcp.local.")
    (cand,) = plane.overview()["candidates"]
    assert cand["join_path"] == "via_home_assistant" and cand["properties"]["remote_login"] is False


class _Way(join_paths.JoinPath):
    human_step = HumanStep.APPROVE

    def __init__(self, name, outcome, log):
        self.name, self.outcome, self.log = name, outcome, log

    def can_handle(self, cand):
        return True

    async def join(self, cand, inputs):
        self.log.append((self.name, dict(inputs)))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.fixture
def ways(plane, monkeypatch):
    log = []

    def use(*pairs):
        monkeypatch.setattr(join_paths, "_REGISTRY", [_Way(n, o, log) for n, o in pairs])
        see("_shelly._tcp", "插座", "192.168.1.8")
        return plane.overview()["candidates"][0]["candidate_id"]

    return use, log


def test_when_one_way_fails_the_next_is_tried(plane, ways):
    use, log = ways
    cid = use(("a", JoinOutcome.fail("甲不通")), ("b", RuntimeError("坏了")), ("c", JoinOutcome(kind="joined")))
    out = asyncio.run(plane.join(cid))
    assert [n for n, _ in log] == ["a", "b", "c"] and out["outcome"]["kind"] == "joined"


def test_when_none_works_it_says_what_each_one_lacked(plane, ways):
    use, _ = ways
    out = asyncio.run(plane.join(use(("a", JoinOutcome.fail("甲不通")), ("b", JoinOutcome.fail("乙没装")))))
    assert not out["success"] and out["outcome"]["error"] == "甲不通;乙没装"


def test_after_the_person_fills_it_in_it_goes_on_from_that_step(plane, ways):
    use, log = ways
    ask = JoinOutcome.ask(HumanStep.PHYSICAL_CODE, "要码", inputs=[{"name": "pin"}], flow_id="f-1")
    cid = use(("a", JoinOutcome.fail("甲不通")), ("b", ask), ("c", JoinOutcome(kind="joined")))
    assert asyncio.run(plane.join(cid))["outcome"]["needs"]["what"] == "要码"
    log.clear()
    asyncio.run(plane.join(cid, {"pin": "1234"}))
    assert log == [("b", {"pin": "1234", "flow_id": "f-1"})]


def test_what_a_person_types_is_sent_in_the_type_the_form_asks_for():
    fields = [
        {"name": "port", "type": "integer"},
        {"name": "ssl", "type": "boolean"},
        {"name": "host", "type": "string"},
    ]
    given = {"port": "8123", "ssl": "false", "host": "10.0.0.2", "note": ""}
    assert join_paths._typed(fields, given) == {"port": 8123, "ssl": False, "host": "10.0.0.2"}


# ── 已装的工具 ────────────────────────────────────────────────────────────────


class _Gateway:
    def __init__(self, *tools):
        self.tools = tools

    async def list_all_tools(self):
        return self.tools


def _tool(name, description="", takes=("device", "action", "params")):
    from types import SimpleNamespace

    schema = {"type": "object", "properties": {k: {} for k in takes}}
    return SimpleNamespace(name=name, description=description, server_name="", input_schema=schema)


@pytest.mark.parametrize(
    "tools, kind",
    [
        ((_tool("shelly_plug", "Shelly plugs"),), "joined"),
        ((_tool("shelly_a"), _tool("shelly_b")), "needs_human"),  # 说不准用哪个:让人挑
        ((_tool("shelly_state", takes=("host",)),), "failed"),  # 不收 {device, action},绑上也调不动
        ((_tool("lights", "any 插座 device"),), "failed"),  # 只有名字、大类对上,不算
        ((), "failed"),
    ],
)
def test_an_installed_tool_is_used_only_when_it_surely_fits(plane, monkeypatch, tools, kind):
    from core import mcp_gateway

    monkeypatch.setattr(mcp_gateway, "get_mcp_gateway", lambda: _Gateway(*tools))
    see("_shelly._tcp", "插座", "192.168.1.8")
    cand = next(iter(plane.candidates.values()))
    out = asyncio.run(drivers.InstalledToolPath().join(cand, {}))
    assert out.kind == kind
    if kind == "needs_human":
        assert out.needs["inputs"][0]["options"] == ["shelly_a", "shelly_b"]
        assert (
            asyncio.run(drivers.InstalledToolPath().join(cand, {"tool": "shelly_b"})).member.bridge_id == "mcp:shelly_b"
        )


# ── Home Assistant 登录一次 ───────────────────────────────────────────────────


def _hub():
    see(
        "_home-assistant._tcp", "Home", "192.168.1.2", 8123, location_name="我的家", internal_url="http://ha.local:8123"
    )


def test_the_hub_found_on_the_network_is_offered_for_sign_in(plane):
    _hub()
    out = asyncio.run(plane.join(listed(plane)["我的家"]["candidate_id"]))
    url = urlsplit(out["outcome"]["needs"]["url"])
    q = parse_qs(url.query)
    assert url.netloc == "192.168.1.2:8123" and url.path == "/auth/authorize"
    assert q["redirect_uri"][0].startswith(q["client_id"][0])  # HA 只认同一个主机上的回调


def test_an_appliance_that_needs_the_hub_sends_you_to_sign_in_then_goes_on(plane, monkeypatch):
    see("_shelly._tcp", "插座", "192.168.1.8")
    cid = listed(plane)["插座"]["candidate_id"]
    assert "没找到它" in asyncio.run(plane.join(cid))["outcome"]["needs"]["what"]
    _hub()
    assert "/auth/authorize?" in asyncio.run(plane.join(cid))["outcome"]["needs"]["url"]
    went_on = []

    async def join(candidate_id, inputs=None):
        went_on.append(candidate_id)

    monkeypatch.setattr(plane, "join", join)

    async def signed_in():
        plane.home_assistant_connected(cid)
        await asyncio.sleep(0)

    asyncio.run(signed_in())
    assert went_on == [cid] and list(listed(plane)) == ["插座"]


@pytest.mark.parametrize("state", ["", "编的"])
def test_a_return_we_did_not_start_is_refused(state):
    with pytest.raises(ha_client.HAUnavailable):
        asyncio.run(ha_login.finish("code", state))


def test_a_state_works_once(monkeypatch):
    url = ha_login.login_url("http://127.0.0.1:9")
    state = parse_qs(urlsplit(url).query)["state"][0]
    for _ in range(2):
        with pytest.raises(ha_client.HAUnavailable) as e:
            asyncio.run(ha_login.finish("code", state))
    assert "失效" in e.value.reason


# ── UPnP 说明书 ───────────────────────────────────────────────────────────────


def test_a_upnp_description_is_only_fetched_from_the_device_itself():
    from core.device_onboarding.sources import ssdp_description

    assert ssdp_description("http://10.0.0.1/secret", "192.168.1.9") == {}
    assert ssdp_description("file:///etc/passwd", "") == {}


# ── 换了网络 ─────────────────────────────────────────────────────────────────


def test_after_changing_networks_it_listens_again_and_drops_the_old_room(plane, monkeypatch):
    d = LanDiscovery()
    listens = []
    monkeypatch.setattr(d, "_listen", lambda: listens.append(1))
    d.ingest_service("_hue._tcp.local.", "灯桥._hue._tcp.local.", "192.168.1.9", 443, {})
    assert listed(plane)["灯桥"]["present"]
    d._listen_again()
    assert listens and not listed(plane)["灯桥"]["present"]


def test_an_address_change_is_noticed(monkeypatch):
    import threading

    from core import lan_address

    seen = iter([["192.168.1.5"], ["192.168.1.5"]])
    monkeypatch.setattr(lan_address, "_own_addresses", lambda real_only=False: next(seen, ["10.1.1.7"]))
    told = threading.Event()
    stop = lan_address.on_address_change(told.set, every_s=0.01)
    assert told.wait(2)
    stop()


@pytest.mark.parametrize(
    "routed, real, said",
    [
        ("198.18.0.1", ["192.168.1.5"], "192.168.1.5"),  # 代理软件的虚拟网卡接管了默认路由
        ("192.168.1.8", ["192.168.1.5"], "192.168.1.8"),  # 正常的:选路选到哪个就是哪个
        ("203.0.113.7", [], "203.0.113.7"),  # 只有公网地址的服务器
    ],
)
def test_the_address_given_to_phones_is_one_they_can_reach(monkeypatch, routed, real, said):
    from core import lan_address

    monkeypatch.setattr(lan_address, "_probe", lambda target: routed)
    monkeypatch.setattr(lan_address, "_own_addresses", lambda real_only=False: real)
    assert lan_address.detect_lan_ip() == said


def test_virtual_adapters_are_not_the_room(monkeypatch):
    from types import SimpleNamespace

    import ifaddr

    from core import lan_address

    def nic(name, ip):
        return SimpleNamespace(name=name, nice_name=name, ips=[SimpleNamespace(ip=ip, is_IPv4=True)])

    nics = [
        nic("vEthernet (WSL) Hyper-V Virtual", "172.20.0.1"),
        nic("Meta Tunnel", "198.18.0.1"),
        nic("Wi-Fi", "192.168.1.5"),
    ]
    monkeypatch.setattr(ifaddr, "get_adapters", lambda: nics)
    assert lan_address._own_addresses(real_only=True) == ["192.168.1.5"]
