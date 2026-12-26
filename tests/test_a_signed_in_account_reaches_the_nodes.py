"""登录过的外部账号,节点真的用得上(core/oauth_connectors.py、core/connect_page.py、core/google_account.py)。

此前登录得来的令牌只存在文件里:面板写着「已连接」,节点读的却是环境变量,照样说没配;Google 的令牌一小时过期也没人续。
外部服务在 HTTP 传输那一层接住:地址、头、正文都是真发出去的那一份。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


class World:
    """外面那些服务。记下每个请求,按「方法 主机+路径」回答。"""

    def __init__(self):
        self.answers, self.seen = {}, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in ("127.0.0.1", "localhost"):
            raise httpx.ConnectError("这台机器上没有单独起着的节点", request=request)
        self.seen.append(request)
        body = self.answers.get(f"{request.method} {request.url.host}{request.url.path}")
        if callable(body):
            body = body(request)
        return httpx.Response(200 if body is not None else 404, json=body if body is not None else {"error": "?"})

    def last(self) -> httpx.Request:
        return self.seen[-1]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    from core import oauth_connectors as oc

    for name in (*oc.TOKEN_ENV.values(), "SMTP_USER", "SMTP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oc, "_STORE", tmp_path / "oauth.json")
    it = World()

    async def go_async(_self, request):
        await request.aread()
        return it(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", go_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _self, request: (request.read(), it(request))[1])
    return it


def _page_client():
    from core.routes.nodes import create_oauth_router

    app = FastAPI()
    app.include_router(create_oauth_router())
    return TestClient(app, follow_redirects=False)


def _invoke(node, action, params=None):
    from core.node_tools import dispatch_nodes_tool

    return asyncio.run(dispatch_nodes_tool("invoke", {"node": node, "action": action, "params": params or {}}))


def _path(url):
    parts = urlparse(url)
    return f"{parts.path}?{parts.query}", parse_qs(parts.query)["ticket"][0]


def test_the_page_is_on_the_port_the_backend_really_uses(world, monkeypatch):
    from core.oauth_connectors import connect_url

    monkeypatch.setenv("GALAXY_GATEWAY_PORT", "36207")  # main.py --port 写的就是这个
    assert urlparse(connect_url("github")).port == 36207


def test_an_unconnected_node_hands_out_a_page_and_works_right_after(world):
    world.answers["GET api.github.com/user"] = {"login": "mona"}
    world.answers["GET api.github.com/user/repos"] = [{"full_name": "mona/private"}]

    refused = _invoke("Node_11_GitHub", "repos_list")
    assert not refused["success"] and refused["sign_in"]["service"] == "GitHub"
    path, ticket = _path(refused["sign_in"]["url"])

    web = _page_client()
    assert "贴一个访问令牌" in web.get(path).text
    done = web.post(path, data={"ticket": ticket, "token": "ghp_ok"})
    assert "已连接(mona)" in done.text
    assert "失效" in web.get(path).text, "用过的网址不能再用"

    got = _invoke("Node_11_GitHub", "repos_list")
    assert got["success"], got
    assert got["result"]["repos"] == [{"full_name": "mona/private"}]
    assert world.last().headers["authorization"] == "Bearer ghp_ok"

    from core.github_addon_fetch import get_token

    assert get_token() == "ghp_ok", "装 GitHub 项目也用同一份登录"


def test_a_token_the_service_does_not_know_is_not_kept(world):
    from core import oauth_connectors as oc

    world.answers["POST slack.com/api/auth.test"] = world.answers["GET slack.com/api/auth.test"] = {
        "ok": False,
        "error": "invalid_auth",
    }
    path, ticket = _path(oc.connect_url("slack"))
    page = _page_client().post(path, data={"ticket": ticket, "token": "nope"})
    assert "invalid_auth" in page.text and oc.token_for("slack") == ""


def test_the_page_needs_its_ticket_and_escapes_what_it_shows(world):
    web = _page_client()
    assert web.post("/api/v1/connectors/github/connect", data={"token": "x"}).status_code == 403
    assert "<script>x" not in web.get("/api/v1/connectors/github/connect?ticket=<script>x").text
    from core.oauth_connectors import handle_callback

    stray = asyncio.run(handle_callback("github", "someone-elses-code", ""))
    assert not stray["ok"], "没发起过登录就来的回调不认"


def _google(world, monkeypatch):
    """在连接页上填自建应用 → 跳去 Google → 回调换令牌。"""
    from core import oauth_connectors as oc

    world.answers["GET www.googleapis.com/oauth2/v3/userinfo"] = {"email": "me@x.org"}
    world.answers["POST oauth2.googleapis.com/token"] = lambda req: (
        {"access_token": "g-2", "expires_in": 3600}
        if b"grant_type=refresh_token" in req.content
        else {"access_token": "g-1", "refresh_token": "r-1", "expires_in": 3600}
    )
    path, ticket = _path(oc.connect_url("google"))
    web = _page_client()
    away = web.post(path, data={"ticket": ticket, "client_id": "id", "client_secret": "sec"})
    assert away.status_code == 303 and away.headers["location"].startswith("https://accounts.google.com/")
    state = parse_qs(urlparse(away.headers["location"]).query)["state"][0]
    assert "已连接(me@x.org)" in web.get(f"/api/v1/connectors/google/callback?code=c&state={state}").text
    return oc


def test_google_mail_goes_through_the_account_and_the_token_renews_itself(world, monkeypatch):
    oc = _google(world, monkeypatch)
    stored = json.loads(oc._STORE.read_text())
    stored["google"]["expires_at"] = time.time() - 5  # 过了一小时
    oc._STORE.write_text(json.dumps(stored))
    world.answers["POST gmail.googleapis.com/gmail/v1/users/me/messages/send"] = {"id": "m1"}

    mail = importlib.import_module("nodes.Node_16_Email.main")
    asyncio.run(mail.email_manager.send_email(["a@x.org"], "你好", "正文", bcc=["b@x.org"]))
    sent = world.last()
    assert sent.headers["authorization"] == "Bearer g-2", "过期的先续再用"
    raw = base64.urlsafe_b64decode(json.loads(sent.content)["raw"]).decode()
    assert "To: a@x.org" in raw and "Bcc: b@x.org" in raw
    assert json.loads(oc._STORE.read_text())["google"]["refresh_token"] == "r-1", "续期回答里没有新的,旧的照留"


def test_a_login_the_service_revoked_asks_to_sign_in_again(world, monkeypatch):
    oc = _google(world, monkeypatch)
    stored = json.loads(oc._STORE.read_text())
    stored["google"]["expires_at"] = 0
    oc._STORE.write_text(json.dumps(stored))
    world.answers["POST oauth2.googleapis.com/token"] = {"error": "invalid_grant"}
    assert oc.sign_in_needed(16)["service"].startswith("Google")
    assert oc.sign_in_needed(123) is None, "日历没登录也能用本机的"
    assert next(c for c in oc.list_connectors()["connectors"] if c["service"] == "google")["status"] == "expired"


def test_inbox_can_be_read(world, monkeypatch):
    _google(world, monkeypatch)
    base = "GET gmail.googleapis.com/gmail/v1/users/me/messages"
    text = base64.urlsafe_b64encode("明天见".encode()).decode().rstrip("=")
    world.answers[base] = {"messages": [{"id": "m1"}]}
    world.answers[f"{base}/m1"] = {
        "labelIds": ["UNREAD"],
        "snippet": "明天",
        "payload": {
            "headers": [{"name": "From", "value": "a@x.org"}, {"name": "Subject", "value": "约"}],
            "mimeType": "multipart/alternative",
            "parts": [{"mimeType": "text/plain", "body": {"data": text}}],
        },
    }
    listed = _invoke("16", "list_messages", {"query": "is:unread"})
    assert listed["success"], listed
    assert listed["result"]["messages"][0] == {
        "id": "m1", "from": "a@x.org", "subject": "约", "snippet": "明天", "unread": True,
    }  # fmt: skip
    assert _invoke("16", "read_message", {"message_id": "m1"})["result"]["message"]["body"] == "明天见"


def test_calendar_writes_to_google_and_still_shows_the_local_events(world, monkeypatch, tmp_path):
    cal = importlib.import_module("nodes.Node_123_Calendar.main")
    monkeypatch.setattr(cal, "CALENDAR_FILE", str(tmp_path / "cal.json"))
    monkeypatch.setattr(cal, "calendar_manager", cal.CalendarManager())
    told = {}
    monkeypatch.setattr(
        cal,
        "get_schedule",
        lambda: type("S", (), {"cancel": lambda s, i: None, "add": lambda s, w, **k: told.update(k)})(),
    )
    day = "2030-01-02"

    def make(title, hour):
        fields = {"title": title, "start_time": f"{day}T{hour:02}:00:00", "end_time": f"{day}T{hour + 1:02}:00:00"}
        return asyncio.run(cal.create_event(cal.CreateEventRequest(**fields)))

    make("本机的", 9)
    _google(world, monkeypatch)
    kept = []
    url = "www.googleapis.com/calendar/v3/calendars/primary/events"

    def created(request):
        kept.append({"id": "g1", **json.loads(request.content)})
        return kept[-1]

    world.answers[f"POST {url}"] = created
    world.answers[f"GET {url}"] = lambda _r: {"items": kept}
    event = make("牙医", 15)
    assert event.id == "g1" and told["id"] == "event:g1", "写进 Google,提醒仍由本机到点说"
    assert re.match(rf"{day}T15:00:00[+-]\d\d:\d\d$", kept[0]["start"]["dateTime"]), "要带时区"

    from datetime import datetime

    span = datetime(2030, 1, 2), datetime(2030, 1, 3)
    assert [e.title for e in asyncio.run(cal.list_events(*span))["events"]] == ["本机的", "牙医"]
    clash = asyncio.run(cal.check_conflicts(datetime(2030, 1, 2, 15, 30), datetime(2030, 1, 2, 16)))
    assert [e.title for e in clash["conflicts"]] == ["牙医"]


def test_slack_needs_no_extra_package(world):
    world.answers["GET slack.com/api/auth.test"] = {"ok": True, "team": "T"}
    world.answers["POST slack.com/api/conversations.list"] = {"ok": True, "channels": [{"id": "C1", "name": "all"}]}
    from core.oauth_connectors import save_pasted_token

    assert asyncio.run(save_pasted_token("slack", "xoxb-1"))["account"] == "T"
    got = _invoke("Node_10_Slack", "list_channels")
    assert got["success"], got
    assert got["result"]["channels"][0]["name"] == "all"
    assert world.last().headers["authorization"] == "Bearer xoxb-1"
