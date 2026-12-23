"""设备对着**真的后端**走一遍:真的 ``main.py --backend`` 进程、真的配对、真的 WebSocket。

别的设备用例多半自己拼一个只挂了设备入口的小 app,或者把 ``handle_request`` 换成替身 —— 手机说一句话会让
整个请求死在参数错误上、报错又被当成屏幕操作目标发回手机,这样的错它们一条都看不见(2026-12 真跑才看见)。
这里只替掉一处:大模型换成本机上的一个假服务(按 OpenAI 的 chat/completions 说话),其余全是产品代码。

后端跑在工作树的一份拷贝里:它启动时会往自己的目录写 ``.env``、密钥和撤销表。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect as _ws_connect
from websockets.exceptions import ConnectionClosed

ROOT = Path(__file__).resolve().parents[2]
OWNER = "real-backend-owner-token-0123456789"
ANSWER = "现在是下午三点。"
UNAUTHENTICATED = 4401

pytestmark = [
    pytest.mark.timeout(240),  # 第一条要等后端起来
    pytest.mark.skipif(os.name == "nt", reason="用例只在 POSIX 上起后端进程"),
]


class _Model(BaseHTTPRequestHandler):
    """假大模型,像中转站那样只有 chat/completions。

    平时答 ANSWER;话里带 SLOW 的头一次慢 6 秒;带 BOOM 就 500;带 PHONETASK 就按 ``steps`` 一步步调手机。
    """

    asked: list = []
    steps: list = []
    tools_seen: list = []
    slept = False

    def do_GET(self):  # noqa: N802
        self._json(200, {"object": "list", "data": [{"id": "gpt-4o", "object": "model"}]})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path.endswith("/responses"):
            return self._json(404, {"error": {"message": "Invalid URL (POST /v1/responses)"}})
        said = json.dumps([m for m in body.get("messages", []) if m.get("role") == "user"], ensure_ascii=False)
        type(self).asked.append(said)
        if "BOOM" in said:
            return self._json(500, {"error": {"message": "model exploded", "type": "server_error"}})
        if "SLOW" in said and not type(self).slept:
            type(self).slept = True
            time.sleep(6)
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        base = {"id": "x", "created": 1, "model": body.get("model", "gpt-4o")}
        message = {"role": "assistant", "content": ANSWER}
        if "PHONETASK" in said and body.get("tools"):
            type(self).tools_seen.append([t["function"]["name"] for t in body["tools"]])
            results = [m["content"] for m in body["messages"] if m.get("role") == "tool"]
            if len(results) < len(self.steps):
                args = dict(self.steps[len(results)])
                tool = args.pop("tool", "devices__invoke")
                args = json.dumps(args, ensure_ascii=False)
                call = {"id": f"c{len(results)}", "type": "function"}
                call["function"] = {"name": tool, "arguments": args}
                message = {"role": "assistant", "content": None, "tool_calls": [call]}
            else:
                message["content"] = "办完了:" + " / ".join(results)
        if message.get("tool_calls") or not body.get("stream"):
            why = "tool_calls" if message.get("tool_calls") else "stop"
            choice = {"index": 0, "message": message, "finish_reason": why}
            return self._json(200, {**base, "object": "chat.completion", "choices": [choice], "usage": usage})
        chunk = {**base, "object": "chat.completion.chunk"}
        first = {"index": 0, "delta": message, "finish_reason": None}
        last = {"index": 0, "delta": {}, "finish_reason": "stop"}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part in ({**chunk, "choices": [first]}, {**chunk, "choices": [last], "usage": usage}):
            self.wfile.write(f"data: {json.dumps(part, ensure_ascii=False)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def _json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _copy_worktree(dest: Path) -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    for name in filter(None, listed.split("\0")):
        src = ROOT / name
        if name.startswith(("tests/", "docs/")) or not src.is_file():
            continue
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    home = tmp_path_factory.mktemp("backend")
    _copy_worktree(home / "app")
    model = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GALAXY_") and not k.endswith("_API_KEY")}
    env.pop("PYTEST_CURRENT_TEST", None)
    env.update(
        GALAXY_API_TOKEN=OWNER,
        GALAXY_DATA_DIR=str(home / "data"),
        GALAXY_SKIP_DESKTOP_SURFACE="1",
        GALAXY_SKIP_ELECTRON="1",
        GALAXY_AIP_TCP_PORT=str(_free_port()),
        GALAXY_AIP_UDP_PORT=str(_free_port()),
        GALAXY_MESH_PORT=str(_free_port()),
        OPENAI_API_KEY="sk-test-local-000000000000000000000000",
        OPENAI_API_BASE=f"http://127.0.0.1:{model.server_port}/v1",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    log = home / "backend.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen(
            [sys.executable, "main.py", "--backend", "--port", str(port), "--host", "127.0.0.1"],
            cwd=home / "app",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 180
        while True:
            try:
                if (
                    httpx.get(f"{url}/api/v1/pair/card", headers=_owner(), timeout=5, trust_env=False).status_code
                    == 200
                ):
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None or time.time() > deadline:
                pytest.fail(f"后端没起来(退出码 {proc.poll()}):\n{log.read_text(errors='replace')[-4000:]}")
            time.sleep(0.5)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        model.shutdown()


def _owner() -> dict:
    return {"Authorization": f"Bearer {OWNER}"}


def _post(url: str, path: str, body: dict, **kw) -> httpx.Response:
    return httpx.post(url + path, json=body, timeout=20, trust_env=False, **kw)


def _claim(url: str, claim: dict) -> dict:
    """像 App 那样领令牌;它等着的时候,替主人在电脑的批准清单里点一下。"""
    with ThreadPoolExecutor(1) as phone:
        waiting = phone.submit(_post, url, "/api/v1/pair/claim", claim)
        cards = []
        while not cards and not waiting.done():
            rows = httpx.get(f"{url}/api/v1/approvals", headers=_owner(), timeout=20, trust_env=False).json()[
                "approvals"
            ]
            cards = [a for a in rows if a["context"]["approval_key"] == f"pair:{claim['device_id']}"]
        assert cards, f"没问人就给了结果: {waiting.result().text}"
        yes = {"action": "approve", "token": cards[0]["ack_token"], "grant": "once"}
        assert _post(url, f"/api/v1/approvals/{cards[0]['request_id']}", yes, headers=_owner()).json()["ok"]
        return waiting.result().json()


def _pair(url: str, kind: str = "android_phone") -> tuple:
    """凭面板名片上的短码配一次对,换回签给这台设备的令牌。"""
    device_id = f"{kind}-{uuid.uuid4().hex[:8]}"
    card = httpx.get(f"{url}/api/v1/pair/card", headers=_owner(), timeout=20, trust_env=False).json()
    got = _claim(url, {"code": card["code"], "device_id": device_id, "device_type": kind})
    assert got.get("capability_token"), got
    return device_id, got["capability_token"]


class _Socket:
    """像 App 那样收发:发一帧,等到想要的那一帧。"""

    def __init__(self, ws, device_id):
        self.ws, self.device_id, self.seen = ws, device_id, []

    async def send(self, type_: str, **fields) -> None:
        frame = {"version": "3.0", "type": type_, "device_id": self.device_id, "message_id": uuid.uuid4().hex,
                 "timestamp": int(time.time() * 1000), **fields}  # fmt: skip
        await self.ws.send(json.dumps(frame, ensure_ascii=False))

    async def until(self, *types: str, timeout: float = 60) -> dict:
        async with asyncio.timeout(timeout):
            while True:
                frame = json.loads(await self.ws.recv())
                self.seen.append(frame)
                if frame.get("type") in types:
                    return frame

    async def closed_with(self, timeout: float = 10) -> int:
        try:
            async with asyncio.timeout(timeout):
                while True:
                    self.seen.append(json.loads(await self.ws.recv()))
        except ConnectionClosed as closed:
            return closed.rcvd.code if closed.rcvd else -1

    async def log_in(self, token: str) -> dict:
        await self.send("auth", token=token, device_type="android")
        return await self.until("auth_ok", "auth_failed")


def _on_socket(url: str, device_id: str, body):
    async def run():
        async with _ws_connect(url.replace("http", "ws", 1) + f"/ws/device/{device_id}", proxy=None) as ws:
            return await body(_Socket(ws, device_id))

    return asyncio.run(run())


# ── 没认证过的连接 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("type_", "fields"),
    [
        ("heartbeat", {}),
        ("capability_report", {"payload": {"capabilities": ["screen_capture"], "device_type": "android_phone"}}),
        ("task_submit", {"payload": {"task_text": "没登录也想让你干活 STRANGER"}}),
        ("vision_request", {"image_base64": "aGVsbG8="}),
        ("goal_execution_result", {"payload": {"task_id": "t", "status": "success"}}),
    ],
)
def test_a_connection_that_never_authenticated_gets_nothing_done(backend, type_, fields):
    async def body(sock):
        await sock.send(type_, **fields)
        code = await sock.closed_with()
        return sock.seen, code

    seen, code = _on_socket(backend, "stranger-1", body)
    assert [f["type"] for f in seen] == ["auth_failed"] and seen[0]["reason"] == "not_authenticated", seen
    assert code == UNAUTHENTICATED
    assert not any("STRANGER" in said for said in _Model.asked), "没认证的话到了大模型那里"


def test_a_wrong_token_is_told_why_and_then_cut_off(backend):
    async def body(sock):
        return await sock.log_in("not-a-real-token"), await sock.closed_with()

    answer, code = _on_socket(backend, "stranger-2", body)
    assert answer["type"] == "auth_failed" and answer["reason"] == "invalid_token"
    assert code == UNAUTHENTICATED


# ── 手机说一句话 ─────────────────────────────────────────────────────────────────


def test_what_a_person_types_on_the_phone_comes_back_as_an_answer(backend):
    device_id, token = _pair(backend)

    async def body(sock):
        assert (await sock.log_in(token))["type"] == "auth_ok"
        await sock.send("task_submit", payload={"task_text": "几点了", "task_id": "ask-1", "device_id": device_id})
        return await sock.until("response", "error", "task_assign")

    reply = _on_socket(backend, device_id, body)
    assert reply["type"] == "response", reply  # 不是 task_assign:那会让手机拿这句话当目标去点屏幕
    assert ANSWER in reply["payload"]["content"]
    assert reply["correlation_id"] == "ask-1"


def test_the_phone_is_still_heard_while_the_agent_is_busy_with_its_request(backend):
    """一整轮要跑很久时,同一条连接上的心跳(和批准)照样有人应,不用排在这一轮后面。"""
    device_id, token = _pair(backend)

    async def body(sock):
        await sock.log_in(token)
        await sock.send("task_submit", payload={"task_text": "SLOW 慢慢想", "task_id": "ask-3"})
        await asyncio.sleep(0.5)
        await sock.send("heartbeat")
        await sock.until("heartbeat_ack", timeout=5)
        order = [f["type"] for f in sock.seen]
        await sock.until("response", "error")
        return order

    assert "response" not in _on_socket(backend, device_id, body)


def test_a_screenshot_reaches_the_agent(backend):
    device_id, token = _pair(backend)

    async def body(sock):
        await sock.log_in(token)
        await sock.send("vision_request", task_id="see-1", image_base64="aGVsbG8=", mode="full", task_context="看图")
        return await sock.until("task_assign", "error")

    result = _on_socket(backend, device_id, body)["payload"]
    assert result["source"] == "runtime_shell_multimodal", result  # 不是退到旧的 VisionPipeline
    assert ANSWER in result["analysis"]["response"]


def test_a_frame_that_names_another_device_counts_as_the_one_that_logged_in(backend):
    device_id, token = _pair(backend)

    async def body(sock):
        await sock.log_in(token)
        report = {"capabilities": ["screen_capture"], "device_type": "android_phone"}
        await sock.send("capability_report", device_id="someone-elses-watch", payload=report)
        return await sock.until("capability_report_ack")

    assert _on_socket(backend, device_id, body)["device_id"] == device_id


# ── 电脑上说一句,手机上真的做几步 ──────────────────────────────────────────────────


def test_a_request_on_the_desktop_is_carried_out_step_by_step_on_the_phone(backend):
    """对话接口 → 智能体 → 模型连着三次调 devices__invoke → 真 WebSocket 到手机 → 结果回到模型 → 回答。

    此前这条链断在三处:工具被整批丢掉;工具太多时设备工具被裁掉;同一个工具第三次就不许用了。
    """
    from tests.device_self_frames import phone_self

    device_id, token = _pair(backend)
    actions = ["location", "sensor_data", "calendar"]
    _Model.steps = [{"device_id": device_id, "action": a, "params": {}} for a in ("location", "calendar")]
    _Model.steps.insert(1, {"device_id": device_id, "action": "sensor_data", "params": {"sensor": "light"}})

    async def phone(sock, ready, done):
        assert (await sock.log_in(token))["type"] == "auth_ok"
        await sock.send("device_register", device_type="Android_Agent", platform="android", capabilities=[])
        await sock.until("device_register_ack")
        await sock.send(
            "capability_report",
            platform="android",
            device_type="Android_Agent",
            supported_actions=actions,
            self_description=phone_self(actions),
            metadata={"cross_device_enabled": True},
        )
        await sock.until("capability_report_ack")
        ready.set()
        did = []
        while len(did) < len(_Model.steps):
            cmd = await sock.until("command")
            did.append(cmd["command"])
            result = {"success": True, "note": f"手机做了{cmd['command']}"}
            ids = {"command_id": cmd["command_id"], "correlation_id": cmd["command_id"]}
            await sock.send("command_result", success=True, payload=result, **ids)
        await done.wait()
        return did

    async def desktop(ready, done):
        await ready.wait()
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            said = {
                "message": "PHONETASK 用手机查一下我在哪、亮不亮、今天有什么安排",
                "client_surface": "desktop_shell",
            }
            reply = await client.post(f"{backend}/api/v1/chat", json=said, headers=_owner())
        done.set()
        return reply.json()

    async def both():
        ready, done = asyncio.Event(), asyncio.Event()
        async with _ws_connect(backend.replace("http", "ws", 1) + f"/ws/device/{device_id}", proxy=None) as ws:
            return await asyncio.gather(phone(_Socket(ws, device_id), ready, done), desktop(ready, done))

    did, reply = asyncio.run(asyncio.wait_for(both(), 150))
    assert did == ["location", "sensor_data", "calendar"]
    assert all("devices__invoke" in names and len(names) < 128 for names in _Model.tools_seen)
    for action in did:
        assert f"手机做了{action}" in reply["response"], reply


def test_files_go_both_ways_between_the_computer_and_a_device(backend, tmp_path):
    """电脑上说一句 → 智能体 → 真的 device_client → 文件真的落到对面。存过去、发过来都先在对话里问一声,答了「好」才动。"""
    from device_client.client import DeviceClient
    from device_client.executors.carrier import CarrierExecutor

    device_id, token = _pair(backend, "linux_server")
    here, work = tmp_path / "电脑上的.bin", tmp_path / "work"
    here.write_bytes(os.urandom(2_000_000))
    work.mkdir()
    (work / "设备上的.bin").write_bytes(os.urandom(1_500_000))
    save = {"device_id": device_id, "action": "save_file", "params": {"path": str(here)}}
    send = {"device_id": device_id, "action": "send_file", "params": {"path": "设备上的.bin"}}

    async def go():
        state = {"device_id": device_id, "token": token, "gateway": backend, "token_expires_at": time.time() + 9e5}
        device = DeviceClient(CarrierExecutor(), carrier=True, state=state, state_file=str(tmp_path / "state.json"))
        running, replies = asyncio.create_task(device.run()), []
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            for _ in range(100):
                info = (await client.get(f"{backend}/api/v1/devices", headers=_owner())).text
                if device_id in info and "save_file" in info:
                    break
                await asyncio.sleep(0.2)
            for step, text in ((save, "PHONETASK 把文件传过去"), (save, "好"), (send, "再拿一个过来"), (send, "好")):
                _Model.steps = [step]
                said = {"message": text, "client_surface": "desktop_shell"}
                got = (await client.post(f"{backend}/api/v1/chat", json=said, headers=_owner())).json()
                replies.append(got["response"])
        device.stop()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        return replies

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GALAXY_CARRIER_WORKDIR", str(work))
        asked, saved, asked_too, came = asyncio.run(asyncio.wait_for(go(), 150))
    assert "save_file" in asked and "回一句「好」" in asked and "send_file" in asked_too
    assert (work / here.name).is_file(), saved
    assert (work / here.name).read_bytes() == here.read_bytes()
    arrived = Path(json.loads(came.split("办完了:")[1])["saved_as"])
    assert arrived.read_bytes() == (work / "设备上的.bin").read_bytes()
    arrived.unlink()


def test_a_follow_up_request_still_knows_what_it_refers_to(backend):
    """「把刚才那条改短」走任务链路时,模型要看得到「刚才那条」是什么。"""
    session = uuid.uuid4().hex

    def say(text):
        body = {"message": text, "session_id": session, "client_surface": "desktop_shell"}
        with httpx.Client(trust_env=False, timeout=120) as client:
            return client.post(f"{backend}/api/v1/chat", json=body, headers=_owner()).json()

    say("帮我写一条短信告诉小王,会议改到三点")
    before = len(_Model.asked)
    assert say("把刚才那条再改短一点")["response"]
    assert any("把刚才那条" in said and "小王" in said for said in _Model.asked[before:])


class _BridgedPhone:
    """手机上的桥接 Agent 那一半(BridgeAgentRuntime.kt):报能力 → 接下派来的 Agent → 说话 / 交接 / 要回上下文。"""

    def __init__(self, sock):
        self.sock, self.link = sock, None

    async def join(self, token: str) -> None:
        assert (await self.sock.log_in(token))["type"] == "auth_ok"
        caps = {"capabilities": ["screen_capture"], "device_type": "android_phone"}
        await self.sock.send("device_register", payload={**caps, "platform": "android"})
        await self.sock.send("capability_report", bridge_agent="bridge/1", payload={**caps, "bridge_agent": "bridge/1"})
        await self.take("agent_dispatch")
        await self.say("agent_installed", {"runtime": "android", "bridge_version": "bridge/1"})

    async def take(self, kind: str, timeout: float = 30, *, whole: bool = False):
        from core import a2a_link as a2a

        async with asyncio.timeout(timeout):
            while True:
                env = a2a.Envelope.from_dict((await self.sock.until("a2a"))["payload"])
                if self.link is None:
                    self.link = a2a.Link(env.session_id, a2a.agent_id_for(self.sock.device_id), a2a.CENTER_AGENT)
                _, ack = self.link.accept(env)
                if ack:
                    await self.sock.ws.send(json.dumps(ack.to_aip_frame(self.sock.device_id)))
                if env.kind == kind and not env.body.get("progress"):
                    return env if whole else env.body

    async def say(self, kind: str, body: dict) -> None:
        frame = self.link.make(kind, body).to_aip_frame(self.sock.device_id)
        await self.sock.ws.send(json.dumps(frame, ensure_ascii=False))

    async def ask(self, text: str) -> str:
        await self.say("conversation", {"role": "user", "text": text})
        return (await self.take("conversation"))["text"]


def test_the_desktop_the_phone_and_the_watch_share_one_context(backend):
    """跨设备打开以后,手机、手表、电脑是同一个智能体的几扇窗口:哪边说过的,别处接着说都知道。"""

    async def on_the_desktop(text: str) -> None:
        body = {"message": text, "client_surface": "desktop_shell"}
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            assert (await client.post(f"{backend}/api/v1/chat", json=body, headers=_owner())).json()["response"]

    async def heard_when(asking, marker: str) -> str:
        """问这句时模型看到的人话(含前文)。"""
        before = len(_Model.asked)
        await asking
        return "\n".join(said for said in _Model.asked[before:] if marker in said)

    phone_id, phone_token = _pair(backend)
    watch_id, watch_token = _pair(backend, "wearos_watch")

    async def body(sock):
        await on_the_desktop("我家的猫叫团子")
        phone = _BridgedPhone(sock)
        await phone.join(phone_token)
        await phone.say("context_handoff", {"dialog": [{"role": "user", "text": "我的车停在负二层"}]})
        heard = await heard_when(phone.ask("猫叫什么来着"), "猫叫什么来着")
        assert "团子" in heard, "电脑上说过的,手机上知道"
        assert "负二层" in heard, "手机本地聊过的,交接过来也在"

        heard = await heard_when(on_the_desktop("车停在哪一层"), "车停在哪一层")
        assert "负二层" in heard and "猫叫什么来着" in heard, "手机上说过的,电脑上知道"

        async with _ws_connect(backend.replace("http", "ws", 1) + f"/ws/device/{watch_id}", proxy=None) as ws:
            watch = _Socket(ws, watch_id)
            assert (await watch.log_in(watch_token))["type"] == "auth_ok"

            async def on_the_watch(text: str) -> None:
                said = {"text": text, "source": "wear_os"}
                await watch.send("command", payload={"id": 1, "command": "voice_query", "payload": said})
                assert (await watch.until("command_result", "error"))["success"] is True

            heard = await heard_when(on_the_watch("帮我回忆一下猫和车"), "帮我回忆一下猫和车")
            assert "团子" in heard and "负二层" in heard, "手表上也是同一份"

        # 关掉跨设备:带走的是这份共用的上下文,手机的本地循环接着用
        await phone.say("context_return", {"request": True})
        turns = [t["text"] for t in (await phone.take("context_return"))["turns"]]
        assert "帮我回忆一下猫和车" in turns and "车停在哪一层" in turns, turns

    _on_socket(backend, phone_id, body)


def test_two_windows_talking_at_once_take_turns(backend):
    """手机正在问、电脑也说了一句:排着队一轮一轮做,后一轮看得到前一轮,上下文不交错。"""
    device_id, token = _pair(backend)
    _Model.slept = False

    async def body(sock):
        phone = _BridgedPhone(sock)
        await phone.join(token)
        first = asyncio.create_task(phone.ask("SLOW 先帮我想想晚饭吃什么"))
        await asyncio.sleep(1.5)
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            said = {"message": "刚才手机上问的是什么", "client_surface": "desktop_shell"}
            assert (await client.post(f"{backend}/api/v1/chat", json=said, headers=_owner())).json()["response"]
        assert first.done(), "电脑这句排在手机那轮后面"
        await first

    _on_socket(backend, device_id, body)
    assert any("刚才手机上问的是什么" in said and "晚饭吃什么" in said for said in _Model.asked)


def test_one_whole_loop_from_the_computer_through_the_phone_and_the_watch(backend):
    """跨设备的最小总操作循环,一气走完:

    电脑上说一句 → 中心看有哪些设备 → 定计划 → 手机做一个动作 → 手机自己的本地循环接下一整段目标
    → **做到一半手机断网、又连回来**交结果 → 手表弹提醒 → 电脑上得到答复 → 手机上接着问,知道刚才办了什么。
    """
    from tests.device_self_frames import phone_self, watch_self

    phone_id, phone_token = _pair(backend)
    watch_id, watch_token = _pair(backend, "wearos_watch")
    goal = "看看微信有没有未读"
    _Model.steps = [
        {"tool": "devices__list"},
        {
            "tool": "devices__plan",
            "goal": "出门前确认一遍",
            "steps": [
                {"id": "where", "device_id": phone_id, "action": "location"},
                {"id": "unread", "device_id": phone_id, "goal": goal, "depends_on": ["where"]},
                {
                    "id": "remind",
                    "device_id": watch_id,
                    "action": "notify",
                    "params": {"title": "出门", "text": "带伞"},
                    "depends_on": ["unread"],
                },
            ],
        },
    ]
    phone, trail = _BridgedPhone(None), []

    def socket_to(device_id: str):
        return _ws_connect(backend.replace("http", "ws", 1) + f"/ws/device/{device_id}", proxy=None)

    async def introduce(sock, token, kind, desc, **extra) -> None:
        assert (await sock.log_in(token))["type"] == "auth_ok"
        await sock.send("device_register", device_type=kind, platform="android", capabilities=[])
        await sock.until("device_register_ack")
        acts = [a["name"] for a in desc["actions"]]
        about = {"platform": "android", "device_type": kind, "supported_actions": acts, "self_description": desc}
        await sock.send("capability_report", **about, **extra)
        await sock.until("capability_report_ack")

    async def do(sock, note: str) -> None:
        cmd = await sock.until("command")
        trail.append(cmd["command"])
        ids = {"command_id": cmd["command_id"], "correlation_id": cmd["command_id"]}
        await sock.send("command_result", success=True, payload={"success": True, "note": note}, **ids)

    async def on_the_phone(ready):
        me = phone_self(["location"])
        async with socket_to(phone_id) as ws:
            phone.sock = _Socket(ws, phone_id)
            await introduce(phone.sock, phone_token, "Android_Agent", me, bridge_agent="bridge/1")
            await phone.take("agent_dispatch")
            await phone.say("agent_installed", {"runtime": "android", "bridge_version": "bridge/1"})
            ready.set()
            await do(phone.sock, "人在公司")
            env = await phone.take("delegate_goal", whole=True)
            assert env.body["goal"] == goal
            trail.append("goal")
        await asyncio.sleep(1)  # 断网:手机的本地循环照做,做完了连不上
        done = {"success": True, "status": "success", "steps": 4, "summary": "有 2 条未读"}
        result = phone.link.make("delegate_result", done, task_id=env.task_id)
        async with socket_to(phone_id) as ws:
            phone.sock = _Socket(ws, phone_id)
            await introduce(phone.sock, phone_token, "Android_Agent", me, bridge_agent="bridge/1")
            await ws.send(json.dumps(result.to_aip_frame(phone_id), ensure_ascii=False))
            trail.append("back")
            await answered.wait()
            before, _Model.steps = len(_Model.asked), []
            await phone.ask("刚才那件事办成了吗")
            return "\n".join(_Model.asked[before:])

    async def on_the_watch(ready):
        async with socket_to(watch_id) as ws:
            sock = _Socket(ws, watch_id)
            await introduce(sock, watch_token, "wearos", watch_self(["notify"]))
            ready.set()
            await do(sock, "表上已弹出")
            await answered.wait()

    async def on_the_computer(*ready):
        for r in ready:
            await r.wait()
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            said = {"message": "PHONETASK 出门前帮我确认一遍", "client_surface": "desktop_shell"}
            reply = (await client.post(f"{backend}/api/v1/chat", json=said, headers=_owner())).json()
        answered.set()
        return reply["response"]

    async def all_three():
        nonlocal answered
        answered, p, w = asyncio.Event(), asyncio.Event(), asyncio.Event()
        return await asyncio.gather(on_the_phone(p), on_the_watch(w), on_the_computer(p, w))

    answered = None
    heard, _, answer = asyncio.run(asyncio.wait_for(all_three(), 60))
    assert trail == ["location", "goal", "back", "notify"], (trail, answer)
    for note in ("人在公司", "有 2 条未读", "表上已弹出"):
        assert note in answer, answer
    assert "出门前帮我确认一遍" in heard, "电脑上办的事,手机上接着问时知道"


# ── 令牌:续期、移除 ──────────────────────────────────────────────────────────────


def _auth(url: str, device_id: str, token: str) -> str:
    async def body(sock):
        return (await sock.log_in(token))["type"]

    return _on_socket(url, device_id, body)


def test_renewing_gives_a_working_token_and_forgives_a_lost_reply(backend):
    device_id, old = _pair(backend)
    renewed = _post(backend, "/api/v1/pair/renew", {"device_id": device_id, "token": old}).json()
    new = renewed["capability_token"]
    assert new != old and _auth(backend, device_id, new) == "auth_ok"
    # 设备没收到上面那条回包:手里还是旧的 —— 照样连得上,也能再续一次
    assert _auth(backend, device_id, old) == "auth_ok"
    assert _post(backend, "/api/v1/pair/renew", {"device_id": device_id, "token": old}).json()["success"] is True


def test_an_expired_token_cannot_be_renewed_only_paired_again(backend):
    device_id = f"watch-{uuid.uuid4().hex[:8]}"
    card = httpx.get(f"{backend}/api/v1/pair/card", headers=_owner(), timeout=20, trust_env=False).json()
    claim = {"code": card["code"], "device_id": device_id, "device_type": "wear_os", "token_ttl_s": 1}
    token = _claim(backend, claim)["capability_token"]
    time.sleep(1.2)
    assert _post(backend, "/api/v1/pair/renew", {"device_id": device_id, "token": token}).status_code == 401
    assert _auth(backend, device_id, token) == "auth_failed"


def test_removing_a_device_cuts_it_off_right_away(backend):
    """面板上点了「移除」:连着的当场断开,手里的令牌(没到期的、宽限期里的)都不再管用。"""
    device_id, token = _pair(backend)
    new = _post(backend, "/api/v1/pair/renew", {"device_id": device_id, "token": token}).json()["capability_token"]

    async def body(sock):
        await sock.log_in(new)
        await sock.send("device_register", token=new, device_type="android_phone", platform="android")
        assert (await sock.until("device_register_ack"))["success"] is True
        async with httpx.AsyncClient(trust_env=False) as http:
            gone = await http.delete(f"{backend}/api/v1/pair/peers/{device_id}", headers=_owner(), timeout=30)
        assert gone.json()["removed"] is True
        return await sock.closed_with()

    assert _on_socket(backend, device_id, body) == UNAUTHENTICATED
    assert _auth(backend, device_id, new) == "auth_failed"
    assert _auth(backend, device_id, token) == "auth_failed"


def test_the_phone_shows_offline_when_its_connection_drops(backend):
    """手机连接地址里的 id 和登记用的 id 不是同一个:断开时收尾的得是登记的那台。"""
    device_id, token = _pair(backend)

    def online() -> bool:
        fresh = f"{backend}/api/v1/devices?at={uuid.uuid4().hex}"  # 这个列表带 15 秒缓存,换个查询串取现查的
        listed = httpx.get(fresh, headers=_owner(), timeout=20, trust_env=False).json()
        rows = listed.get("devices") or []
        mine = [d for d in rows if d.get("device_id") == device_id or d.get("id") == device_id]
        assert mine, listed
        return bool(mine[0].get("online", mine[0].get("status") == "online"))

    async def body(sock):
        sock.device_id = device_id
        await sock.log_in(token)
        await sock.send("device_register", token=token, device_type="android_phone", platform="android")
        assert (await sock.until("device_register_ack"))["success"] is True
        return await asyncio.to_thread(online)

    assert _on_socket(backend, "Google_Pixel_9", body) is True
    deadline = time.time() + 5
    while online() and time.time() < deadline:
        time.sleep(0.2)
    assert not online()


# ── 放最后:模型连着失败几次会让这个提供商被熔断一阵子,排在前面会连累别的用例 ──────────────


def test_a_failed_turn_comes_back_as_an_error_not_as_something_to_do(backend):
    device_id, token = _pair(backend)

    async def body(sock):
        await sock.log_in(token)
        await sock.send("task_submit", payload={"task_text": "BOOM", "task_id": "ask-2"})
        return await sock.until("response", "error", "task_assign")

    reply = _on_socket(backend, device_id, body)
    assert reply["type"] != "task_assign", reply
    text = reply.get("message") or (reply.get("payload") or {}).get("content")
    assert text and text.strip(), f"手机上要有字可看:{reply}"
    assert "keyword argument" not in text
