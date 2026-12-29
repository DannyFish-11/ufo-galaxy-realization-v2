"""模型不够用时自己去找一家能接的:真的 HTTP 厂商、真的页面、真的选路。"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import multi_llm_router, spare_model, user_providers
from core.llm_adapters import OpenAIAdapter
from core.multi_llm_router import MultiLLMRouter, ProviderCircuitBreaker, ProviderConfig
from core.schedule import get_schedule, reset_schedule

ASK = [{"role": "user", "content": "你好"}]


@pytest.fixture
def vendors(monkeypatch, tmp_path):
    """一台机器上三家:``main``(自己配的)、``spare``(免费的)、``login``(换密钥)。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def _send(self, code, body):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self._send(200, server.balance)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            who = self.path.split("/")[1]
            server.asked.append((who, body))
            key = self.headers.get("Authorization", "")
            if who == "login":
                return self._send(200, {"key": "sk-good"} if body["code"] == "c1" else {})
            if who == "main" and server.main_empty:
                return self._send(402, {"error": {"message": "Insufficient Balance"}})
            if who == "spare" and (key != "Bearer sk-good" or body["model"] in server.no_tools and body.get("tools")):
                return self._send(401 if key != "Bearer sk-good" else 404, {})
            said = {"role": "assistant", "content": f"我是 {who} 的 {body['model']}"}
            self._send(200, {"choices": [{"message": said, "finish_reason": "stop"}]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.main_empty, server.no_tools, server.balance = [], True, set(), {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.root = f"http://127.0.0.1:{server.server_port}"

    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(user_providers, "STORE_FILE", tmp_path / "user_providers.json")
    monkeypatch.setattr(spare_model, "_desk", spare_model._Desk())
    monkeypatch.setattr(spare_model, "_EXCHANGE", f"{server.root}/login")
    monkeypatch.setattr(spare_model.OPENROUTER, "base_url", f"{server.root}/spare")
    keys = {}

    class Vault:
        set_credential = staticmethod(keys.__setitem__)
        get_credential = staticmethod(lambda k, *_a, **_k: keys.get(k))
        delete_credential = staticmethod(lambda k: keys.pop(k, None))

    monkeypatch.setattr("core.credential_vault.get_vault", lambda: Vault)
    reset_schedule()
    yield server
    reset_schedule()
    server.shutdown()
    server.server_close()


@pytest.fixture
def router(vendors, monkeypatch):
    """接上新的一家时整个路由重建;这里重建出来的是「自己配的 main + 用户端点」。"""
    router = MultiLLMRouter()

    async def rebuild():
        router.providers.clear(), router.adapters.clear(), router.circuit_breakers.clear()
        cfg = ProviderConfig("deepseek", "k", f"{vendors.root}/main", ["m"], "m")
        router.providers["deepseek"], router.adapters["deepseek"] = cfg, OpenAIAdapter(cfg)
        router._register_user_providers()
        for name in router.providers:
            router.circuit_breakers[name] = ProviderCircuitBreaker(name)

    asyncio.run(rebuild())
    monkeypatch.setattr(multi_llm_router, "refresh_llm_router", rebuild)
    router.rebuild = rebuild
    return router


@pytest.fixture
def page():
    app = FastAPI()
    app.include_router(spare_model.create_router())
    return TestClient(app, base_url="http://localhost", follow_redirects=False, client=("127.0.0.1", 50000))


def _ask(router):
    async def go():
        try:
            return await router.chat(ASK)
        finally:
            for adapter in router.adapters.values():
                await (await adapter._get_client()).aclose()

    return asyncio.run(go())


def _link(text):
    return urlsplit(re.search(r"http\S+ticket=[\w-]+", text)[0])


def test_when_nothing_works_the_reply_carries_a_way_out_and_it_works(vendors, router, page):
    said = _ask(router)
    assert said.provider == "none" and "deepseek 额度用完了" in said.content
    link = _link(said.content)
    assert _link(_ask(router).content) == link, "一直不行也只给同一页,不是每句话一个新网址"
    ticket = parse_qs(link.query)["ticket"][0]
    assert "可能拿去训练" in page.get(f"{link.path}?{link.query}").text

    bad = page.post(link.path, data={"ticket": ticket, "key": "sk-bad"})
    assert "没接上" in bad.text and "HTTP 401" in bad.text and user_providers.list_providers() == []

    assert "接上了" in page.post(link.path, data={"ticket": ticket, "key": "sk-good"}).text
    assert vendors.asked[-1][1]["tools"], "带着工具试过"
    answered = _ask(router)
    assert answered.content == "我是 spare 的 openrouter/free", "正在说的事接着办"
    assert page.post(link.path, data={"ticket": ticket, "key": "x"}).status_code == 403, "那一页用过就作废"

    vendors.main_empty = False
    asyncio.run(router.rebuild())
    assert _ask(router).content.startswith("我是 main"), "原来那家好了就回去"
    own = ProviderConfig("mine", "k", f"{vendors.root}/mine", ["x"], "x", source_type="user")
    router.providers["mine"] = own
    from core.multi_llm_router import TaskType
    from core.routing_tail import unlisted_available

    router.adapters["mine"], router.circuit_breakers["mine"] = OpenAIAdapter(own), ProviderCircuitBreaker("mine")
    spare = next(n for n, p in router.providers.items() if p.spare)
    assert spare not in router.cloud_provider_names()
    assert spare not in {d.provider for d in router.rank_brains_for_task(TaskType.GENERAL, limit=9)}
    order = unlisted_available(router, ["deepseek"], TaskType.GENERAL, 0.5, None)
    assert order[0] == "mine" and router.providers[order[-1]].spare, "人自己加的在前,临时找来的在最后"


def test_another_device_cannot_plug_in_its_own_account(vendors, router, page):
    link = _link(_ask(router).content)
    other = TestClient(page.app, base_url="http://localhost", client=("192.168.1.9", 50000))
    ticket = parse_qs(link.query)["ticket"][0]
    assert other.get(f"{link.path}?{link.query}").status_code == 403
    assert other.post(link.path, data={"ticket": ticket, "key": "sk-good"}).status_code == 403
    assert other.get(f"{link.path}/callback?state=x&code=c1").status_code == 403
    assert user_providers.list_providers() == []


def test_signing_in_on_the_web_needs_no_key_typed(vendors, router, page):
    link = _link(_ask(router).content)
    ticket = parse_qs(link.query)["ticket"][0]
    gone_to = urlsplit(page.post(link.path, data={"ticket": ticket, "login": "1"}).headers["location"])
    asked = parse_qs(gone_to.query)
    assert gone_to.netloc == "openrouter.ai" and asked["code_challenge_method"] == ["S256"]
    back = urlsplit(asked["callback_url"][0])
    assert "失效" in page.get(f"{back.path}?state=forged&code=c1").text
    assert user_providers.list_providers() == []
    assert "接上了" in page.get(f"{back.path}?{back.query}&code=c1").text
    assert vendors.asked[-2][1]["code_verifier"], "密钥由本机去换"
    assert "失效" in page.get(f"{back.path}?{back.query}&code=c1").text
    assert _ask(router).content.startswith("我是 spare")


OFFICIAL = {
    "name": "某云",
    "base_url": "https://api.some-cloud.com/v1",
    "docs_url": "https://docs.some-cloud.com/quickstart",
    "key_url": "https://console.some-cloud.com/keys",
    "models": ["free-a", "free-b"],
    "terms": "每天 100 次",
}


@pytest.fixture
def reads(monkeypatch):
    async def read_page(url):
        return "文档", "请求地址是 https://api.some-cloud.com/v1/chat/completions"

    monkeypatch.setattr("core.web_search.read_page", read_page)
    monkeypatch.setattr("nodes.common.url_guard.assert_url_allowed", lambda *_a, **_k: None)


def _offer(**changed):
    from core.web_search import dispatch_web_tool

    return asyncio.run(dispatch_web_tool("offer_model", {**OFFICIAL, **changed}))


def test_what_it_found_is_checked_before_anyone_sees_it(vendors, reads, page):
    link = _link(_offer()["result"]["url"])
    seen = page.get(f"{link.path}?{link.query}").text
    assert "some-cloud.com" in seen and "每天 100 次" in seen and "不在我认识的官方名单里" in seen
    for wrong, why in [
        ({"base_url": "http://api.some-cloud.com/v1"}, "https"),
        ({"base_url": "https://10.0.0.8/v1"}, "公网域名"),
        ({"key_url": "https://cheap-relay.top/keys"}, "不是同一家"),
        ({"base_url": "https://other.some-cloud.com/v1"}, "没有写"),
        ({"models": []}, "免费"),
    ]:
        out = _offer(**wrong)
        assert not out["success"] and why in out["error"], wrong


def test_only_the_free_models_that_take_tools_are_kept(vendors, router):
    vendors.no_tools = {"chat-only"}
    offer = spare_model.Offer("某云", f"{vendors.root}/spare", "https://x.com", ["chat-only", "free-b"], "")
    assert asyncio.run(spare_model.connect(offer, "sk-good")) == ""
    assert user_providers.routable_providers()[0].models() == ["free-b"]
    assert "HTTP 401" in asyncio.run(spare_model.connect(offer, "sk-bad"))
    assert _ask(router).content == "我是 spare 的 free-b", "换新密钥没成,原来那把照用"


def test_it_goes_looking_while_it_still_can_and_says_so_once(vendors, router):
    cfg = ProviderConfig("groq", "k", f"{vendors.root}/other", ["m"], "m")
    router.providers["groq"], router.adapters["groq"] = cfg, OpenAIAdapter(cfg)
    router.circuit_breakers["groq"] = ProviderCircuitBreaker("groq")
    for _ in range(3):
        assert _ask(router).provider == "groq"
        router.circuit_breakers["deepseek"].rests_until = 0
    (job,) = get_schedule().items()
    assert job["kind"] == "do" and "deepseek 的额度用完了" in job["what"] and "web__offer_model" in job["what"]
    get_schedule().cancel(job["id"])
    spare_model.running_out("deepseek", "的额度用完了", others_work=True)
    assert get_schedule().items() == [], "几天之内不重复说"

    offer = spare_model.Offer("某云", f"{vendors.root}/spare", "https://x.com", ["free-b"], "")
    asyncio.run(spare_model.connect(offer, "sk-good"))
    spare_model.running_out("qwen", "的额度用完了", others_work=True)
    assert get_schedule().items()[0]["kind"] == "remind", "备用的已经有了,不用再找"


def test_offline_is_not_a_reason_to_sign_up_anywhere(vendors):
    assert spare_model.way_out({"deepseek": "连不上"}) == ""


def test_running_low_is_judged_by_how_fast_it_goes():
    day, seen = 86400.0, []
    assert spare_model._days_left(seen, 10.0, 0.0) == float("inf"), "只看过一次,说不出还够几天"
    assert spare_model._days_left(seen, 8.0, day) == pytest.approx(4.0)
    assert spare_model._days_left(seen, 4.0, 2 * day) == pytest.approx(4 / 3)
    assert spare_model._days_left(seen, 50.0, 3 * day) == float("inf"), "充了值,从头算"
    assert spare_model._days_left(seen, 0.0, 4 * day) == 0.0


def test_the_balance_is_read_from_the_vendor(vendors, router, monkeypatch):
    monkeypatch.setattr(multi_llm_router, "get_llm_router", lambda: router)
    monkeypatch.setattr(spare_model, "_known_hosts", lambda: {"127.0.0.1"})
    monkeypatch.setattr(spare_model, "_root_of", lambda _url: vendors.root)
    vendors.balance = {"is_available": False, "balance_infos": []}
    assert asyncio.run(spare_model.check_balances()) == {"deepseek": 0.0}
    vendors.balance = {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "99.5"}]}
    assert asyncio.run(spare_model.check_balances()) == {}
