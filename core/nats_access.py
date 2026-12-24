"""core/nats_access.py — 谁能连上消息总线,连上之后能碰什么。

总线上走的是「让某台机器做某件事」。此前内置 NATS 监听整个局域网、不要任何凭据:真跑里一个没有凭据的客户端
连上来,往 ``galaxy.tasks.dispatch.<中心自己的 worker>`` 发一条,中心就真去调了节点。

现在两种身份:

* **中心**:第一次用到时生成口令,存在 ``$GALAXY_DATA_DIR/nats_access.json``(只有本用户可读);
  :meth:`core.nats_bus.NATSBus.connect` 连**本机**的总线时自己带上,地址里不出现口令。
* **执行端**(别的机器上的 worker):每台一份,配对时人在电脑上点了批准才发(``core/routes/pairing.py``)。
  它只能登记自己、领派给自己的活、交结果 —— 不能给别人派活,也看不到别人的;移除时只收回这一台的。

NATS 进程读的是由这份名单生成的 ``nats.conf``;名单变了让它重读,不断开其他连接。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
from typing import Any, Dict, Iterable
from urllib.parse import urlsplit

logger = logging.getLogger("Galaxy.NATSAccess")

CENTER_USER = "galaxy"
_WORKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_lock = threading.RLock()


def _path(name: str) -> str:
    from core.data_paths import data_path

    return os.path.abspath(data_path(name))


def _write_private(path: str, text: str) -> None:
    """只有本用户可读。原地写、不换文件:容器里的 NATS 按文件挂载这份配置,换了文件它看到的还是旧的。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    if os.name != "nt":
        os.chmod(path, 0o600)


def _load() -> Dict[str, Any]:
    path = _path("nats_access.json")
    with _lock:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("center") and isinstance(data.get("workers"), dict):
                return data
        except (OSError, ValueError, AttributeError):
            pass
        data = {"center": secrets.token_hex(24), "workers": {}}
        _save(data)
        return data


def _save(data: Dict[str, Any]) -> None:
    from core.atomic_json import atomic_write_json

    atomic_write_json(_path("nats_access.json"), data)


def _worker_permissions(worker_id: str) -> str:
    """登记 / 心跳 / 下线、交结果,和「建一个只收派给自己的活的消费者」所需的那几个 JetStream 接口。"""
    publish = ["galaxy.workers.>", "galaxy.tasks.result.*", "galaxy.task.result.*", "$JS.API.INFO"]
    publish.append("$JS.API.STREAM.NAMES")
    for durable, subject in (
        (f"worker-{worker_id}", f"galaxy.tasks.dispatch.{worker_id}"),
        (f"worker-{worker_id}-canonical", f"galaxy.task.dispatch.{worker_id}"),
    ):
        publish += [
            f"$JS.API.CONSUMER.INFO.GALAXY_TASKS.{durable}",
            f"$JS.API.CONSUMER.CREATE.GALAXY_TASKS.{durable}.{subject}",
            f"$JS.ACK.GALAXY_TASKS.{durable}.>",
        ]
    return f"publish: {json.dumps(publish)}, subscribe: {json.dumps([inbox_prefix(worker_id) + '.>'])}"


def inbox_prefix(worker_id: str) -> str:
    """回信地址也分开:共用 ``_INBOX`` 的话,一台执行端能听到中心和别的执行端收的每一条。"""
    return f"_INBOX_{worker_id}"


def write_config(store_dir: str = "") -> str:
    """按名单写出 NATS 的配置文件,返回内置那个 NATS 用的路径。``store_dir``:它的 JetStream 存哪(不给就沿用上次的)。

    写两份:内置的一份、容器里的一份(:func:`container_config`)—— 名单一样,只有存储目录不同。合成一份的话,
    谁后写谁算数,另一边重读时发现存储目录变了,会把整次重读拒绝掉:新配对的执行端连不上,被移除的断不开。
    """
    with _lock:
        data = _load()
        if store_dir and data.get("store_dir") != store_dir:
            data["store_dir"] = store_dir
            _save(data)
        users = [f'    {{ user: "{CENTER_USER}", password: "{data["center"]}" }}']
        for wid, password in sorted(data["workers"].items()):
            users.append(
                f'    {{ user: "{wid}", password: "{password}", permissions: {{ {_worker_permissions(wid)} }} }}'
            )
        body = "\n".join(users)
        # JetStream 的开关和存储目录都得写在文件里:留在命令行上的话,重读名单要么被整个拒绝,
        # 要么读完之后所有流都不应答(v2.10.24 实测)
        for path, where in ((_path("nats.conf"), data.get("store_dir") or "/data"), (container_config(), "/data")):
            _write_private(
                path,
                "# 由 core/nats_access.py 生成,不要手改\n"
                f"jetstream {{ store_dir: {json.dumps(where)} }}\n"
                f"authorization {{\n  users = [\n{body}\n  ]\n}}\n",
            )
    return _path("nats.conf")


def container_config() -> str:
    """容器里那个 NATS 挂载的配置文件(内容由 :func:`write_config` 写)。"""
    return _path("nats-container.conf")


def compose_environment(services: Iterable[str]) -> Dict[str, str]:
    """用 docker compose 起这些服务时的环境变量:有 NATS 的话,让它读上面那份名单 —— 没有凭据连不上,
    所以才对外开(执行端从别的机器连进来)。"""
    env = dict(os.environ)
    if "nats" in services:
        write_config()
        env.update(GALAXY_NATS_CONF=container_config(), GALAXY_NATS_BIND="0.0.0.0")
    return env


def _is_this_machine(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    # 只有本机自己的地址才绑得上
    with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.bind((host, 0))
            return True
        except OSError:
            return False


def connect_options(url: str) -> Dict[str, str]:
    """连 ``url`` 时要额外带的凭据:本机的总线带中心的;地址里自己写了凭据、或是别的机器的,不带。"""
    parts = urlsplit(url if "://" in url else f"nats://{url}")
    if parts.username or not _is_this_machine(parts.hostname or ""):
        return {}
    return {"user": CENTER_USER, "password": _load()["center"]}


def bus_port() -> int:
    """执行端该连这台电脑的哪个端口。总线不在这台电脑上就抛 ``ValueError``:那边的名单不归这里管。"""
    url = os.environ.get("GALAXY_NATS_URL", "").strip() or "nats://localhost:4222"
    parts = urlsplit(url if "://" in url else f"nats://{url}")
    if not _is_this_machine(parts.hostname or ""):
        raise ValueError("消息总线不在这台电脑上,执行端的凭据要到那边去发")
    return parts.port or 4222


def grant_worker(worker_id: str) -> Dict[str, str]:
    """给一台执行端发它自己的凭据(再配一次就换一份新的)。"""
    if not _WORKER_ID.fullmatch(worker_id) or worker_id == CENTER_USER:
        raise ValueError("执行端的名字只能用字母、数字、- 和 _,最长 64 个")
    password = secrets.token_hex(24)
    with _lock:
        data = _load()
        data["workers"][worker_id] = password
        _save(data)
        _apply()
    return {"user": worker_id, "password": password}


def revoke_worker(worker_id: str) -> bool:
    """收回一台执行端的凭据:它当场断开,也连不回来。没有这一台返回 ``False``。"""
    with _lock:
        data = _load()
        if data["workers"].pop(worker_id, None) is None:
            return False
        _save(data)
        _apply()
    return True


def _apply() -> None:
    from core.nats_server import reload_config

    reload_config(write_config())
