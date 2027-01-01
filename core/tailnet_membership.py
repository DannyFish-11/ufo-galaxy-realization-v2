"""core/tailnet_membership.py — 设备列表与内网名单的对账:哪台设备在 tailnet 里是谁。

内网名单从哪来(:func:`_nodes`):自建的问 headscale;官方账号的,这台电脑自己在网里就看得到同一个网里有谁 ——
自带的内网程序报上来的,或者装着的 Tailscale 客户端说的。不用去 Tailscale 网页,也不用管理密钥。

为什么要对账
============
这套系统里有两份"我有哪些设备"的清单,各管一半:

* **设备列表**(``/api/v1/devices``,UDM + 配对簿):哪些设备配过对、此刻连没连着网关;
* **内网名单**:哪些机器是 tailnet 的成员、此刻在不在线。

两份各自都对,但分开看就答不了最实际的问题:"我的手表出门能不能直连?"
(= 它在不在 tailnet 里、在不在线)、"这台 100.64.0.7 是谁?"、"手表丢了,
它还能不能进我的网?"。所以这里把第二份并进第一份:每台设备多一栏 ``tailnet``,
不属于任何已知设备的节点单列为 ``tailnet_only``(比如你的笔记本)。

怎么认
======
按可靠程度依次试:

1. **配对时记下的钥匙** —— 网关给手表签钥匙时记下 key_id,headscale 的节点上带着
   它是凭哪把钥匙加入的。这是一一对应,不会认错;
2. **节点名** —— 手表用 ``galaxy-watch-<设备 id 前 6 位>``、手机用 ``galaxy-phone-<…>`` 当名字;
3. **地址** —— 设备连网关时的来源地址若在 tailnet 段里,就是那个节点。

一个都对不上的节点不猜,归入 ``tailnet_only``。

移除设备 = 收回网络
====================
在面板上移除一台已配对的设备时,它在内网里的节点一并删除。否则丢了的手表
仍是你 tailnet 的正式成员 —— 配对令牌作废了,网却还通着。官方账号要填了管理密钥才删得掉名单里那一条;
没填的,令牌和连接照样收回(它进得了网也连不上智能体),如实说名单里还留着。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.agent_identity import network_name
from core.headscale_join import (
    JoinGrant,
    JoinUnavailable,
    TailnetNode,
    delete_node,
    join_status,
    list_nodes,
    uses_official_account,
)

logger = logging.getLogger("Galaxy.TailnetMembership")

#: 节点表缓存秒数。设备列表会被面板频繁拉,不能每次都去问 headscale。
NODES_CACHE_S = 10.0


def _store_path() -> str:
    explicit = os.getenv("GALAXY_TAILNET_MEMBERSHIP_PATH", "").strip()
    if explicit:
        return explicit
    base = os.getenv("GALAXY_DATA_DIR", "").strip() or os.path.join(os.getcwd(), "data")
    return os.path.join(base, "tailnet_membership.json")


_lock = threading.Lock()
_cache: Tuple[float, List[TailnetNode]] = (0.0, [])


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        with open(_store_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("tailnet 成员记录读不出来(不等于没有):%s", exc)
        return {}


def _save(data: Dict[str, Dict[str, Any]]) -> None:
    path = _store_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def record_grant(device_id: str, grant: JoinGrant) -> None:
    """配对时:记下"给这台设备签了哪把钥匙"。之后凭它把节点认回设备。"""
    if not device_id or not grant.key_id:
        return
    with _lock:
        data = _load()
        data[device_id] = {"key_id": grant.key_id, "issued_at": time.time()}
        _save(data)


def _tail(device_id: str) -> str:
    return "".join(c for c in device_id.lower() if c.isascii() and c.isalnum())[:6]


def watch_hostname(device_id: str) -> str:
    """与手表 tailnet 进程取的名字同一规则(galaxy-wearos TailnetProtocol.hostnameFor)。"""
    tail = _tail(device_id)
    return f"galaxy-watch-{tail}" if tail else "galaxy-watch"


def phone_hostname(device_id: str) -> str:
    """与手机取的名字同一规则(安卓仓 phone 的 PrivateNetwork.hostnameFor):去掉人人都一样的 ``android-`` 再取 6 位。"""
    return f"galaxy-phone-{_tail(device_id.lower().removeprefix('android-'))}"


def _named(node: TailnetNode, name: str) -> bool:
    """重名的(重装过、旧的那条还在名单里)会被加上 ``-1`` 这样的尾巴。"""
    return node.name == name or (node.name.startswith(f"{name}-") and node.name[len(name) + 1 :].isdigit())


def _seen_from_here() -> Optional[List[TailnetNode]]:
    """官方账号:这台电脑看到的同一个网里的设备;它自己不在网里时为 ``None``。"""
    from core.tailnet_node import get_tailnet_node

    node = get_tailnet_node()
    if node.running:
        peers = node.peers
    else:
        peers = _client_peers()
    if peers is None:
        return None
    return [
        TailnetNode(
            node_id=str(p.get("id") or ""),
            name=str(p.get("name") or ""),
            ips=tuple(p.get("ips") or ()),
            online=bool(p.get("online")),
            last_seen=str(p.get("last_seen") or ""),
            os=str(p.get("os") or ""),
            direct=bool(p.get("direct")),
        )
        for p in peers
    ]


def _client_peers() -> Optional[List[Dict[str, Any]]]:
    """装着的 Tailscale 客户端看到的,字段和自带的程序报的一样。"""
    if shutil.which("tailscale") is None:
        return None
    from core.tailnet_self_join import _run

    try:
        status = json.loads(_run(["tailscale", "status", "--json"]).stdout or "{}")
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    if status.get("BackendState") != "Running":
        return None
    return [
        {
            "id": p.get("ID"),
            "name": p.get("HostName"),
            "os": p.get("OS"),
            "ips": p.get("TailscaleIPs"),
            "online": p.get("Online"),
            "last_seen": "" if p.get("Online") else p.get("LastSeen"),
            "direct": bool(p.get("CurAddr")),
        }
        for p in (status.get("Peer") or {}).values()
        if p.get("HostName") and p.get("TailscaleIPs") and not p.get("ShareeNode")
    ]


def roster(*, fresh: bool = False) -> Optional[List[TailnetNode]]:
    """内网里现在有谁;没有哪里可问(没配、这台电脑不在网里)时为 ``None``。"""
    global _cache
    if uses_official_account():
        return _seen_from_here()
    if not join_status()["configured"]:
        return None
    now = time.monotonic()
    if not fresh and now - _cache[0] < NODES_CACHE_S:
        return list(_cache[1])
    nodes = list_nodes()
    _cache = (now, nodes)
    return list(nodes)


def invalidate_cache() -> None:
    global _cache
    _cache = (0.0, [])


def match_nodes(
    devices: Iterable[Dict[str, Any]],
    nodes: List[TailnetNode],
    grants: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, TailnetNode], List[TailnetNode]]:
    """把节点认回设备。纯函数,便于单测。

    返回 ``(device_id → 节点, 没认出来的节点)``。
    """
    remaining = list(nodes)
    by_device: Dict[str, TailnetNode] = {}

    def take(pred) -> Optional[TailnetNode]:
        for n in remaining:
            if pred(n):
                remaining.remove(n)
                return n
        return None

    devs = [d for d in devices if d.get("device_id")]
    # 1) 配对时签的钥匙 —— 一一对应,最可靠,先认
    for d in devs:
        kid = str((grants.get(d["device_id"]) or {}).get("key_id") or "")
        if kid:
            n = take(lambda n, kid=kid: n.pre_auth_key_id == kid)
            if n:
                by_device[d["device_id"]] = n
    # 2) 设备自己取的节点名;同名的先认在线的那条
    remaining.sort(key=lambda n: not n.online)
    for d in devs:
        if d["device_id"] in by_device:
            continue
        # 电脑上的客户端直接拿设备 id 当名字
        own = re.sub(r"[^a-z0-9]+", "-", d["device_id"].lower()).strip("-")
        names = (watch_hostname(d["device_id"]), phone_hostname(d["device_id"]), own)
        n = take(lambda n, names=names: any(_named(n, name) for name in names))
        if n:
            by_device[d["device_id"]] = n
    # 3) 设备连网关时的来源地址
    for d in devs:
        if d["device_id"] in by_device:
            continue
        ip = str(d.get("remote_ip") or (d.get("metadata") or {}).get("ip") or "")
        if ip:
            n = take(lambda n, ip=ip: ip in n.ips)
            if n:
                by_device[d["device_id"]] = n
    return by_device, remaining


def annotate(devices: List[Dict[str, Any]]) -> Dict[str, Any]:
    """给设备列表每一项加上 ``tailnet`` 一栏,并给出没认出来的节点。

    没有内网、或者这一刻问不到时,**不影响设备列表本身**:每台设备的
    ``tailnet`` 为 null,另附一句为什么。
    """
    try:
        nodes = roster()
    except JoinUnavailable as exc:
        for d in devices:
            d["tailnet"] = None
        return {"configured": True, "reachable": False, "reason": exc.reason, "tailnet_only": []}
    if nodes is None:
        for d in devices:
            d["tailnet"] = None
        reason = join_status()["reason"] or "computer_not_in_the_network"
        return {"configured": False, "reason": reason, "tailnet_only": []}
    by_device, unmatched = match_nodes(devices, nodes, _load())
    for d in devices:
        n = by_device.get(d.get("device_id", ""))
        d["tailnet"] = n.to_dict() if n else None
    return {
        "configured": True,
        "reachable": True,
        "reason": "",
        # 智能体自己以前留下的那一条(换过电脑、重装过)不是别的设备
        "tailnet_only": [n.to_dict() for n in unmatched if not _named(n, network_name())],
    }


def forget_device(device_id: str, device: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """移除设备时把它踢出 tailnet。返回做了什么,供面板如实展示。"""
    with _lock:
        grants = _load()
        grant = grants.pop(device_id, None)
        if grant is not None:
            _save(grants)
    try:
        nodes = roster(fresh=True)
        if nodes is None:
            return {"tailnet_removed": False, "reason": "not_configured"}
        by_device, _ = match_nodes(
            [device or {"device_id": device_id}],
            nodes,
            {device_id: grant} if grant else {},
        )
        node = by_device.get(device_id)
        if node is None:
            return {"tailnet_removed": False, "reason": "not_in_tailnet"}
        if not join_status()["configured"]:
            return {
                "tailnet_removed": False,
                "reason": "no_management_key",
                "how_to_fix": "它已经连不上智能体了,只是 Tailscale 的名单里还留着。填了 Tailscale 管理密钥就能一起删掉",
                "node": node.to_dict(),
            }
        delete_node(node.node_id)
        invalidate_cache()
        logger.info("已把 %s 移出 tailnet(节点 %s %s)", device_id, node.node_id, node.name)
        return {"tailnet_removed": True, "node": node.to_dict()}
    except JoinUnavailable as exc:
        # 配对簿里已经删了;网没收回要说清楚。
        logger.warning("移除 %s 时没能把它移出 tailnet:%s", device_id, exc.reason)
        return {"tailnet_removed": False, "reason": exc.reason, "how_to_fix": exc.how_to_fix}
