"""core/device_onboarding/ha_login.py — 登录一次 Home Assistant,换来一枚长期令牌。

原先要人自己去 HA 的个人资料页建「长期访问令牌」,再把地址和令牌抄进设置。现在:扫到它 → 打开它自己的登录页 →
人登录 → 它带着一次性的 code 回到这台电脑 → 我们换成长期令牌,交给调用方存进设置。密码只在 HA 的网页上输,
这边看不到。走的是 HA 公开的登录协议(IndieAuth:``client_id`` 是本机网址,不用事先注册应用)。
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Dict, NamedTuple, Optional
from urllib.parse import urlencode, urlsplit

from core import lan_services
from core.device_onboarding import ha_client
from core.device_onboarding.models import Candidate, CandidateStatus

CALLBACK = "/api/v1/home-assistant/callback"
#: 登录网址多久作废
LOGIN_TTL_S = 1800.0
#: HA 令牌的有效期(天);HA 自己网页上建的也是 10 年
TOKEN_DAYS = 3650


class _Pending(NamedTuple):
    hub: str
    then: str
    until: float


_pending: Dict[str, _Pending] = {}


def hub_address(cand: Candidate) -> str:
    """它的网址。用扫到的地址(``.local`` 名字不是每台电脑都解得开);它自己说用 https 的,照它给的(证书只认名字)。"""
    told = str(cand.properties.get("internal_url") or cand.properties.get("base_url") or "").strip().rstrip("/")
    if told.startswith("https://") and urlsplit(told).hostname:
        return told
    host = next(iter(cand.addresses), "")
    host = f"[{host}]" if ":" in host else host
    return f"http://{host}:{int(cand.properties.get('port') or 8123)}" if host else ""


def found_hub() -> str:
    """网络里此刻看得见的 Home Assistant 的网址;没有就是空串。"""
    from core.device_onboarding.service import get_onboarding_service

    for c in get_onboarding_service().candidates.values():
        if c.present and c.status != CandidateStatus.IGNORED.value and is_hub(c.properties):
            return hub_address(c)
    return ""


def is_hub(properties: Dict[str, Any]) -> bool:
    return str(properties.get("service_type") or "").startswith(lan_services.HOME_ASSISTANT)


def _here() -> str:
    from core.oauth_connectors import _base_url

    return _base_url()


def login_url(hub: str, *, then: str = "") -> str:
    """HA 的登录页网址。*then*:登录好以后接着接入哪个候选。"""
    now = time.time()
    for old in [s for s, p in _pending.items() if p.until < now]:
        _pending.pop(old, None)
    state = secrets.token_urlsafe(24)
    _pending[state] = _Pending(hub, then, now + LOGIN_TTL_S)
    query = urlencode({"client_id": _here() + "/", "redirect_uri": _here() + CALLBACK, "state": state})
    return f"{hub}/auth/authorize?{query}"


async def finish(code: str, state: str) -> Dict[str, str]:
    """回来的 code 换长期令牌。返回 ``{url, token, then}``;不成抛 :class:`ha_client.HAUnavailable`。"""
    import httpx

    p: Optional[_Pending] = _pending.pop(state or "", None)
    if p is None or p.until < time.time() or not code:
        raise ha_client.HAUnavailable("这次登录已经失效,回到面板再点一次「接入」")
    form = {"grant_type": "authorization_code", "code": code, "client_id": _here() + "/"}
    try:
        async with httpx.AsyncClient(timeout=ha_client.REST_TIMEOUT_S) as client:
            resp = await client.post(f"{p.hub}/auth/token", data=form)
        short = str(resp.json().get("access_token") or "") if resp.status_code == 200 else ""
    except (httpx.HTTPError, ValueError) as exc:
        raise ha_client.HAUnavailable(f"连不上 Home Assistant({exc.__class__.__name__})") from exc
    if not short:
        raise ha_client.HAUnavailable(f"Home Assistant 没认这次登录(HTTP {resp.status_code})")
    login = {"url": p.hub, "token": short}
    user = await ha_client.ha_ws_command({"type": "auth/current_user"}, settings=login)
    if not (user or {}).get("is_admin"):
        raise ha_client.HAUnavailable("这个 Home Assistant 账号不是管理员,加不了设备;换管理员账号再登录一次")
    token = await ha_client.ha_ws_command(
        # 名字不能和已有的重复,所以带上日期
        {
            "type": "auth/long_lived_access_token",
            "client_name": f"Galaxy {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "lifespan": TOKEN_DAYS,
        },
        settings=login,
    )
    return {"url": p.hub, "token": str(token), "then": p.then}
