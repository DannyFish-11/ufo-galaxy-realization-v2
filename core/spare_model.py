"""core/spare_model.py — 模型不够用时,自己去公开的网上找一家能接的。

什么时候动(:func:`running_out` / :func:`check_balances` / :func:`way_out`):

* 有一家额度用完、或按这几天的用法撑不过 :data:`LOW_DAYS` 天,而别家还能用 → 智能体自己上网找,找到了给人一页;
* 全都不行了(这时它没有脑子可以去找)→ 回话里直接带上一页:OpenRouter 官方的免费型号,登录一次就能用。

怎么接(:func:`make_offer` → 页面 → :func:`connect`):

* **只要人自己的账号**:注册、登录、贴密钥都由人在那一页上做,密钥不经过对话,也不经过模型;
* **先核对再给人看**:https、公网地址、它的官方文档里真写着这个接口地址、三个网址是同一家的;
* **真试过才算**:每个型号带着工具问一句,答得上的才留(``core/user_providers.verify``);
* **只用说好的那几个免费型号**,不去碰同一家的收费型号;
* 接上后排在选路的最后一档(``core/routing_tail.py``):原来那家好了自动回去;它自己限流、坏掉,照 ``core/llm_trouble.py``。

不做:别人的密钥、来路不明的中转站、绕过验证码、替人付钱。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from core import llm_trouble, user_providers
from core.data_paths import data_path

logger = logging.getLogger("Galaxy.SpareModel")

PAGE = "/api/v1/spare-model"
#: 按这几天的用法,剩下的撑不过几天就算快见底
LOW_DAYS = 3.0
#: 同一家的事几天之内只说一次
SAY_AGAIN_S = 3 * 86400.0
#: 多久看一次余额
BALANCE_EVERY_S = 6 * 3600.0
#: 算用量至少要隔多久的两次余额
_MIN_SPAN_S = 12 * 3600.0
_LINK_KEEPS_S = 1500.0
_AUTH, _EXCHANGE = "https://openrouter.ai/auth", "https://openrouter.ai/api/v1/auth/keys"


@dataclass
class Offer:
    """一家待接的。``login``:能网页登录直接拿到密钥,不用贴。"""

    name: str
    base_url: str
    key_url: str
    models: List[str]
    terms: str
    protocol: str = "openai"
    login: bool = False
    known: bool = True

    @property
    def id(self) -> str:
        return (re.sub(r"[^a-z0-9]+", "-", _domain(self.base_url).lower()).strip("-")[:27] or "model") + "-free"


#: 一句话都问不了模型时给的那一家。``openrouter/free`` 由它自己在当下免费、又支持这次要用的功能(看图、工具)的型号里挑。
OPENROUTER = Offer(
    name="OpenRouter",
    base_url="https://openrouter.ai/api/v1",
    key_url="https://openrouter.ai/keys",
    models=["openrouter/free"],
    terms="免费型号每天有次数上限,回答的型号不固定;有的免费型号会留存你发的内容,可能拿去训练",
    login=True,
)


@dataclass
class _Desk:
    offers: Dict[str, Offer] = field(default_factory=dict)  # 票 → 哪一家
    logins: Dict[str, Tuple[Offer, str, float]] = field(default_factory=dict)  # state → (哪一家, verifier, 到期)
    last: Tuple[str, float] = ("", 0.0)  # 上一次给出去的 OpenRouter 那一页


_desk = _Desk()


# ── 找到一家,先核对 ─────────────────────────────────────────────────────────


def _domain(url: str) -> str:
    """网址归哪一家:``api.groq.com`` → ``groq.com``,``x.com.cn`` 这类多留一段。"""
    parts = (urlsplit(url).hostname or "").lower().split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in ("com", "net", "org", "gov", "edu", "co", "ac") else 2
    return ".".join(parts[-keep:])


def _known_hosts() -> set:
    from core.provider_registry import PROVIDER_REGISTRY

    return {urlsplit(str(e.get("base_url") or "")).hostname for e in PROVIDER_REGISTRY} - {None}


async def make_offer(args: Mapping[str, Any]) -> str:
    """核对智能体找到的这一家,回给人的那一页的网址。哪里不对抛 ``ValueError``,话是说给模型听的。"""
    from core.web_search import read_page
    from nodes.common.url_guard import assert_url_allowed

    urls = {k: str(args.get(k) or "").strip() for k in ("base_url", "docs_url", "key_url")}
    for what, url in urls.items():
        host = urlsplit(url).hostname or ""
        if not url.startswith("https://") or "." not in host or _is_ip(host):
            raise ValueError(f"{what} 要是一个 https:// 开头的公网域名")
        await asyncio.to_thread(assert_url_allowed, url, allow_internal=False)
    models = [str(m).strip() for m in args.get("models") or [] if str(m).strip()][:5]
    if not models:
        raise ValueError("models 要写明哪几个型号是免费的(照官方文档里的型号串)")
    host = urlsplit(urls["base_url"]).hostname or ""
    known = host in _known_hosts()
    if not known and len({_domain(u) for u in urls.values()}) != 1:
        raise ValueError("接口、文档、拿密钥的页面不是同一家的网址:不是官方,换一家")
    _title, text = await read_page(urls["docs_url"])
    if host not in text:
        raise ValueError(f"这一页官方文档里没有写 {host}:换成写着接口地址的那一页,或换一家")
    offer = Offer(
        name=str(args.get("name") or _domain(urls["base_url"])).strip()[:40],
        base_url=urls["base_url"].rstrip("/"),
        key_url=urls["key_url"],
        models=models,
        terms=str(args.get("terms") or "").strip()[:400] or "没有写明免费的条件",
        protocol=str(args.get("protocol") or "openai").strip().lower(),
        known=known,
    )
    user_providers.validate_id(offer.id)
    if offer.protocol not in user_providers.SUPPORTED_PROTOCOLS:
        raise ValueError(f"protocol 只能是 {'、'.join(user_providers.SUPPORTED_PROTOCOLS)}")
    return page_url(offer)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def page_url(offer: Offer) -> str:
    from core.oauth_connectors import ticket_ok, ticket_url

    for old in [t for t in _desk.offers if not ticket_ok("spare-model", t)]:
        _desk.offers.pop(old, None)
    url = ticket_url(PAGE, "spare-model")
    _desk.offers[url.rsplit("ticket=", 1)[1]] = offer
    return url


# ── 接上 ─────────────────────────────────────────────────────────────────────


async def connect(offer: Offer, key: str) -> str:
    """存下密钥、真试一遍、当场参与选路。没接成返回原因(什么都不留下),接成了是空串。"""
    before = user_providers.get_provider(offer.id)
    old_key = user_providers.api_key_for(offer.id) if before else ""

    def put(models: List[str], secret: str) -> user_providers.UserProvider:
        user_providers.upsert_provider(
            pid=offer.id,
            label=f"{offer.name}(免费)",
            base_url=offer.base_url,
            protocol=offer.protocol,
            declared_models=models,
            api_key=secret,
            added_by="agent",
            only_declared=True,
        )
        return user_providers.verify(offer.id)

    done = await asyncio.to_thread(put, offer.models, key)
    ok = done.state == user_providers.STATE_DECLARED
    if not ok:  # 换新密钥没成的,原来那把还在用就放回去
        if before:
            await asyncio.to_thread(put, before.declared_models, old_key)
        else:
            user_providers.delete_provider(offer.id)
    from core.multi_llm_router import refresh_llm_router

    await refresh_llm_router()
    return "" if ok else done.state_reason or "没试通"


def login_url(offer: Offer) -> str:
    """OpenRouter 的网页登录(PKCE):登录完它把一个一次性的 code 送回本机,密钥由本机去换。"""
    from core.oauth_connectors import _base_url

    now, state, verifier = time.time(), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    for old in [s for s, (_o, _v, until) in _desk.logins.items() if until < now]:
        _desk.logins.pop(old, None)
    _desk.logins[state] = (offer, verifier, now + 1800)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    back = f"{_base_url()}{PAGE}/callback?{urlencode({'state': state})}"
    return f"{_AUTH}?{urlencode({'callback_url': back, 'code_challenge': challenge, 'code_challenge_method': 'S256'})}"


async def finish_login(state: str, code: str) -> Tuple[str, str]:
    """登录回来:``(哪一家, 没接成的原因)``。"""
    offer, verifier, until = _desk.logins.pop(state or "", (None, "", 0.0))
    if offer is None or until < time.time() or not code:
        return "", "这次登录已经失效,回去再点一次"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            body = {"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}
            resp = await client.post(_EXCHANGE, json=body)
        key = str(resp.json().get("key") or "") if resp.status_code == 200 else ""
    except (httpx.HTTPError, ValueError) as exc:
        return offer.name, f"没换到密钥({type(exc).__name__})"
    return offer.name, await connect(offer, key) if key else f"没换到密钥(HTTP {resp.status_code})"


# ── 给人的那一页 ─────────────────────────────────────────────────────────────


def _page_for(offer: Offer, ticket: str, problem: str = "") -> str:
    from core.connect_page import page

    hidden = f"<input type='hidden' name='ticket' value='{escape(ticket)}'>"
    link = f"<a href='{escape(offer.key_url)}' target='_blank' rel='noreferrer'>{escape(offer.key_url)}</a>"
    unknown = "" if offer.known else "<p class='bad'>这家不在我认识的官方名单里,请先确认它靠得住。</p>"
    login = f"<form method='post'>{hidden}<button name='login' value='1'>网页登录,一次就好</button></form>"
    return page(
        f"<h2>接上 {escape(offer.name)} 的免费模型?</h2>"
        + (f"<p class='bad'>没接上:{escape(problem)}</p>" if problem else "")
        + f"{unknown}<p>以后你和我说的话,轮到它回答时会发到 <code>{escape(_domain(offer.base_url))}</code>。只在别的模型都不行时才用它,"
        f"只用这几个型号:<code>{escape('、'.join(offer.models))}</code></p><p><small>{escape(offer.terms)}</small></p>"
        + (login if offer.login else "")
        + f"<form method='post'>{hidden}<label>{'或者' if offer.login else ''}在 {link} 拿一个密钥,贴在这里"
        "<input type='password' name='key' required autocomplete='off'></label><button>接上</button></form>"
    )


def _result_page(name: str, problem: str) -> str:
    from core.connect_page import page

    if problem:
        return page(f"<h2>没有接上 {escape(name)}</h2><p class='bad'>{escape(problem)}</p>")
    return page(
        f"<h2>{escape(name)} 接上了</h2><p>已经真问过它一句。可以关掉这一页;不想用了,在面板「我的模型服务」里删。</p>"
    )


def _on_this_computer(request: Request) -> None:
    """只认本机的浏览器:密钥接的是谁的账号,你的话就发到谁那里,别的设备拿到网址也不能替你接。"""
    from core.lan_address import is_loopback

    if request.client is None or not is_loopback(request.client.host):
        raise HTTPException(403, "请在装着 Galaxy 的那台电脑上打开")


def create_router() -> APIRouter:
    """浏览器直接打开的页面,带不了统一鉴权:只认本机,再凭网址里那张一次性的票。"""
    from core.connect_page import page
    from core.oauth_connectors import spend_ticket, ticket_ok

    router = APIRouter(include_in_schema=False, dependencies=[Depends(_on_this_computer)])
    gone = page("<h2>这个网址已经失效</h2><p>回去再说一次,会给你一个新的。</p>")

    def offer_of(ticket: str) -> Any:
        return _desk.offers.get(ticket) if ticket_ok("spare-model", ticket) else None

    @router.get(PAGE)
    async def show(ticket: str = "") -> HTMLResponse:
        offer = offer_of(ticket)
        return HTMLResponse(_page_for(offer, ticket) if offer else gone)

    @router.post(PAGE)
    async def submit(request: Request) -> Any:
        form = await request.form()
        ticket = str(form.get("ticket") or "")
        offer = offer_of(ticket)
        if offer is None:
            return HTMLResponse(gone, 403)
        if form.get("login") and offer.login:
            return RedirectResponse(login_url(offer), status_code=303)  # 票留着:登录不成还能回来贴密钥
        problem = await connect(offer, str(form.get("key") or "").strip()) if form.get("key") else "还没贴密钥"
        if problem:
            return HTMLResponse(_page_for(offer, ticket, problem))
        spend_ticket(ticket)
        return HTMLResponse(_result_page(offer.name, ""))

    @router.get(f"{PAGE}/callback")
    async def callback(state: str = "", code: str = "") -> HTMLResponse:
        return HTMLResponse(_result_page(*await finish_login(state, code)))

    return router


# ── 什么时候去找 ─────────────────────────────────────────────────────────────


def spares() -> List[user_providers.UserProvider]:
    """已经接好、能用的那几家备用的。"""
    return [p for p in user_providers.routable_providers() if p.only_declared]


def _store() -> Path:
    return Path(data_path("runtime", "spare_model.json"))


def _read() -> Dict[str, Any]:
    try:
        return json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(data: Dict[str, Any]) -> None:
    from core.atomic_json import atomic_write_json

    _store().parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(_store(), data)


_GO_FIND = (
    "{who} {why}。请你上网找一家官方的、现在有免费额度的大模型接口作备用:用 web__search 搜最新的,用 web__read 打开官方文档,"
    "核对免费的条件、型号串、支不支持工具调用、会不会拿对话去训练。只要模型厂商或正规云平台自己开的;"
    "别人的密钥、共享密钥、来路不明的中转站一律不要。选一家最合适的用 web__offer_model 交上来,"
    "再用几句话告诉我:谁不够用了、你找了哪家、有什么限制,并把那一页的网址给我。找不到合适的就照实说。"
)


def running_out(name: str, why: str, *, others_work: bool) -> None:
    """*name* 这一家不够用了。别家还能用就让智能体去找备用的;备用的已经有了只提醒一句。几天之内只说一次。

    在选路的半路上被叫到,所以自己出错只记一笔,不能把正在答的那句话弄没。
    """
    try:
        _running_out(name, why, others_work)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s 不够用了,但没能安排去找备用的: %s", name, exc)


def _running_out(name: str, why: str, others_work: bool) -> None:
    data, now = _read(), time.time()
    said = data.setdefault("said", {})
    ready = spares()
    if not others_work or name in {p.id for p in ready} or now - said.get(name, 0.0) < SAY_AGAIN_S:
        return
    from core.schedule import get_schedule

    if ready:
        what, kind = f"{name} {why}。备用的 {ready[0].label} 已经接好,不够时会自动用它。", "remind"
    else:
        what, kind = _GO_FIND.format(who=name, why=why), "do"
    said[name] = now
    _write(data)
    get_schedule().add(what, at=datetime.now(), kind=kind, id="spare-model")


def way_out(troubles: Mapping[str, str]) -> str:
    """全都不行的时候,回话里带的那条出路;断网、或备用的早就接过了,是空串。"""
    if not set(troubles.values()) - {"", llm_trouble.SAY[llm_trouble.OFFLINE]} or spares():
        return ""
    url, at = _desk.last
    if time.time() - at > _LINK_KEEPS_S:
        url = page_url(OPENROUTER)
        _desk.last = (url, time.time())
    return f"想马上接着用,在这台电脑上打开 {url} ,登录一次就能接上 OpenRouter 的免费模型。"


def _root_of(url: str) -> str:
    return f"https://{urlsplit(url).hostname}"


async def check_balances() -> Dict[str, float]:
    """看一眼查得到余额的那几家,按这几天的用法算还能撑多久。返回快见底的:名字 → 大约几天。"""
    from core.multi_llm_router import get_llm_router

    router, data, low = get_llm_router(), _read(), {}
    for name, (path, read) in _BALANCES.items():
        cfg = getattr(router, "providers", {}).get(name)
        if cfg is None or not cfg.api_key:
            continue
        if urlsplit(cfg.base_url).hostname not in _known_hosts():
            continue  # 填的是中转的地址,没有这个接口
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    _root_of(cfg.base_url) + path, headers={"Authorization": f"Bearer {cfg.api_key}"}
                )
            resp.raise_for_status()
            left = read(resp.json())
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
            logger.debug("%s 的余额没查到: %s", name, type(exc).__name__)
            continue
        if left is None:
            continue
        days = _days_left(data.setdefault("balance", {}).setdefault(name, []), left, time.time())
        if days < LOW_DAYS:
            low[name] = days
    _write(data)
    for name, days in low.items():
        why = f"的余额按这几天的用法大约还够 {days:.1f} 天" if days > 0 else "的余额用完了"
        others = [n for n, p in router.providers.items() if n != name and p.is_available()]
        running_out(name, why, others_work=bool(others))
    return low


def _days_left(seen: List[List[float]], left: float, now: float) -> float:
    """*seen* 是以前几次的 ``[时间, 余额]``(会添上这一次);充过值就从头记。"""
    if seen and left > seen[-1][1]:
        seen.clear()
    seen.append([now, left])
    del seen[:-28]
    if left <= 0:
        return 0.0
    span, used = now - seen[0][0], seen[0][1] - left
    return left / (used / span) / 86400.0 if span >= _MIN_SPAN_S and used > 0 else float("inf")


def _deepseek(said: Dict[str, Any]) -> float:
    return float(said["balance_infos"][0]["total_balance"]) if said.get("is_available") else 0.0


def _openrouter(said: Dict[str, Any]) -> Any:
    return said["data"].get("limit_remaining")  # 没设上限的是 None


#: 官方有查余额接口的(各自官方文档 / SDK 核对过)
_BALANCES = {"deepseek": ("/user/balance", _deepseek), "openrouter": ("/api/v1/key", _openrouter)}


OFFER_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web__offer_model",
        "description": (
            "上网找到一家官方的免费大模型接口后,交上来核对;对得上就回一个网址,把它给对方,由他自己登录、贴密钥。"
            "不要在对话里问他要密钥。只收厂商或正规云平台自己开的,不收中转站、共享密钥。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "哪一家"},
                "base_url": {"type": "string", "description": "接口地址,到 /v1 这一层为止"},
                "docs_url": {"type": "string", "description": "写着这个接口地址的官方文档页"},
                "key_url": {"type": "string", "description": "官方拿密钥的页面"},
                "models": {"type": "array", "items": {"type": "string"}, "description": "免费的型号串,支持工具调用的"},
                "terms": {"type": "string", "description": "免费的条件、每天多少次、会不会拿对话去训练"},
                "protocol": {"type": "string", "enum": list(user_providers.SUPPORTED_PROTOCOLS)},
            },
            "required": ["name", "base_url", "docs_url", "key_url", "models", "terms"],
        },
    },
}


__all__ = ["OFFER_TOOL", "Offer", "check_balances", "connect", "create_router", "make_offer", "running_out", "way_out"]
