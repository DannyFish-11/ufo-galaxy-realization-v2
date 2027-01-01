"""core/headscale_join.py — 配对时给手表发一把"一次性进 tailnet 的钥匙"。

钥匙由谁签:自建的 headscale,或者填了管理密钥(``GALAXY_TAILSCALE_API_KEY``,选填)的 Tailscale 官方账号。
两家都没有时照样能用,只是每台设备要在浏览器里登录一次(``core/tailnet_self_join.py``)。

为什么手表需要这个
==================
手表装不了 Tailscale:Wear OS 把 VPN 授权做成了桩,任何 VpnService 类 App 都拿不到
授权(见 deploy/headscale/README.md 第 4 节)。所以手表 App 里嵌了一个用户态的
tailnet 进程(galaxy-wearos 仓的 ``tailnet/``),它自己以一台独立设备的身份加入
tailnet,出门在外也能**直连**这台电脑。

它第一次加入时需要一把 headscale 的预授权密钥(preauth key)。让人去电脑上敲
``headscale preauthkeys create`` 再把一长串字符手输进手表,这件事在小屏上不现实。
而配对这一刻,手表正好在和电脑说话 —— 就在这里把钥匙交过去。

这把钥匙的形状
==============
* **一次性**(reusable=false):用过即废。配对响应要是被截走,最多只能被用一次,
  而那一次正常情况下就是手表自己;
* **短命**(默认 10 分钟):配对完手表立刻就用,用不着更久;
* **非临时节点**(ephemeral=false):手表离线一阵子不该被 headscale 清掉,
  否则每次回来都要重新配对。节点身份存在手表本地,之后重连不再需要钥匙。

失败不连坐
==========
签不出钥匙(没配 headscale、密钥错、headscale 不在线)**不影响配对本身**:
手表照样拿到令牌与候选路径,在家的局域网直连不受影响。只是响应里明确写出
"为什么没有钥匙、怎么修",而不是静默少一个字段 —— 那会表现成"出门连不上",
而没人知道原因在这里。

配置
====
* ``GALAXY_HEADSCALE_URL``      headscale 地址(与电脑自己 ``tailscale up --login-server``
                                 用的是同一个;手表也向它登记)
* ``GALAXY_HEADSCALE_API_KEY``  headscale 的 API 密钥(``headscale apikeys create``)
* ``GALAXY_TAILSCALE_API_KEY``  Tailscale 官方账号的管理密钥(管理页 Settings → Keys 里生成,最长 90 天)。
                                 填了:新设备配对时直接进网、不用登录;移除设备时从 Tailscale 名单里一并删掉
* ``GALAXY_HEADSCALE_USER``     手表登记到哪个 headscale 用户下,默认 ``galaxy``
                                 (与 deploy/headscale/init.sh 建的一致)
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

#: 钥匙的默认有效期。配对完手表马上就用,不需要更久。
DEFAULT_KEY_TTL_S = 600.0

#: Tailscale 官方的会合服务器,和它的管理接口。
OFFICIAL_URL = "https://controlplane.tailscale.com"
OFFICIAL_API = "https://api.tailscale.com"

#: 对 headscale 的单次请求超时。配对请求本身在等这一步,不能拖。
HTTP_TIMEOUT_S = 8.0

HttpJson = Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Dict[str, Any]]


@dataclass(frozen=True)
class JoinGrant:
    """交给手表的那一份:往哪儿登记、凭什么登记、什么时候作废。"""

    control_url: str
    auth_key: str
    expires_at: float
    #: headscale 里这把钥匙的 id。**不交给设备** —— 网关自己留着,用来把之后出现的
    #: 那个节点认回到这台设备(见 core/tailnet_membership.py)。
    key_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"control_url": self.control_url, "auth_key": self.auth_key, "expires_at": self.expires_at}


class JoinUnavailable(Exception):
    """签不出钥匙。``reason`` 是稳定的机器码,``how_to_fix`` 是给人看的下一步。"""

    def __init__(self, reason: str, how_to_fix: str):
        super().__init__(reason)
        self.reason = reason
        self.how_to_fix = how_to_fix

    def to_dict(self) -> Dict[str, str]:
        return {"reason": self.reason, "how_to_fix": self.how_to_fix}


def _settings() -> Dict[str, str]:
    return {
        "url": os.getenv("GALAXY_HEADSCALE_URL", "").strip().rstrip("/"),
        "tailscale_key": os.getenv("GALAXY_TAILSCALE_API_KEY", "").strip(),
        "api_key": os.getenv("GALAXY_HEADSCALE_API_KEY", "").strip(),
        "user": os.getenv("GALAXY_HEADSCALE_USER", "").strip() or "galaxy",
    }


def join_status() -> Dict[str, Any]:
    """不发任何请求,只看配置齐不齐 —— 给路径状态盘用。"""
    s = _settings()
    if not s["url"] and s["tailscale_key"]:
        return {"configured": True, "reason": "", "how_to_fix": "", "control_url": OFFICIAL_URL, "user": ""}
    if not s["url"]:
        return {
            "configured": False,
            "reason": "no_headscale_url",
            "how_to_fix": "设 GALAXY_HEADSCALE_URL 为你自建的 headscale 地址(没有服务器就不用设:用 Tailscale 账号登录)",
        }
    if not s["api_key"]:
        return {
            "configured": False,
            "reason": "no_api_key",
            "how_to_fix": "在 headscale 上执行 `headscale apikeys create`,把结果填进 GALAXY_HEADSCALE_API_KEY",
        }
    return {"configured": True, "reason": "", "how_to_fix": "", "control_url": s["url"], "user": s["user"]}


def uses_official_account() -> bool:
    """没配自建的 headscale:会合点用 Tailscale 官方的。"""
    return not _settings()["url"]


def _default_http_json(
    method: str, url: str, headers: Dict[str, str], body: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 — 地址来自本机配置
        return json.loads(resp.read().decode("utf-8") or "{}")


def _pick(d: Dict[str, Any], *names: str) -> Any:
    """headscale 的 REST 网关不同版本用 camelCase 或 snake_case —— 两种都认。"""
    for n in names:
        if n in d:
            return d[n]
    return None


def _request(method: str, path: str, body: Optional[Dict[str, Any]], call: HttpJson) -> Dict[str, Any]:
    """对 headscale 发一次请求;所有失败都翻译成带修法的 :class:`JoinUnavailable`。"""
    status = join_status()
    if not status["configured"]:
        raise JoinUnavailable(status["reason"], status["how_to_fix"])
    s = _settings()
    who = "headscale" if s["url"] else "Tailscale"
    base, key = (s["url"], s["api_key"]) if s["url"] else (OFFICIAL_API, s["tailscale_key"])
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        return call(method, f"{base}{path}", headers, body)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise JoinUnavailable(
                "api_key_rejected",
                (
                    "headscale 拒绝了 GALAXY_HEADSCALE_API_KEY(过期或填错):重新 `headscale apikeys create`"
                    if s["url"]
                    else "Tailscale 不认这把管理密钥(过期或填错),重新生成一把填上;不填也能用,设备要各自登录一次"
                ),
            ) from exc
        raise JoinUnavailable(
            f"{who.lower()}_error",
            f"{who} 返回 HTTP {exc.code}" + (",看 headscale 日志" if s["url"] else ",过会儿再试"),
        ) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise JoinUnavailable(
            f"{who.lower()}_unreachable",
            f"连不上 {base}:" + ("确认 headscale 在运行、这台电脑能访问它" if s["url"] else "确认这台电脑能上网"),
        ) from exc
    except (ValueError, TypeError) as exc:
        raise JoinUnavailable("bad_response", f"{who} 的返回看不懂,可能版本不兼容") from exc


def issue_join_key(
    ttl_s: float = DEFAULT_KEY_TTL_S,
    *,
    reusable: bool = False,
    http_json: Optional[HttpJson] = None,
) -> JoinGrant:
    """要一把一次性、短命的预授权密钥。

    失败一律抛 :class:`JoinUnavailable`,带上可行动的修法。
    """
    s = _settings()
    call = http_json or _default_http_json
    if not s["url"] and s["tailscale_key"]:
        return _official_key(ttl_s, reusable, call)
    users = _request("GET", f"/api/v1/user?{urllib.parse.urlencode({'name': s['user']})}", None, call)
    match = [u for u in (_pick(users, "users") or []) if str(u.get("name")) == s["user"]]
    if not match:
        raise JoinUnavailable(
            "no_such_user",
            f"headscale 上没有用户 {s['user']!r}:执行 `headscale users create {s['user']}`,"
            "或把 GALAXY_HEADSCALE_USER 改成已有的用户",
        )
    expiration = datetime.fromtimestamp(time.time() + ttl_s, tz=timezone.utc)
    body = {
        # headscale 0.26 起按用户数字 id 指定(JSON 里 uint64 以字符串出现);
        # 更早的版本按用户名。先按 id,被拒再按名字 —— 两代部署都能用。
        "user": str(match[0].get("id", "")),
        "reusable": bool(reusable),
        "ephemeral": False,
        "expiration": expiration.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        created = _request("POST", "/api/v1/preauthkey", body, call)
    except JoinUnavailable as exc:
        if exc.reason != "headscale_error":
            raise
        created = _request("POST", "/api/v1/preauthkey", dict(body, user=s["user"]), call)

    key_obj = _pick(created, "preAuthKey", "pre_auth_key") or {}
    key = str(key_obj.get("key", "")).strip()
    if not key:
        raise JoinUnavailable("bad_response", "headscale 回了成功却没有给出密钥,可能版本不兼容")
    return JoinGrant(
        control_url=s["url"],
        auth_key=key,
        expires_at=expiration.timestamp(),
        key_id=str(key_obj.get("id", "")),
    )


def _official_key(ttl_s: float, reusable: bool, call: HttpJson) -> JoinGrant:
    """官方账号签的钥匙:设备归账号主人名下,和他自己登录进来的一样。"""
    body = {
        "capabilities": {"devices": {"create": {"reusable": reusable, "ephemeral": False, "preauthorized": True}}},
        "expirySeconds": int(ttl_s),
    }
    made = _request("POST", "/api/v2/tailnet/-/keys", body, call)
    key = str(made.get("key") or "").strip()
    if not key:
        raise JoinUnavailable("bad_response", "Tailscale 回了成功却没有给出密钥")
    # 官方的名单里不写设备是凭哪把钥匙进来的,key_id 认不回设备 —— 不记,靠设备自己报的名字认
    return JoinGrant(control_url=OFFICIAL_URL, auth_key=key, expires_at=time.time() + ttl_s)


@dataclass(frozen=True)
class TailnetNode:
    """内网里的一台机器(tailnet 的一个成员)。"""

    node_id: str
    name: str
    ips: Tuple[str, ...]
    online: bool
    last_seen: str
    #: 它是凭哪一把预授权密钥加入的 —— 配对时记下的 key_id 靠它认回设备。
    pre_auth_key_id: str = ""
    os: str = ""
    #: 数据直接到它那里(不经中继);不知道时为 ``None``
    direct: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "name": self.name,
            "ips": list(self.ips),
            "online": self.online,
            "last_seen": self.last_seen,
            "os": self.os,
            "direct": self.direct,
        }


def _timestamp_text(v: Any) -> str:
    if isinstance(v, dict):  # {"seconds": ...}(部分版本的形状)
        try:
            return datetime.fromtimestamp(int(v.get("seconds", 0)), tz=timezone.utc).isoformat()
        except (TypeError, ValueError):
            return ""
    return str(v or "")


def list_nodes(*, http_json: Optional[HttpJson] = None) -> List[TailnetNode]:
    """headscale 上现有的全部节点。"""
    data = _request("GET", "/api/v1/node", None, http_json or _default_http_json)
    out: List[TailnetNode] = []
    for n in _pick(data, "nodes") or []:
        pak = _pick(n, "preAuthKey", "pre_auth_key") or {}
        out.append(
            TailnetNode(
                node_id=str(n.get("id", "")),
                name=str(_pick(n, "givenName", "given_name") or n.get("name") or ""),
                ips=tuple(str(ip) for ip in (_pick(n, "ipAddresses", "ip_addresses") or [])),
                online=bool(n.get("online", False)),
                last_seen=_timestamp_text(_pick(n, "lastSeen", "last_seen")),
                pre_auth_key_id=str(pak.get("id", "") if isinstance(pak, dict) else ""),
            )
        )
    return out


def delete_node(node_id: str, *, http_json: Optional[HttpJson] = None) -> None:
    """把一台机器踢出 tailnet —— 它的节点身份作废,之后再也连不进来。"""
    if not _settings()["url"]:
        if not str(node_id).isalnum():
            raise JoinUnavailable("bad_node_id", "节点 id 只有字母和数字")
        _request("DELETE", f"/api/v2/device/{node_id}", None, http_json or _default_http_json)
        return
    if not str(node_id).isdigit():
        raise JoinUnavailable("bad_node_id", "节点 id 应当是数字")
    _request("DELETE", f"/api/v1/node/{node_id}", None, http_json or _default_http_json)
