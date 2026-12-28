"""智能体自己能上网查:不用密钥,搜得到就给标题、网址、摘要,搜不到照实说。

搜索引擎的回答是假的(单元测试不联网),其余都是真代码:``ddgs`` 的解析、我们的归并、工具的派发。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core import web_search


def _tool(action, **args):
    return asyncio.run(web_search.dispatch_web_tool(action, args))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.setattr(web_search, "_bing_first", False)


@pytest.fixture
def engines(monkeypatch):
    """顶替出门的那一步:按网址给一页结果,没给的就是连不上。"""
    ddgs_http = pytest.importorskip("ddgs.http_client")
    from ddgs.exceptions import DDGSException

    pages, asked = {}, []

    def request(self, method, url, *_a, **_k):
        asked.append(url)
        for part, body in pages.items():
            if part in url:
                return type("R", (), {"status_code": 200, "text": body, "content": body.encode()})()
        raise DDGSException("ConnectError: 连不上")

    monkeypatch.setattr(ddgs_http.HttpClient, "request", request)
    return pages, asked


BING = """<html><body><ol><li class="b_algo"><h2><a href="https://example.com/a">上海天气</a></h2>
<p>今天多云,22 度</p></li></ol></body></html>"""


def test_the_model_always_has_the_two_tools_and_they_never_ask_first():
    from core import openclawd as oc
    from core.agent.toolbox import Toolbox
    from core.tool_permissions import get_tool_permission_checker

    tools = Toolbox([t for t in oc._MEMORY_BUILTIN_TOOLS]).tools
    names = {t["function"]["name"] for t in tools}
    assert {"web__search", "web__read"} <= names
    checker = get_tool_permission_checker()
    for name in ("web__search", "web__read"):
        assert not checker.check(name, {}).requires_confirmation, name


def test_the_agent_dispatches_it(monkeypatch):
    from core import openclawd as oc
    from core.tool_permissions import get_tool_permission_checker

    class Bare(oc.OpenClawd):
        def __init__(self):
            self._tool_permission_checker = get_tool_permission_checker()

    monkeypatch.setattr(web_search, "_free", lambda *a: [{"title": "T", "url": "https://u"}])
    out = asyncio.run(Bare()._dispatch_tool_call("web__search", {"query": "x"}))
    assert out == {"success": True, "result": [{"title": "T", "url": "https://u"}]}


def test_when_only_bing_answers_it_is_used_and_remembered(engines):
    pages, asked = engines
    pages["www.bing.com/search"] = BING
    (row,) = _tool("search", query="上海天气")["result"]
    assert row == {"title": "上海天气", "url": "https://example.com/a", "description": "今天多云,22 度"}
    first = len(asked)
    assert first > 1, "先问过别家"
    assert _tool("search", query="上海天气")["success"]
    assert len(asked) == first + 1, "下次直接问必应,不再干等一轮"


def test_nobody_answering_is_said_not_invented(engines):
    out = _tool("search", query="x")
    assert out["success"] is False and "没连上" in out["error"]


def test_with_a_brave_key_brave_goes_first_and_falls_back(monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    monkeypatch.setattr(web_search, "_free", lambda *a: [{"title": "别家", "url": "https://other"}])
    seen = {}

    def answer(url, headers, params, timeout):
        seen.update(url=url, token=headers["X-Subscription-Token"], q=params["q"])
        rows = [{"title": "<strong>T</strong>", "url": "https://u", "description": "D", "age": "2 days ago"}]
        return httpx.Response(200, json={"web": {"results": rows}}, request=httpx.Request("GET", url))

    monkeypatch.setattr(web_search.httpx, "get", answer)
    assert web_search.search("python", 3) == [
        {"title": "T", "url": "https://u", "description": "D", "published": "2 days ago"}
    ]
    assert seen == {"url": f"{web_search.BRAVE_URL}/web/search", "token": "k", "q": "python"}

    def refused(url, **_k):
        return httpx.Response(429, request=httpx.Request("GET", url))

    monkeypatch.setattr(web_search.httpx, "get", refused)
    assert web_search.search("python")[0]["title"] == "别家"


def test_bad_arguments_are_named():
    assert "没说" in _tool("search", query=" ")["error"]
    assert "tapes" in _tool("search", query="x", kind="tapes")["error"]
    assert "Unknown web action" in _tool("nope")["error"]


def test_a_long_page_is_read_in_parts_that_survive_the_result_limit(monkeypatch):
    text = "".join(f"第{i}句。" for i in range(2000))

    def client(**kw):
        page = f"<html><title>长文</title><body><p>{text}</p></body></html>"
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, html=page)), **kw)

    monkeypatch.setattr("nodes.common.url_guard.guarded_async_client", client)
    got, offset = "", 0
    while offset is not None:
        part = _tool("read", url="site.test/long", offset=offset)["result"]
        assert part["title"] == "长文" and part["url"] == "https://site.test/long"
        assert len(json.dumps(part, ensure_ascii=False)) < 4000, "超过 4000 字会被掐头去尾"
        got, offset = got + part["text"], part.get("next_offset")
    assert got.strip() == text


def test_inside_addresses_stay_closed():
    out = _tool("read", url="http://169.254.169.254/latest/meta-data")
    assert out["success"] is False and "拒绝访问" in out["error"]
