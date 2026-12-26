"""
core/oauth_connectors.py — 自建 OAuth 连接器(阶段2b,A 方案)
=================================================================

面板节点名单台上「连接 Gmail / GitHub / Notion…」的后端。**全本地、不依赖第三方**:
你在各服务自建一次 OAuth App(拿到 client_id/secret 填进来),之后用户点「连接」
就是标准一键授权,token 存本机(runtime/oauth_connectors.json,已 gitignore)。

覆盖审计出的连接器节点:
  github  → Node_11 GitHub, Node_106 GitHubFlow
  google  → Node_16 Gmail, Node_123 Calendar(同一 Google OAuth,合并 scope)
  slack   → Node_10 Slack
  notion  → Node_21 Notion
  discord → Node_26 Discord(只能贴机器人令牌:网页登录给的令牌发不了消息)

节点用 :func:`token_for` 拿令牌(快过期自动续)。要连接时,模型把 :func:`connect_url` 那一页给人 ——
贴一个令牌,或者填自建应用再网页登录。

流程:
  1. 首次:POST /credentials(或连接页)存该服务的 client_id/secret(你自建 App 得到)。
  2. 授权:GET /authorize → 302 跳到服务授权页(带 redirect_uri + state)。
  3. 回调:GET /callback?code=... → 用 code 换 access_token,存本机。
  4. 断开:POST /disconnect 删 token。

redirect_uri 固定为 http://localhost:{port}/api/v1/connectors/{service}/callback —
你在创建 OAuth App 时把它登记为回调地址即可。全程容错。
"""

from __future__ import annotations

import json
import logging
import os
import secrets as _secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.atomic_json import atomic_write_json
from core.data_paths import state_file

logger = logging.getLogger("Galaxy.OAuthConnectors")

_ROOT = Path(__file__).resolve().parent.parent
_STORE = Path(state_file("oauth_connectors.json", str(_ROOT / "runtime")))  # 随数据目录走;runtime/ 里已有的继续用

# 每个服务的 OAuth 端点 + scope + 自建 App 的文档链接(前端首次没配时提示用)。
CONNECTORS: Dict[str, Dict[str, Any]] = {
    "github": {
        "label": "GitHub",
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "scope": "repo read:user user:email",
        "create_app_url": "https://github.com/settings/developers",
        "create_hint": "New OAuth App;Authorization callback URL 填下方 redirect_uri",
    },
    "google": {
        "label": "Google (Gmail / Calendar)",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/calendar",
        "extra_authorize": {"access_type": "offline", "prompt": "consent"},
        "create_app_url": "https://console.cloud.google.com/apis/credentials",
        "create_hint": "创建 OAuth client ID(Web);已获授权重定向 URI 填下方 redirect_uri",
    },
    "slack": {
        "label": "Slack",
        "authorize_url": "https://slack.com/oauth/v2/authorize",
        "token_url": "https://slack.com/api/oauth.v2.access",
        "scope": "chat:write channels:read channels:history channels:manage users:read reactions:write",
        "create_app_url": "https://api.slack.com/apps",
        "create_hint": "Create New App → OAuth & Permissions;Redirect URLs 填下方 redirect_uri",
    },
    "notion": {
        "label": "Notion",
        "authorize_url": "https://api.notion.com/v1/oauth/authorize",
        "token_url": "https://api.notion.com/v1/oauth/token",
        "scope": "",
        "extra_authorize": {"owner": "user"},
        "create_app_url": "https://www.notion.so/my-integrations",
        "create_hint": "New integration(Public);Redirect URI 填下方 redirect_uri",
        # Notion 的 token 端点跟其余四家不一样:不接受 body 里带 client_id/secret,
        # 要求 HTTP Basic(client_id:client_secret)+ JSON body。按标准 OAuth2
        # form-encoded 发会被判无效凭证,换 token 必然失败——见 handle_callback()。
        "token_auth": "basic_json",
    },
    # Discord 发消息只认机器人令牌,网页登录给的是「这个人是谁」的令牌,发不了 —— 所以只能贴。
    "discord": {
        "label": "Discord",
        "create_app_url": "https://discord.com/developers/applications",
        "create_hint": "New Application → Bot → Reset Token,把机器人令牌贴过来;再用 OAuth2 → URL Generator 把它邀请进服务器",
    },
}

# 服务 → 用户信息接口(拿真实账号名用于面板展示;为空表示账号名直接从 token
# 响应本身取,见 _extract_account())。github/discord 的 token 响应里不含
# 用户信息，需要额外一次 Bearer 请求。
_USERINFO_URL: Dict[str, str] = {
    "github": "https://api.github.com/user",
    "google": "https://www.googleapis.com/oauth2/v3/userinfo",
}

#: 贴进来的令牌先拿去问一句「我是谁」,认得才存;账号名从回答里取
_WHOAMI: Dict[str, Tuple[str, Dict[str, str]]] = {
    "github": ("https://api.github.com/user", {"Authorization": "Bearer {token}"}),
    "slack": ("https://slack.com/api/auth.test", {"Authorization": "Bearer {token}"}),
    "notion": (
        "https://api.notion.com/v1/users/me",
        {"Authorization": "Bearer {token}", "Notion-Version": "2022-06-28"},
    ),
    "discord": ("https://discord.com/api/v10/users/@me", {"Authorization": "Bot {token}"}),
}

#: 没登录时节点照旧认的环境变量
TOKEN_ENV: Dict[str, str] = {
    "github": "GITHUB_TOKEN",
    "slack": "SLACK_BOT_TOKEN",
    "notion": "NOTION_API_KEY",
    "discord": "DISCORD_BOT_TOKEN",
}


def _extract_account(service: str, tok: Dict[str, Any], userinfo: Optional[Dict[str, Any]]) -> Optional[str]:
    """从 token 响应本身或额外的 userinfo 请求里提取一个人类可读账号名。

    每家 OAuth 服务的字段形状都不一样(核实过官方文档/真实响应体):
      - github:  token 响应无用户信息 → userinfo 是 /user，取 login
      - google:  token 响应无用户信息 → userinfo 是 /userinfo，取 email
      - slack:   token 响应自带 team.name(+ authed_user.id)，无需额外请求
      - notion:  token 响应自带 workspace_name，无需额外请求
    取不到就返回 None(不影响连接成功——账号名只是展示用)。
    """
    try:
        if service == "github" and userinfo:
            return userinfo.get("login")
        if service == "google" and userinfo:
            return userinfo.get("email")
        if service == "slack":
            team = tok.get("team") or {}
            return team.get("name") or (tok.get("authed_user") or {}).get("id")
        if service == "notion":
            return tok.get("workspace_name")
    except Exception:  # noqa: BLE001
        pass
    return None


# 节点编号 → 连接器服务(供前端在节点卡上显示「连接」)。
NODE_TO_SERVICE: Dict[int, str] = {
    11: "github",
    106: "github",
    16: "google",
    123: "google",
    10: "slack",
    21: "notion",
    26: "discord",
}


def _load() -> Dict[str, Any]:
    try:
        if _STORE.exists():
            return json.loads(_STORE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save(data: Dict[str, Any]) -> None:
    try:
        _STORE.parent.mkdir(parents=True, exist_ok=True)
        # 这里存的是各家 OAuth 的令牌，写坏等于所有已授权连接器一起掉线。
        atomic_write_json(_STORE, data, indent=2, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug("写 oauth_connectors.json 失败: %s", exc)


def _base_url() -> str:
    from core.electron_launch_guard import resolve_gateway_port
    from core.gateway_tls import tls_paths

    return f"{'https' if tls_paths() else 'http'}://localhost:{resolve_gateway_port()}"


def redirect_uri(service: str) -> str:
    return f"{_base_url()}/api/v1/connectors/{service}/callback"


def set_credentials(service: str, client_id: str, client_secret: str) -> Dict[str, Any]:
    if service not in CONNECTORS:
        return {"ok": False, "error": f"未知连接器: {service}"}
    data = _load()
    entry = data.get(service, {})
    entry["client_id"] = (client_id or "").strip()
    entry["client_secret"] = (client_secret or "").strip()
    data[service] = entry
    _save(data)
    return {"ok": True, "service": service}


def _status(service: str, entry: Dict[str, Any]) -> str:
    if entry.get("access_token"):
        return "expired" if entry.get("expired") else "connected"
    return "disconnected" if entry.get("client_id") and entry.get("client_secret") else "needs_config"


def list_connectors() -> Dict[str, Any]:
    data = _load()
    out: List[Dict[str, Any]] = []
    for svc, meta in CONNECTORS.items():
        entry = data.get(svc, {})
        out.append(
            {
                "service": svc,
                "label": meta["label"],
                "status": _status(svc, entry),
                "account": entry.get("account"),
                "redirect_uri": redirect_uri(svc),
                "create_app_url": meta.get("create_app_url"),
                "create_hint": meta.get("create_hint"),
                "has_client_id": bool(entry.get("client_id")),
            }
        )
    return {"connectors": out, "node_to_service": NODE_TO_SERVICE}


def build_authorize_url(service: str) -> Tuple[Optional[str], Optional[str]]:
    """返回 (authorize_url, error)。生成带 state 的授权链接并暂存 state 防 CSRF。"""
    meta = CONNECTORS.get(service)
    if not meta or not meta.get("authorize_url"):
        return None, f"{service} 不支持网页登录"
    data = _load()
    entry = data.get(service, {})
    if not entry.get("client_id"):
        return None, "needs_config"
    state = _secrets.token_urlsafe(24)
    entry["_state"] = state
    data[service] = entry
    _save(data)
    from urllib.parse import urlencode

    params = {
        "client_id": entry["client_id"],
        "redirect_uri": redirect_uri(service),
        "response_type": "code",
        "state": state,
    }
    if meta.get("scope"):
        params["scope"] = meta["scope"]
    params.update(meta.get("extra_authorize", {}))
    return f"{meta['authorize_url']}?{urlencode(params)}", None


async def handle_callback(service: str, code: str, state: str) -> Dict[str, Any]:
    """用 code 换 token 并存本机。校验 state。"""
    meta = CONNECTORS.get(service)
    if not meta or not meta.get("token_url"):
        return {"ok": False, "error": f"{service} 不支持网页登录"}
    data = _load()
    entry = data.get(service, {})
    if not code:
        return {"ok": False, "error": "缺少 code"}
    # 修复 CSRF 绕过:原条件 `if state and entry.get("_state") and ...` 在【传入 state
    # 为空】时整体短路、跳过校验——攻击者只要省略 state 就能绕过 CSRF 防护。正确做法:
    # 回调【必须】带着我们发起时存下的那个 state;没发起过就来的回调也拒绝(别人能拿自己的 code 塞进来)。
    stored_state = entry.get("_state")
    if not stored_state or state != stored_state:
        return {"ok": False, "error": "state 校验失败(可能是过期或 CSRF)"}
    try:
        import httpx

        headers = {"Accept": "application/json"}
        async with httpx.AsyncClient(timeout=20.0) as client:
            if meta.get("token_auth") == "basic_json":
                # Notion: 凭证走 HTTP Basic,body 是 JSON(不是 form)——见 CONNECTORS 里的注释。
                r = await client.post(
                    meta["token_url"],
                    json={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri(service),
                    },
                    headers=headers,
                    auth=httpx.BasicAuth(entry.get("client_id", ""), entry.get("client_secret", "")),
                )
            else:
                payload = {
                    "client_id": entry.get("client_id"),
                    "client_secret": entry.get("client_secret"),
                    "code": code,
                    "redirect_uri": redirect_uri(service),
                    "grant_type": "authorization_code",
                }
                r = await client.post(meta["token_url"], data=payload, headers=headers)
            tok = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}

            access = tok.get("access_token")
            if not access:
                return {"ok": False, "error": f"换取 token 失败: {tok.get('error') or r.text[:120]}"}
            _remember(entry, tok)
            entry.pop("_state", None)

            # 拿真实账号名(不同服务字段不同,见 _extract_account 的文档注释)。
            userinfo: Optional[Dict[str, Any]] = None
            userinfo_url = _USERINFO_URL.get(service)
            if userinfo_url:
                try:
                    ur = await client.get(
                        userinfo_url,
                        headers={
                            "Authorization": f"Bearer {access}",
                            "Accept": "application/json",
                            # GitHub 要求带 User-Agent，否则部分端点拒绝匿名 UA。
                            "User-Agent": "Galaxy-OAuth-Connector",
                        },
                    )
                    if ur.status_code == 200:
                        userinfo = ur.json()
                    else:
                        logger.debug("获取 %s 用户信息失败(status=%s)——不影响连接本身", service, ur.status_code)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("获取 %s 用户信息异常(非致命): %s", service, exc)
            entry["account"] = _extract_account(service, tok, userinfo)

        data[service] = entry
        _save(data)
        logger.info("OAuth 连接成功: %s (账号=%s)", service, entry.get("account") or "未知")
        return {"ok": True, "service": service, "account": entry.get("account")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def disconnect(service: str) -> Dict[str, Any]:
    data = _load()
    if service in data:
        for k in ("access_token", "refresh_token", "expires_at", "expired", "account", "_state"):
            data[service].pop(k, None)
        _save(data)
    return {"ok": True, "service": service}


# ── 节点拿令牌 ────────────────────────────────────────────────────────────────
# 此前登录得来的令牌只存在文件里、面板上写着「已连接」,节点读的却是环境变量,登录了也用不上;
# Google 的令牌一小时过期,也没有人续。

#: 离过期不到这么多秒就先续
_REFRESH_AHEAD_S = 120
_refresh_lock = threading.Lock()


def _remember(entry: Dict[str, Any], tok: Dict[str, Any]) -> None:
    """把一次令牌回答记进这条连接(续期回答里没有新的续期令牌时,旧的照用)。"""
    entry["access_token"] = tok["access_token"]
    if tok.get("refresh_token"):
        entry["refresh_token"] = tok["refresh_token"]
    entry.pop("expired", None)
    entry.pop("expires_at", None)
    if tok.get("expires_in"):
        entry["expires_at"] = time.time() + float(tok["expires_in"])


def token_for(service: str) -> str:
    """这个服务现在能用的令牌:登录来的优先(快过期就先续),没登录就用环境变量里的;都没有是空串。

    续期要发一次请求(阻塞),所以 :func:`core.node_tools` 在调节点之前先在工作线程里叫一次,节点里再叫就是现成的。
    """
    entry = _load().get(service) or {}
    if entry.get("access_token") and entry.get("expires_at", float("inf")) - time.time() < _REFRESH_AHEAD_S:
        entry = _refresh(service)
    if entry.get("access_token") and not entry.get("expired"):
        return str(entry["access_token"])
    return os.environ.get(TOKEN_ENV.get(service, ""), "").strip()


def _refresh(service: str) -> Dict[str, Any]:
    with _refresh_lock:
        data = _load()
        entry = data.get(service) or {}
        if entry.get("expires_at", float("inf")) - time.time() >= _REFRESH_AHEAD_S:
            return entry  # 等锁的时候别人续好了
        try:
            import httpx

            if not entry.get("refresh_token"):
                raise PermissionError("没有续期令牌")
            answer = httpx.post(
                CONNECTORS[service]["token_url"],
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": entry["refresh_token"],
                    "client_id": entry.get("client_id"),
                    "client_secret": entry.get("client_secret"),
                },
                headers={"Accept": "application/json"},
                timeout=20,
            )
            tok = answer.json()
            if not tok.get("access_token"):
                raise PermissionError(tok.get("error") or f"HTTP {answer.status_code}")
            _remember(entry, tok)
        except PermissionError as exc:  # 对面说这份登录不算数了:要人重新登录
            logger.warning("%s 的登录续不上了,要重新登录: %s", service, exc)
            entry["expired"] = True
        except Exception as exc:  # noqa: BLE001 — 网没通:没到点的旧令牌还能用一会儿,下次再续
            logger.warning("%s 的令牌这次没续上: %s", service, exc)
            return {} if entry["expires_at"] <= time.time() else entry
        data[service] = entry
        _save(data)
        return entry


async def save_pasted_token(service: str, token: str) -> Dict[str, Any]:
    """人直接贴来的令牌:先问对面一句「我是谁」,认得才存。"""
    if service not in _WHOAMI:
        return {"ok": False, "error": f"{service} 只能网页登录,不能贴令牌"}
    import httpx

    url, headers = _WHOAMI[service]
    token = (token or "").strip()
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            answer = await client.get(url, headers={k: v.format(token=token) for k, v in headers.items()})
        said = answer.json()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"没连上 {CONNECTORS[service]['label']}: {exc}"}
    if answer.status_code != 200 or said.get("ok") is False:
        return {
            "ok": False,
            "error": f"{CONNECTORS[service]['label']} 不认这个令牌({said.get('error') or answer.status_code})",
        }
    account = said.get("login") or said.get("team") or said.get("name") or said.get("username")
    data = _load()
    entry = data.setdefault(service, {})
    for stale in ("refresh_token", "_state"):
        entry.pop(stale, None)
    _remember(entry, {"access_token": token})
    entry["account"] = account
    _save(data)
    return {"ok": True, "service": service, "account": account}


# ── 连接页 ────────────────────────────────────────────────────────────────────

#: 不登录也能干活的节点:这个环境变量填了就行(空 = 本来就能在本机干活)
_WORKS_WITHOUT: Dict[int, str] = {16: "SMTP_USER", 123: ""}
_TICKET_S = 1800
_tickets: Dict[str, Tuple[str, float]] = {}


def has_app(service: str) -> bool:
    entry = _load().get(service) or {}
    return bool(entry.get("client_id") and entry.get("client_secret"))


def ticket_url(path: str, purpose: str) -> str:
    """一次性的网页网址。页面在开放路由上(浏览器带不了 Bearer),凭网址里这张票认人,半小时作废。"""
    now = time.time()
    for old in [t for t, (_s, until) in _tickets.items() if until < now]:
        _tickets.pop(old, None)
    ticket = _secrets.token_urlsafe(24)
    _tickets[ticket] = (purpose, now + _TICKET_S)
    return f"{_base_url()}{path}?ticket={ticket}"


def connect_url(service: str) -> str:
    return ticket_url(f"/api/v1/connectors/{service}/connect", service)


def ticket_ok(service: str, ticket: str) -> bool:
    known, until = _tickets.get(ticket or "", ("", 0.0))
    return known == service and until > time.time()


def spend_ticket(ticket: str) -> None:
    _tickets.pop(ticket, None)


def sign_in_needed(node_num: int) -> Optional[Dict[str, str]]:
    """这个节点要先连接账号才能用吗。要的话给出连接页网址;不要(或已经连上)是 None。会续期,阻塞。"""
    service = NODE_TO_SERVICE.get(node_num)
    if service is None or token_for(service):
        return None
    if node_num in _WORKS_WITHOUT and (not _WORKS_WITHOUT[node_num] or os.environ.get(_WORKS_WITHOUT[node_num])):
        return None
    return {"service": CONNECTORS[service]["label"], "url": connect_url(service)}
