"""电脑和设备互传文件:真的开一个网关口子,真的用 device_client 那份收发代码走 HTTP。断线、令牌、核对都在真路上试。"""

import asyncio
import hashlib
import os
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import Depends, FastAPI

from core import file_passing
from device_client.files import Files

ME = "laptop-2"


@pytest.fixture
def said(monkeypatch):
    out = []

    async def tell(text, *, source, device_id="", recorded=False, aloud=True):
        out.append((text, device_id))

    monkeypatch.setattr("core.speaking_up.tell_person", tell)
    return out


@pytest.fixture
def pc(tmp_path, monkeypatch, said):
    """中心:鉴权中间件、路由都是真的。"""
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GALAXY_AUTH_ENABLED", "true")
    monkeypatch.setenv("GALAXY_API_TOKEN", "owner-secret")
    monkeypatch.setattr(file_passing, "inbox", lambda: tmp_path / "inbox")
    file_passing.reset_file_passing()
    from core.auth import require_auth
    from core.routes.files import create_router
    from galaxy_gateway.middleware import BearerAuthMiddleware

    app = FastAPI()
    app.add_middleware(BearerAuthMiddleware)
    app.include_router(create_router(), dependencies=[Depends(require_auth)])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)
    file_passing.reset_file_passing()


def token(device_id=ME):
    from core.capability_token import issue_token

    return issue_token(device_id, ["*"], ttl_s=600)


@pytest.fixture
def laptop(pc, tmp_path):
    return Files({"token": token()}, lambda: pc, folder=tmp_path / "laptop", pause_s=0.05)


def _file(path, size=3_000_000):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


async def ask(laptop, action, **params):
    async def send(p):
        return await asyncio.to_thread(laptop.execute, action, p)

    return await file_passing.invoke(ME, action, params, send)


async def test_a_file_reaches_the_device(laptop, tmp_path):
    src = _file(tmp_path / "报告.pdf")
    got = await ask(laptop, "save_file", path=str(src))
    assert got["success"] and sha(got["saved_as"]) == sha(src)
    again = await ask(laptop, "save_file", path=str(src))
    assert again["saved_as"].endswith("报告 (1).pdf"), "重名的不能覆盖"


async def test_a_file_comes_from_the_device(laptop, tmp_path):
    src = _file(tmp_path / "手机" / "照片.jpg")
    got = await ask(laptop, "send_file", path=str(src))
    assert (
        got["success"] and got["saved_as"] == str(tmp_path / "inbox" / "照片.jpg") and sha(got["saved_as"]) == sha(src)
    )


async def test_an_empty_file_is_still_a_file(laptop, tmp_path):
    src = _file(tmp_path / "空.txt", 0)
    assert os.path.getsize((await ask(laptop, "send_file", path=str(src)))["saved_as"]) == 0
    assert os.path.getsize((await ask(laptop, "save_file", path=str(src)))["saved_as"]) == 0


@pytest.mark.parametrize("action", ["save_file", "send_file"])
async def test_a_dropped_line_goes_on_from_where_it_was(laptop, tmp_path, monkeypatch, action):
    src = _file(tmp_path / "大文件.zip")
    passing = file_passing.get_file_passing()
    offsets, real = [], getattr(passing, "read" if action == "save_file" else "write")

    async def cut(blocks, after):
        n = 0
        async for b in blocks:
            if n >= after:
                raise ConnectionError("线断了")
            n += len(b)
            yield b

    if action == "save_file":

        async def flaky(t, offset):
            offsets.append(offset)
            async for b in cut(real(t, offset), 1_000_000) if len(offsets) == 1 else real(t, offset):
                yield b

        monkeypatch.setattr(passing, "read", flaky)
    else:

        async def flaky(t, offset, blocks):
            offsets.append(offset)
            return await real(t, offset, cut(blocks, 1_000_000) if len(offsets) == 1 else blocks)

        monkeypatch.setattr(passing, "write", flaky)
    got = await ask(laptop, action, path=str(src))
    assert got["success"] and sha(got["saved_as"]) == sha(src)
    assert offsets[0] == 0 and offsets[1] > 0, f"断了以后从头传了: {offsets}"


async def test_when_the_device_goes_quiet_it_says_so_and_finishes_later(laptop, tmp_path, monkeypatch, said):
    monkeypatch.setattr(file_passing, "STALL_S", 0.3)
    src = _file(tmp_path / "a.bin")
    orders = []

    async def send(p):
        orders.append(p)
        return {"success": True}  # 收下了指令,然后没电了

    got = await file_passing.invoke(ME, "save_file", {"path": str(src)}, send)
    assert got["success"] and got["finished"] is False
    # 后端也重启了一次;设备连回来报能力
    file_passing.reset_file_passing()

    class UCM:
        async def send_command_and_wait(self, device_id, command, params, timeout):
            assert device_id == ME and params == orders[0]
            return await asyncio.to_thread(laptop.execute, command, params)

    monkeypatch.setattr("core.unified.connection_manager.get_unified_connection_manager", UCM)
    file_passing.resume(ME)
    for _ in range(100):
        if said:
            break
        await asyncio.sleep(0.05)
    assert "a.bin" in said[0][0] and said[0][1] == ME
    assert sha(tmp_path / "laptop" / "a.bin") == sha(src)
    file_passing.resume(ME)
    assert not file_passing.get_file_passing().unfinished(ME)


async def test_a_big_file_does_not_hold_the_device_up(laptop, tmp_path, monkeypatch, said):
    monkeypatch.setattr(file_passing, "WAIT_S", 0.2)
    passing = file_passing.get_file_passing()
    real = passing.read

    async def slow(t, offset):
        async for b in real(t, offset):
            await asyncio.sleep(0.15)
            yield b

    monkeypatch.setattr(passing, "read", slow)
    got = await ask(laptop, "save_file", path=str(_file(tmp_path / "电影.mkv")))
    assert got["finished"] is False and "还在传" in got["note"]
    for _ in range(100):
        if said:
            break
        await asyncio.sleep(0.1)
    assert "电影.mkv" in said[0][0]


async def test_what_does_not_exist_is_said_before_anything_is_sent(laptop):
    async def never(_):
        raise AssertionError("没有文件还发了指令")

    assert "没有这个文件" in (await file_passing.invoke(ME, "save_file", {"path": "/没有/x"}, never))["error"]
    assert "没有这个文件" in (await ask(laptop, "send_file", path="/没有/x"))["error"]


async def test_a_carrier_only_hands_over_what_is_in_its_workdir(monkeypatch, tmp_path):
    from device_client.client import DeviceClient
    from device_client.executors.carrier import CarrierExecutor

    monkeypatch.setenv("GALAXY_CARRIER_WORKDIR", str(tmp_path / "work"))
    outside = _file(tmp_path / "secret.txt", 10)
    c = DeviceClient(CarrierExecutor(), carrier=True, state={"device_id": ME, "token": "x"})
    assert "目录外" in c.files.execute("send_file", {"transfer_id": "t", "path": str(outside)})["error"]
    assert c.files.folder == (tmp_path / "work").resolve()
    assert {"save_file", "send_file"} <= set(c.supported_actions())


async def test_a_lost_receipt_does_not_save_it_twice(laptop, tmp_path, monkeypatch):
    src, real, lost = _file(tmp_path / "一次.txt", 50), laptop._post_state, []

    def flaky(body):
        if not lost:
            lost.append(1)
            raise ConnectionError("回执丢了")
        return real(body)

    monkeypatch.setattr(laptop, "_post_state", flaky)
    assert (await ask(laptop, "save_file", path=str(src)))["success"]
    assert [p.name for p in (tmp_path / "laptop").iterdir()] == ["一次.txt"]


async def test_only_the_device_it_is_for_can_touch_it(pc, tmp_path):
    src = _file(tmp_path / "私事.txt", 100)
    t = file_passing.get_file_passing().open(ME, to_device=True, path=str(src), name=src.name, size=100, params={})
    url = f"{pc}/api/v1/files/transfer"
    async with httpx.AsyncClient(trust_env=False) as c:
        for head in ({}, {"Authorization": "Bearer x"}, {"Authorization": f"Bearer {token('别人')}"}):
            assert (await c.get(url, params={"id": t.id}, headers=head)).status_code == 401
            assert (await c.post(url, json={"device_id": ME, "name": "x"}, headers=head)).status_code == 401
        mine = {"Authorization": f"Bearer {token()}"}
        assert (await c.get(url, params={"id": t.id}, headers=mine)).content == src.read_bytes()
        assert (await c.get(url, params={"id": "瞎猜的"}, headers=mine)).status_code == 404


async def test_a_device_can_start_it_itself_and_you_are_told(pc, tmp_path, said):
    """手机上「分享 → Galaxy」。名字里带路径的也只落在收件夹里;内容对不上的不收。"""
    mine, url = {"Authorization": f"Bearer {token()}"}, f"{pc}/api/v1/files/transfer"
    async with httpx.AsyncClient(trust_env=False, headers=mine) as c:
        tid = (await c.post(url, json={"device_id": ME, "name": "../../x/照片.jpg", "size": 5})).json()["id"]
        await c.put(url, params={"id": tid, "offset": 0}, content=b"hello")
        assert (await c.put(url, params={"id": tid, "offset": 0}, content=b"hello")).json()["received"] == 5
        assert (await c.post(f"{url}/state", json={"id": tid, "sha256": "不对"})).status_code == 409
        await c.put(url, params={"id": tid, "offset": 0}, content=b"hello")
        done = {"id": tid, "sha256": hashlib.sha256(b"hello").hexdigest()}
        for _ in range(2):  # 回执丢了又说一遍,也只算一次
            assert (await c.post(f"{url}/state", json=done)).json()["outcome"] == "done"
    (saved,) = (tmp_path / "inbox").iterdir()
    assert saved.read_bytes() == b"hello" and len(said) == 1 and str(saved) in said[0][0]


async def test_what_comes_with_a_sentence_is_not_announced_on_its_own(pc, said):
    """跟着一句话交过来的照片:那句话自己会提到它,不另外说「收到了」。"""
    mine, url = {"Authorization": f"Bearer {token()}"}, f"{pc}/api/v1/files/transfer"
    async with httpx.AsyncClient(trust_env=False, headers=mine) as c:
        tid = (await c.post(url, json={"device_id": ME, "name": "a.jpg", "size": 5, "with_words": True})).json()["id"]
        await c.put(url, params={"id": tid, "offset": 0}, content=b"hello")
        done = {"id": tid, "sha256": hashlib.sha256(b"hello").hexdigest()}
        assert (await c.post(f"{url}/state", json=done)).json()["outcome"] == "done"
    assert not said and file_passing.get_file_passing().get(tid).outcome == "done"
