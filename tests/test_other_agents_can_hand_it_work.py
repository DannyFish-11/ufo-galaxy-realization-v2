"""别的智能体经 MCP / A2A 来找它做事(core/outside_agents.py、core/routes/outside.py)。

门是真的:真 uvicorn、两家官方客户端。主循环换成可控的替身 —— 要看的是门怎么认人、怎么等、怎么停。
"""

from __future__ import annotations

import asyncio
import re
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from core import outside_agents as oa

pytest.importorskip("mcp")


class Loop:
    """替身主循环:「慢」一直做到被停,别的话照样学舌。"""

    def __init__(self):
        self.heard, self.stopped = [], False

    async def handle_request(self, message, *, source, session_id):
        self.heard.append((source, session_id, message))
        try:
            await asyncio.sleep(60 if "慢" in message else 0)
        except asyncio.CancelledError:
            self.stopped = True
            raise
        return {"success": True, "response": "收到:" + message.split("\n")[-1]}


@pytest.fixture()
def door(tmp_path, monkeypatch):
    from core.capability_token import reset_revoked_cache
    from core.routes import outside

    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GALAXY_API_TOKEN", "owner-token-0123456789")
    reset_revoked_cache()
    loop = Loop()
    monkeypatch.setattr("core.desktop_presence_runtime.get_desktop_presence_runtime", lambda: loop)
    monkeypatch.setattr(oa, "_desk", None)
    monkeypatch.setattr(oa, "HOLD_S", 0.3)
    monkeypatch.setattr(oa.Desk.say, "__defaults__", ("", 0.3))
    monkeypatch.setattr(oa.Desk.look, "__defaults__", (0.3,))
    app = FastAPI()
    app.include_router(outside.create_router())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    loop.url = f"http://127.0.0.1:{port}"
    yield loop
    server.should_exit = True
    thread.join(10)
    reset_revoked_cache()


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _mcp(door, token, *calls):
    """按顺序调几次工具,交回每次的结果(出错的是一句话)。"""
    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        out = []
        async with httpx2.AsyncClient(headers=_headers(token), trust_env=False, timeout=20) as http:
            async with Client(streamable_http_client(door.url + "/mcp", http_client=http)) as client:
                for name, args in calls:
                    got = await client.call_tool(name, args)
                    out.append(got.content[0].text if got.is_error else got.structured_content)
        return out

    return asyncio.run(go())


def test_an_mcp_client_talks_follows_and_stops(door):
    cursor = oa.grant("cursor")
    said, again, slow, stopped = _mcp(
        door, cursor, ("send", {"text": "几点了"}), ("read", {}), ("send", {"text": "慢慢做"}), ("stop", {})
    )
    assert said["text"] == "收到:几点了" and not said["working"]
    assert again == said, "重看一遍还是全的"
    assert slow["working"] and slow["conversation"] == said["conversation"], "攥久了先回来,接着的是同一段"
    assert door.stopped and not stopped["working"] and "已停下" in stopped["text"]
    source, session, message = door.heard[0]
    assert source == "outside_agent" and session.startswith("outside:cursor:") and "cursor" in message


def test_what_it_was_asked_stays_out_of_the_persons_own_conversation(door):
    from core.conversation_mainline import SIDE_SESSION_PREFIXES
    from core.presence_line import decide_presence_line

    assert oa.SESSION_PREFIX in SIDE_SESSION_PREFIXES
    assert not decide_presence_line(oa.SOURCE, None).host_bound, "不进桌面三态、不在电脑上念"


def test_each_agent_sees_only_its_own_and_can_be_cut_off(door):
    a, b = oa.grant("a"), oa.grant("b")
    (mine,) = _mcp(door, a, ("send", {"text": "秘密"}))
    (other,) = _mcp(door, b, ("read", {"conversation": mine["conversation"]}))
    assert "No such conversation" in other

    def knock(token):
        return httpx.post(door.url + "/a2a", headers=_headers(token), json={}, trust_env=False).status_code

    assert knock(a) == 200 and knock("owner-token-0123456789") == 200
    assert knock("wrong") == 401 and knock(".") == 401
    newer = oa.grant("a")
    assert knock(a) == 401 and knock(newer) == 200, "重发一把,旧的作废"
    assert oa.revoke("a") and knock(newer) == 401 and knock(b) == 200
    from core.auth import verify_api_token

    assert not verify_api_token(b), "这把令牌打不开别的接口"


def test_an_a2a_agent_reads_the_card_and_gets_an_answer(door):
    pytest.importorskip("a2a")
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.helpers.proto_helpers import get_artifact_text, new_text_message
    from a2a.types.a2a_pb2 import CancelTaskRequest, Role, SendMessageConfiguration, SendMessageRequest, TaskState

    async def go():
        async with httpx.AsyncClient(headers=_headers(oa.grant("peer")), trust_env=False, timeout=20) as http:
            card = await A2ACardResolver(http, door.url).get_agent_card()
            client = ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create(card)

            async def ask(text, **config):
                message = new_text_message(text, role=Role.ROLE_USER)
                request = SendMessageRequest(message=message, configuration=SendMessageConfiguration(**config))
                return [e async for e in client.send_message(request)][-1].task

            done = await ask("几点了")
            slow = await ask("慢慢做", return_immediately=True)
            for _ in range(100):
                if len(door.heard) == 2:
                    break
                await asyncio.sleep(0.05)
            return card, done, await client.cancel_task(CancelTaskRequest(id=slow.id))

    card, done, stopped = asyncio.run(go())
    assert card.supported_interfaces[0].url == door.url + "/a2a"
    assert done.status.state == TaskState.TASK_STATE_COMPLETED
    assert get_artifact_text(done.artifacts[0]) == "收到:几点了"
    assert stopped.status.state == TaskState.TASK_STATE_CANCELED and door.stopped


def test_the_token_is_shown_on_the_page_and_never_to_the_model(door):
    from core.device_onboarding.agent_tools import _invite

    offered = _invite({"kind": "agent", "name": "Claude Code"})
    path = re.search(r"/api/v1/outside-agents/claude-code/connect\?ticket=([\w-]+)", offered["url"])
    assert path and oa.granted() == {}, "人还没点,什么都没发"
    url = door.url + path.group(0)
    assert "允许" in httpx.get(url, trust_env=False).text
    page = httpx.post(url, data={"ticket": path.group(1)}, trust_env=False).text
    token = re.search(r"Bearer ([\w.\-]+)", page).group(1)
    assert oa.caller_of(f"Bearer {token}") == "claude-code" and list(oa.granted()) == ["claude-code"]
    assert httpx.post(url, data={"ticket": path.group(1)}, trust_env=False).status_code == 403, "只能点一次"
