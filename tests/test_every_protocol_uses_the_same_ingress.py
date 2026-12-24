"""设备说不了 WebSocket、或者 WebSocket 断了,照样是同一台设备:智能体的命令送得到、回话收得到。

真网关(uvicorn、鉴权开着)、真配对、真的 TCP / UDP / MQTT / Tailscale 点对点 / mesh 字节流;命令走智能体用的那条规范派发。

此前:UDP 收到就丢,MQTT 从不订阅(而且回调签名不对,从没连上过),Tailscale 点对点收到后发到没人听的事件上,TCP / mesh 的回话交给一条
只写日志的旧处理链;WebSocket 一断,直连还通着也判成不在线;TCP 断线重连后,中心一直往旧的那条里写。
"""

from __future__ import annotations

import asyncio
import json
import queue
import socket
import threading
import time

import pytest

pytest.importorskip("uvicorn")
pytest.importorskip("websockets")

import httpx  # noqa: E402

from tests.test_a_laptop_joins_by_pairing import gateway  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("someone_clicks_yes")

MAGIC = b"GA3\x00"


def _free(kind=socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _until(check, what, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.03)
    raise AssertionError(f"等不到:{what}")


class _Broker(threading.Thread):
    """只够用的 MQTT 3.1.1 broker:连接、订阅(+ 通配)、QoS 0/1 转发。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.subs = []
        self.lock = threading.Lock()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    @staticmethod
    def packet(head, body):
        n, size = len(body), b""
        while True:
            n, d = divmod(n, 128)
            size += bytes([d | (128 if n else 0)])
            if not n:
                return bytes([head]) + size + body

    def serve(self, conn):
        f = conn.makefile("rb")
        try:
            while True:
                head = f.read(1)
                if not head:
                    return
                size = shift = 0
                while True:
                    b = f.read(1)[0]
                    size |= (b & 127) << shift
                    shift += 7
                    if not b & 128:
                        break
                body, kind = f.read(size), head[0] >> 4
                if kind == 1:
                    conn.sendall(b"\x20\x02\x00\x00")
                elif kind == 8:
                    n = int.from_bytes(body[2:4], "big")
                    with self.lock:
                        self.subs.append((body[4 : 4 + n].decode().split("/"), conn))
                    conn.sendall(self.packet(0x90, body[:2] + b"\x00"))
                elif kind == 12:
                    conn.sendall(b"\xd0\x00")
                elif kind == 3:
                    n = int.from_bytes(body[:2], "big")
                    topic, rest = body[2 : 2 + n], body[2 + n :]
                    if head[0] & 6:
                        conn.sendall(b"\x40\x02" + rest[:2])
                        rest = rest[2:]
                    out, parts = self.packet(0x30, body[: 2 + n] + rest), topic.decode().split("/")
                    with self.lock:
                        for pattern, to in self.subs:
                            if len(pattern) == len(parts) and all(p in ("+", q) for p, q in zip(pattern, parts)):
                                to.sendall(out)
                elif kind == 14:
                    return
        except OSError:
            pass
        finally:
            with self.lock:
                self.subs = [s for s in self.subs if s[1] is not conn]
            conn.close()


# ── 设备那一头:每种协议各自的字节流,上面说的是同一种 AIP v3 帧 ─────────────────────


class _Device:
    """收到 command 就回 command_result,别的帧记下来。"""

    def __init__(self, net, device_id, token):
        self.net, self.id, self.token = net, device_id, token
        self.seen, self.done = queue.Queue(), []

    def frame(self, kind, **more):
        return {"version": "3.0", "type": kind, "device_id": self.id, "timestamp": int(time.time() * 1000), **more}

    def register(self):
        self.send(self.frame("device_register", token=self.token, device_type="linux_pc", platform="linux"))
        self.expect("device_register_ack")

    def expect(self, kind):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            try:
                m = self.seen.get(timeout=0.2)
            except queue.Empty:
                continue
            if m.get("type") == kind:
                return m
        raise AssertionError(f"没等到 {kind}")

    def got(self, m):
        if m.get("type") == "command":
            self.done.append(m["command"])
            extra = {"token": self.token} if self.every_frame_signed else {}
            result = {"success": True, "by": self.id}
            self.send(
                self.frame("command_result", command_id=m["command_id"], result=result, status="success", **extra)
            )
        else:
            self.seen.put(m)

    every_frame_signed = True


class _Tcp(_Device):
    every_frame_signed = False  # 一条连接认证一次就够
    port_key = "GALAXY_AIP_TCP_PORT"

    def connect(self):
        self.sock = socket.create_connection(("127.0.0.1", self.net[self.port_key]))
        threading.Thread(target=self.read, args=(self.sock,), daemon=True).start()
        return self

    def read(self, sock):
        f = sock.makefile("rb")
        try:
            while True:
                n = f.read(4)
                if len(n) < 4:
                    return
                self.arrived(json.loads(f.read(int.from_bytes(n, "big"))))
        except (OSError, ValueError):
            pass

    def arrived(self, m):
        self.got(m)

    def send(self, m):
        raw = json.dumps(m).encode()
        self.sock.sendall(len(raw).to_bytes(4, "big") + raw)

    def close(self):
        self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


class _Tailscale(_Tcp):
    port_key = "tailscale"

    def arrived(self, m):
        if m.get("type") == "ack":
            return
        self.send({"type": "ack", "ack_for": m.get("message_id", ""), "received_via": "tailscale_p2p"})
        self.got(m)


class _Udp(_Device):
    def connect(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        threading.Thread(target=self.read, daemon=True).start()
        return self

    def read(self):
        while True:
            try:
                raw = self.sock.recv(65535)
            except OSError:
                return
            self.got(json.loads(raw[8:]))

    def send(self, m):
        raw = json.dumps(m).encode()
        self.sock.sendto(MAGIC + len(raw).to_bytes(4, "big") + raw, ("127.0.0.1", self.net["GALAXY_AIP_UDP_PORT"]))

    def close(self):
        self.sock.close()


class _Mqtt(_Device):
    def connect(self):
        import paho.mqtt.client as mqtt

        ready = threading.Event()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.c.on_connect = lambda c, *_: c.subscribe(f"galaxy/{self.id}/down", 1)
        self.c.on_subscribe = lambda *_: ready.set()
        self.c.on_message = lambda c, u, msg: self.got(json.loads(msg.payload))
        self.c.connect("127.0.0.1", self.net["mqtt"])
        self.c.loop_start()
        assert ready.wait(8)
        return self

    def send(self, m):
        self.c.publish(f"galaxy/{self.id}/up", json.dumps(m), qos=1)

    def close(self):
        self.c.disconnect()
        self.c.loop_stop()


class _Mesh(_Device):
    """隔着一台中继:设备 ↔ relay ↔ 中心,设备和中心互相摸不到。两头用的都是仓里那份多跳实现。"""

    def connect(self):
        from core.adapters.mesh_routing_adapter import MeshRoutingAdapter

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.me, self.relay = MeshRoutingAdapter(self.id), MeshRoutingAdapter("relay")

        async def up():
            mine = await self.me.start_server("127.0.0.1", 0)
            relay = await self.relay.start_server("127.0.0.1", 0)
            for node in (self.me, self.relay):
                node._last_refresh = time.time() + 3600  # 邻接就是下面写死的这几条
            self.me.add_neighbor("relay", "127.0.0.1", relay)
            self.relay.add_neighbor(self.id, "127.0.0.1", mine)
            self.relay.add_neighbor("gateway", "127.0.0.1", self.net["GALAXY_MESH_PORT"])
            self.me.set_message_handler(lambda aip, meta: threading.Thread(target=self.got, args=(aip,)).start())
            return relay

        relay = asyncio.run_coroutine_threadsafe(up(), self.loop).result(10)
        self.net["center_mesh"]().add_neighbor("relay", "127.0.0.1", relay)
        return self

    def send(self, m):
        out = asyncio.run_coroutine_threadsafe(self.me.send(m, "gateway"), self.loop).result(20)
        assert out["success"], out

    def close(self):
        for node in (self.me, self.relay):
            asyncio.run_coroutine_threadsafe(node.close(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)


KINDS = {"tcp": _Tcp, "tailscale_p2p": _Tailscale, "udp": _Udp, "mqtt": _Mqtt, "mesh": _Mesh}


@pytest.fixture
def center(gateway, monkeypatch):  # noqa: F811
    from core.adapters.tailscale_p2p_adapter import TailscaleP2PAdapter
    from core.aip_transport import get_aip_transport
    from galaxy_gateway.bootstrap.transports import close_transport_adapters, register_transport_adapters

    broker = _Broker()
    broker.start()
    net = {
        "GALAXY_AIP_TCP_PORT": _free(),
        "GALAXY_AIP_UDP_PORT": _free(socket.SOCK_DGRAM),
        "GALAXY_MESH_PORT": _free(),
        "tailscale": _free(),
        "mqtt": broker.port,
        "center_mesh": lambda: get_aip_transport().get_adapter("mesh"),
    }
    for k in ("GALAXY_AIP_TCP_PORT", "GALAXY_AIP_UDP_PORT", "GALAXY_MESH_PORT"):
        monkeypatch.setenv(k, str(net[k]))
    monkeypatch.setenv("MQTT_BROKER", "127.0.0.1")
    monkeypatch.setenv("MQTT_PORT", str(broker.port))

    async def on_the_tailnet(self):
        self._p2p_port, self._my_ts_ip, self._available, self._running = net["tailscale"], "127.0.0.1", True, True
        return True

    monkeypatch.setattr(TailscaleP2PAdapter, "initialize", on_the_tailnet)
    gateway.net = net
    gateway.run(register_transport_adapters())
    _until(lambda: get_aip_transport().get_adapter("mqtt")._connected, "中心连上 MQTT")
    yield gateway
    gateway.run(close_transport_adapters())
    broker.sock.close()


def _pair(gw, device_id):
    owner = {"Authorization": "Bearer owner-secret"}
    code = httpx.get(f"{gw.url}/api/v1/pair/card", headers=owner).json()["code"]
    body = {"code": code, "device_id": device_id, "name": device_id, "device_type": "linux_pc"}
    return httpx.post(f"{gw.url}/api/v1/pair/claim", json=body).json()["capability_token"]


def _command(gw, device_id, action="click"):
    """智能体下命令走的那条:规范派发 → UCM → 设备 → 等它回。"""
    from core.capabilities.canonical_dispatcher import CanonicalDispatcher

    return gw.run(CanonicalDispatcher()._dispatch_device(f"device__{device_id}__{action}", {"x": 1}))


def _connected(device_id):
    from core.unified.connection_manager import get_unified_connection_manager

    return get_unified_connection_manager().is_device_connected(device_id)


def _status(device_id):
    from core.unified.device_manager import get_unified_device_manager

    s = get_unified_device_manager().get_device(device_id).status
    return getattr(s, "value", s)


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_device_that_only_speaks_this_protocol_joins_and_takes_commands(center, kind):
    dev = KINDS[kind](
        center.net, f"dev-{kind.replace('_', '-')}", _pair(center, f"dev-{kind.replace('_', '-')}")
    ).connect()
    dev.register()
    assert _connected(dev.id) and _status(dev.id) in ("online", "connected")
    out = _command(center, dev.id)
    assert out.success, out.error
    assert dev.done == ["click"]
    assert dev.token not in repr(out), "登录凭证只用来认人,不能跟着结果进模型的上下文"
    dev.close()


class _Ws(_Device):
    """平时用的那条:WebSocket。"""

    every_frame_signed = False

    def connect(self):
        from websockets.sync.client import connect

        self.ws = connect(self.net["url"].replace("http", "ws") + f"/ws/device/{self.id}")
        threading.Thread(target=self.read, args=(self.ws,), daemon=True).start()
        return self

    def read(self, ws):
        try:
            for raw in ws:
                self.got(json.loads(raw))
        except Exception:  # noqa: BLE001 — 断了
            pass

    def send(self, m):
        self.ws.send(json.dumps(m))

    def close(self):
        self.ws.close()


def _phone(center, device_id="phone-1"):
    center.net["url"] = center.url
    token = _pair(center, device_id)
    ws = _Ws(center.net, device_id, token).connect()
    ws.register()
    tcp = _Tcp(center.net, device_id, token).connect()
    tcp.send(tcp.frame("heartbeat", token=token))
    tcp.expect("heartbeat_ack")
    return ws, tcp


def test_when_the_websocket_drops_the_direct_link_takes_over_and_back(center):
    ws, tcp = _phone(center)
    assert _command(center, "phone-1").success
    assert (ws.done, tcp.done) == (["click"], []), "WebSocket 连着就用它"

    ws.close()
    _until(lambda: _command(center, "phone-1").success and tcp.done, "换到直连")
    assert _status("phone-1") in ("online", "connected"), "一直连着,中间不该判成断开"

    ws = _Ws(center.net, "phone-1", ws.token).connect()
    ws.register()
    n = len(tcp.done)
    assert _command(center, "phone-1", "type").success
    assert ws.done == ["type"] and len(tcp.done) == n, "WebSocket 回来就换回去"

    tcp.close()
    time.sleep(0.3)
    assert _connected("phone-1"), "断的是备用的那条,不影响"
    ws.close()
    _until(lambda: not _connected("phone-1"), "都断了才算断开")
    assert _status("phone-1") not in ("online", "connected")
    out = _command(center, "phone-1")
    assert not out.success and "没有连接" in out.error


def test_a_direct_link_that_reconnects_is_the_one_used(center):
    ws, tcp = _phone(center)
    ws.close()
    _until(lambda: _command(center, "phone-1").success and tcp.done, "换到直连")
    again = _Tcp(center.net, "phone-1", tcp.token).connect()  # 旧的还没关,新的已经连上(换了 WiFi)
    again.send(again.frame("heartbeat", token=tcp.token))
    again.expect("heartbeat_ack")
    n = len(tcp.done)
    assert _command(center, "phone-1").success
    assert again.done and len(tcp.done) == n, "说话的是新连接,命令就该走新连接"
    tcp.close()
    time.sleep(0.3)
    assert _connected("phone-1") and _command(center, "phone-1").success, "旧连接收尾不影响新的"
    again.close()
    _until(lambda: not _connected("phone-1"), "都断了")


def test_a_device_that_left_does_not_come_back_through_the_direct_link(center):
    ws, tcp = _phone(center)
    left = httpx.post(f"{center.url}/api/v1/pair/leave", json={"device_id": "phone-1", "token": ws.token})
    assert left.status_code == 200, left.text
    _until(lambda: not _connected("phone-1"), "断开")
    time.sleep(0.3)
    assert not _connected("phone-1"), "离开了、令牌作废了,不能从直连接回来"
    tcp.send(tcp.frame("heartbeat"))
    assert tcp.expect("auth_failed")


def test_a_silent_connectionless_device_is_let_go(center, monkeypatch):
    """UDP / MQTT / mesh 没有「断开」这回事:太久没声音就当它不在了,否则命令一直往没人的地方发。"""
    from galaxy_gateway import direct_ingress

    dev = _Udp(center.net, "dev-udp", _pair(center, "dev-udp")).connect()
    dev.register()
    center.run(direct_ingress.sweep())
    assert _connected("dev-udp")
    monkeypatch.setattr(direct_ingress, "SILENCE_LIMIT_S", 0.05)
    time.sleep(0.1)
    center.run(direct_ingress.sweep())
    assert not _connected("dev-udp") and _status("dev-udp") not in ("online", "connected")
    dev.close()


def test_being_connected_to_the_mqtt_broker_is_not_reaching_a_device(center):
    from core.aip_transport import get_aip_transport

    mqtt = get_aip_transport().get_adapter("mqtt")
    assert not center.run(mqtt.is_available("someone-never-seen")), "连着 broker 不等于对方在听"
