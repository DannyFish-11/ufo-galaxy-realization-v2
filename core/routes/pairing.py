"""core/routes/pairing.py — 配对与对端信任的对外接口

端点
----
  GET    /api/v1/pair/card              本机名片(链接 + 短码,可扫码或口述)
  POST   /api/v1/pair/claim             凭链接或短码、或在同一个局域网里直接请求接入;人在电脑上点了「接入」才签发能力令牌
                                        (core/pairing_consent.py)
  POST   /api/v1/pair/renew             凭还有效的配对令牌换一枚新的(常驻设备用)
  POST   /api/v1/pair/leave             设备凭自己的配对令牌退出:令牌作废、移出名册与 tailnet
  GET    /api/v1/pair/peers             已登记对端列表
  GET    /api/v1/pair/peers/{device_id} 单个对端档案
  POST   /api/v1/pair/trust             调整对端信任级别 / 自动放行模式
  DELETE /api/v1/pair/peers/{device_id} 移除对端
  POST   /api/v1/pair/check             试算一次意图判定(排障用,不产生副作用)

为什么把"签发能力令牌"放在配对里
--------------------------------
``core/capability_token.py`` 此前**全仓只有测试在调用** —— 签发/校验能力令牌的
基础设施造好了却没有任何生产路径使用它。配对是它天然的入口:
接纳一台设备的那一刻,正是该决定"它能干什么、到什么时候"的时刻。

令牌作用域由信任级别推导(见 :func:`_scopes_for_trust`),因此
"提升信任" 与 "扩大授权" 是同一个动作,不会出现两套彼此漂移的权限来源。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from core.capability_token import PAIRED_TOKEN_TTL_S, paired_token_ttl

logger = logging.getLogger("Galaxy.API.Pairing")

#: 各信任级别对应的能力令牌作用域。
#: 刻意保守:blocked 无令牌;ask/unknown 只给只读;friend 给常规操作;
#: trusted 才给通配。改这里等于改整个 Mesh 的授权面,故集中在一处。
_TRUST_SCOPES: Dict[str, List[str]] = {
    "blocked": [],
    "unknown": ["device:status"],
    "ask": ["device:status"],
    "friend": ["device:status", "device:tap", "device:input", "messaging:*"],
    "trusted": ["*"],
}


def _tailscale_client_facts() -> Dict[str, object]:
    """本机 tailscale 客户端的事实：装没装、连的是不是 Headscale，以及直连通道登记了哪些设备地址。"""
    from core.aip_transport import get_aip_transport
    from core.tailscale_manager import TailscaleManager

    facts: Dict[str, object] = {"installed": TailscaleManager.is_tailscale_installed()}
    try:
        facts["headscale_mode"] = TailscaleManager().is_headscale_mode()
    except Exception as exc:  # noqa: BLE001
        facts["headscale_mode"] = None
        facts["headscale_mode_error"] = str(exc)[:160]
    p2p = get_aip_transport().get_adapter("tailscale_p2p")
    facts["p2p_devices"] = p2p.list_registered_devices() if p2p is not None else {}
    return facts


def _scopes_for_trust(trust: str) -> List[str]:
    return list(_TRUST_SCOPES.get(str(trust).lower(), _TRUST_SCOPES["unknown"]))


#: 配对时客户端自己声明它会怎么进 tailnet(``tailnet`` 字段),声明了的才发一次性钥匙 —— 看它说的,
#: 不看它是什么类型的设备:
#:
#: * ``embedded`` —— App 里嵌了一个用户态 tailnet 进程(比如装不了 VpnService 类 App 的系统),第一次加入要这把钥匙;
#: * ``system`` —— 客户端用系统里的 tailscale 自己加入(电脑上的 device_client),带出门后还能连回来。
#:
#: 没声明的(比如自己装 Tailscale 官方 App 登录的)不发 —— 发了就是多一份没人用、却能进 tailnet 的凭证。
_TAILNET_MODES = frozenset({"embedded", "system"})


async def _tailnet_join_for(tailnet: str, device_id: str = "") -> Dict[str, object]:
    """配对响应里关于"进 tailnet"的那两个字段。``tailnet`` 是客户端声明的进网方式。签不出来不影响配对本身。"""
    if str(tailnet or "").lower() not in _TAILNET_MODES:
        return {}
    from core.headscale_join import JoinUnavailable, issue_join_key, join_status

    # 钥匙只管进网。电脑自己不在网里时发了也是一张空网,不发,并说清原因
    # (headscale 没配时照旧走下面 issue_join_key 的原因码)。
    if join_status()["configured"]:
        from core.tailnet_self_join import desktop_gate

        blocked = await asyncio.to_thread(desktop_gate)
        if blocked:
            logger.warning("配对成功,但没给 %s 签发 tailnet 钥匙:%s", device_id, blocked["how_to_fix"])
            return {"tailnet_join": None, "tailnet_join_unavailable": blocked}
    try:
        grant = await asyncio.to_thread(issue_join_key)
    except JoinUnavailable as exc:
        # 明确写出为什么没有、怎么修 —— 静默少一个字段会表现成"出门连不上",
        # 而没人知道原因在这里。
        logger.warning("配对成功,但没能给 %s 签发 tailnet 钥匙:%s", device_id, exc.reason)
        return {"tailnet_join": None, "tailnet_join_unavailable": exc.to_dict()}
    # 记下"给这台设备签了哪把钥匙" —— 之后设备列表凭它把 headscale 里的节点认回来,
    # 移除设备时也凭它把节点踢出 tailnet。
    try:
        from core.tailnet_membership import record_grant

        record_grant(device_id, grant)
    except Exception as exc:  # noqa: BLE001 — 记不下来不影响配对本身
        logger.warning("tailnet 钥匙记录写入失败:%s", exc)
    return {"tailnet_join": grant.to_dict()}


async def _bus_access_for(worker_id: str) -> Dict[str, Any]:
    """给一台执行端发它在消息总线上的凭据;没开任务派发就说清楚,不发一份用不上的。"""
    from core.master_brain import master_brain_enabled
    from core.nats_access import bus_port, grant_worker

    if not master_brain_enabled():
        return {"error": "这台电脑没有打开「任务派发」"}
    try:
        return {"port": bus_port(), **await asyncio.to_thread(grant_worker, worker_id)}
    except (OSError, ValueError) as exc:
        logger.warning("执行端 %s 的总线凭据没发成:%s", worker_id, exc)
        return {"error": "这台电脑没能发出总线凭据,原因见它的日志"}


def _server_error(where: str, exc: Exception) -> JSONResponse:
    """把内部异常转成脱敏响应:完整异常只进服务端日志。

    起因是 CodeQL 的 "Information exposure through an exception":原先这里
    直接 ``str(exc)`` 回给调用方,而异常文本可能带出文件路径、内部模块名、
    密钥文件位置等。配对接口尤其敏感 —— 它就是信任链的入口。

    与仓库既有做法一致(见 core/routes/models.py::verify_provider:
    "分类成用户能行动的脱敏文案;完整异常只进服务端日志")。

    仍返回一个稳定的 ``error_code``,让调用方能据此分支处理、并凭它去
    服务端日志里定位对应那条 ERROR —— 脱敏不等于让人无从排查。
    """
    logger.error("配对接口内部错误 [%s]: %s", where, exc, exc_info=True)
    return JSONResponse(
        {
            "success": False,
            "error": "内部错误,请查看服务端日志",
            "error_code": where,
        },
        status_code=500,
    )


class ClaimRequest(BaseModel):
    #: 三选一:配对链接(galaxy://pair?...)、6 位短码,或者(只在同一个局域网里)设备自己随机生成的一串 ``ask``:
    #: 没有码,回包里给一个数字,两边屏幕对得上人才点。之后每次来问都带同一串 —— 令牌只交给拿得出它的那台
    link: Optional[str] = None
    code: Optional[str] = None
    ask: str = ""
    #: **领取方**的自我描述。令牌签给它,不是签给出示名片的那一台。
    #:
    #: 方向必须写死在这里,否则整条链是断的:桌面出示名片、手机来领,
    #: 而令牌若签成 ``card.device_id``(= 桌面),手机拿它去 ``/ws/device/<自己的 id>``
    #: 注册时,设备入口那道 ``subject == device_id`` 绑定校验必然把它顶回来 ——
    #: "配得上、连不了"。此前的用例都是在同一台机上 card→claim,两个 id 恰好相同,
    #: 所以这个方向错误一直没被照出来。
    device_id: str
    name: str = ""
    device_type: str = "unknown"
    #: 它会怎么进 tailnet:``embedded`` / ``system``;不进(或自己装 Tailscale App 登录)就不填。见 ``_TAILNET_MODES``。
    tailnet: str = ""
    capabilities: Optional[List[str]] = None
    note: str = ""
    #: 能力令牌有效期(秒);最长 7 天,要得更长也只给 7 天
    token_ttl_s: float = PAIRED_TOKEN_TTL_S


#: 续期之后旧令牌还能用多久(秒):够一次丢了回包的续期重来,又短到换下来的令牌很快没用
RENEW_GRACE_S = 600.0


class RenewRequest(BaseModel):
    device_id: str
    #: 手里这枚还没过期的配对令牌
    token: str
    token_ttl_s: float = PAIRED_TOKEN_TTL_S


class ProveRequest(BaseModel):
    #: 令牌中间那一段(不保密的那段),不是整枚令牌
    claims: str = Field(max_length=4096, pattern=r"^[A-Za-z0-9_-]+$")
    nonce: str = Field(min_length=16, max_length=128)
    #: 设备正在拨的地址(不带端口)
    host: str = Field(min_length=1, max_length=64)


class LeaveRequest(BaseModel):
    device_id: str
    #: 这台设备手里还有效的配对令牌
    token: str


class TrustRequest(BaseModel):
    device_id: str
    trust: Optional[str] = None
    auto_accept: Optional[List[str]] = None
    note: Optional[str] = None


class JoinKeyRequest(BaseModel):
    #: 要加入的是什么设备:linux / macos / windows / android / ios —— 决定给命令还是给 App 里的步骤
    device_kind: str = "linux"


class CheckRequest(BaseModel):
    device_id: str
    intent: str = ""


async def _admit(req: ClaimRequest, subject: str, card: Any) -> JSONResponse:
    """人点过「接入」了:登记成可信,签令牌。以前就登记过的,保留原来的自动放行和备注。"""
    from core.agent_card import build_candidates
    from core.agent_identity import agent_id
    from core.electron_launch_guard import resolve_gateway_port
    from core.peer_trust import TrustLevel, get_peer_trust_book

    rec = get_peer_trust_book().upsert(
        subject,
        name=req.name or subject,
        trust=TrustLevel.TRUSTED,
        capabilities=req.capabilities or [],
        note=req.note or None,
    )

    # 能力令牌:作用域由信任级别推导,与信任同源,不另立一套权限。执行端(worker)不走设备通道,不签:
    # 它要的是总线上自己那一份、只能领活的凭据。
    token: Optional[str] = None
    is_worker = str(req.device_type).lower() == "worker"
    scopes = [] if is_worker else _scopes_for_trust(rec.trust)
    bus_fields = {"bus": await _bus_access_for(subject)} if is_worker and _scopes_for_trust(rec.trust) else {}
    if scopes:
        try:
            from core.capability_token import issue_token

            token = issue_token(subject, scopes, ttl_s=paired_token_ttl(req.token_ttl_s))
        except Exception as exc:  # noqa: BLE001
            # 令牌签发失败不该让配对整体回滚(对端已登记、信任已生效),
            # 但必须让调用方知道它没拿到令牌,否则会以为拿到了。
            logger.warning("配对成功但能力令牌签发失败:device_id=%s: %s", subject, exc)

    # 声明了自己进 tailnet 的设备,出门直连要靠这把钥匙。被拒(blocked,无作用域)的设备不给。
    tailnet_fields = await _tailnet_join_for(req.tailnet, subject) if scopes else {}

    try:
        from core.device_onboarding.conversation import note_paired

        await note_paired(subject, req.name or subject, str(req.device_type).lower())
    except Exception as exc:  # noqa: BLE001 — 播报失败不影响配对
        logger.debug("配对播报失败: %s", exc)

    logger.info(
        "配对成功:device_id=%s type=%s trust=%s scopes=%s(邀请来自 %s)",
        subject,
        req.device_type,
        rec.trust,
        scopes,
        card.device_id,
    )
    return JSONResponse(
        {
            "success": True,
            "peer": rec.to_dict(),
            "capability_token": token,
            "token_scopes": scopes,
            "token_issued": token is not None,
            # 兼容字段,永远是局域网地址。
            "endpoints": card.endpoints,
            # **设备接下来要连哪里**,按可达性排序。
            # 少了这一条,C 做的多路可达在交接处原地丢掉:设备配上了,
            # 手里却只有那个出了网段就是死地址的内网 IP。
            # 现查,不用名片上那份:名片可能是电脑进内网之前生成的,那样设备拿到了进网钥匙却不知道往哪拨。
            "candidates": build_candidates(card.device_id, resolve_gateway_port()) or card.candidates,
            "gateway_device_id": card.device_id,
            # 设备认的是这个,不是上面那台电脑
            "agent_id": agent_id(),
            **tailnet_fields,
            **bus_fields,
        }
    )


def _how_to_join(otherwise: str) -> str:
    """这台电脑还不在自建内网里:下一步做什么。"""
    from core.headscale_join import join_status
    from core.tailnet_self_join import HOW_TO_SIGN_IN, desktop_gate, uses_official_account

    if uses_official_account():
        return HOW_TO_SIGN_IN
    status = join_status()
    return status["how_to_fix"] or (desktop_gate() or {}).get("how_to_fix") or otherwise


def _watch_tailnet_status() -> Dict[str, object]:
    from core.headscale_join import join_status

    st = join_status()
    return {k: v for k, v in st.items() if k != "user"}


def create_router(service_manager=None, config=None) -> APIRouter:
    """配对与对端信任路由。"""
    router = APIRouter()

    @router.get("/api/v1/pair/card")
    async def get_local_card(ttl_s: float = 0.0, code_ttl_s: float = 0.0):
        """出示本机名片:同时给出可扫码的链接与可口述的短码。

        两种形态覆盖两类现场:有屏幕有摄像头的扫码,和只有终端的手输。
        """
        try:
            from core.agent_card import (
                DEFAULT_CARD_TTL_S,
                DEFAULT_CODE_TTL_S,
                build_local_card,
                get_pairing_code_registry,
                to_link,
            )

            card = build_local_card(ttl_s=ttl_s or DEFAULT_CARD_TTL_S)
            link = to_link(card)
            code, code_exp = get_pairing_code_registry().issue(link, ttl_s=code_ttl_s or DEFAULT_CODE_TTL_S)
            return JSONResponse(
                {
                    "success": True,
                    "card": card.to_dict(),
                    "link": link,
                    "code": code,
                    "code_expires_at": code_exp,
                    "hint": "对方可扫码/粘贴 link,或在无摄像头场景直接输入 code(一次性,默认 10 分钟内有效)",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_card", exc)

    @router.post("/api/v1/pair/claim")
    async def claim_peer(req: ClaimRequest, request: Request):
        """凭链接或短码接纳一台对端。

        名片签名校验不通过一律拒绝 —— 这是信任链的入口,不能"内容看着对"就放行。

        本端点是**鉴权豁免**的(见 galaxy_gateway/middleware.py 的豁免表):还没配对的
        设备手里没有任何令牌,要求它先带令牌就是死锁。凭证是那个一次性短码/链接本身。
        代价是这条路对公网开放,所以短码猜错要按来源节流 —— 见下。
        """
        try:
            from core.agent_card import (
                build_local_card,
                from_link,
                get_pairing_attempt_throttle,
                get_pairing_code_registry,
            )
            from core.lan_address import is_lan
            from core.pairing_consent import HOLD_S, get_pairing_consent
            from core.peer_trust import TrustLevel, get_peer_trust_book

            throttle = get_pairing_attempt_throttle()
            consent = get_pairing_consent()
            source = (request.client.host if request.client else "") or "unknown"

            def refuse(error: str, status: int) -> JSONResponse:
                return JSONResponse({"success": False, "error": error}, status_code=status)

            # 校验通过的名片证明的是"这个人手里有一张本机签发、还没过期的邀请",
            # **不是**"这个人就是名片上那台机器"。所以登记与签发都以领取方
            # (req.device_id)为准,名片只用来判"该不该放它进来"。
            subject = req.device_id.strip()
            link, code = (req.link or "").strip(), (req.code or "").strip().upper()
            nearby = "" if link or code else req.ask.strip()
            if not subject or not (link or code or len(nearby) >= 16):
                return refuse("需要提供 device_id,以及 link 或 code", 400)

            ask = consent.find(link or code or nearby, subject)
            if ask is None and nearby:
                if not is_lan(source) or request.headers.get("x-forwarded-for"):
                    return refuse("不在同一个局域网,请在电脑上出一个配对码来接", 403)
                if throttle.is_blocked(source):
                    return refuse("请求接入太频繁,请过几分钟再试", 429)
                if get_peer_trust_book().trust_of(subject) is TrustLevel.BLOCKED:
                    return refuse("这台设备已被拉黑", 403)
                throttle.record_failure(source)  # 接成了会清掉;没人点、点了不接入的,反复来就先歇着
                ask = consent.start_nearby(
                    nearby,
                    subject,
                    build_local_card(),
                    name=req.name or subject,
                    device_type=req.device_type,
                    source=source,
                )
                if ask is None:
                    return refuse("已经有几台设备在等着接入,先在电脑上处理完", 429)
            if ask is None:
                if throttle.is_blocked(source):
                    logger.warning("配对被拒:猜测次数超限 —— source=%s", source)
                    return refuse("配对码错误次数过多,请稍后再试", 429)
                proof = link or code
                link = link or get_pairing_code_registry().resolve(code) or ""
                verdict = from_link(link) if link else None
                if verdict is None or not verdict.valid or verdict.card is None:
                    # 名片伪造也计入节流:它和猜短码是同一件事的两种入口,只拦一边等于没拦。
                    fails = throttle.record_failure(source)
                    why = verdict.reason if verdict else "配对码无效或已过期/已被使用"
                    logger.warning("配对被拒:%s —— source=%s 窗口内累计 %d 次", why, source, fails)
                    return refuse(why, 400)
                if get_peer_trust_book().trust_of(subject) is TrustLevel.BLOCKED:
                    return refuse("这台设备已被拉黑", 403)
                if not consent.take_invitation(verdict.card):
                    return refuse("这张邀请已经用过了,请在电脑上重新出一个配对码", 400)
                ask = consent.start(
                    proof,
                    subject,
                    verdict.card,
                    name=req.name or subject,
                    device_type=req.device_type,
                    source=source,
                )

            # 刚问出去的、要核对数字的那种先立刻回:人得先看见数字才点得了
            said = await ask.answer(0 if ask.number and not ask.shown else HOLD_S)
            ask.shown = True
            if said is None:
                return JSONResponse(
                    {
                        "success": False,
                        "pending": True,
                        "error": "等你在电脑上点「接入」。点完这边会自己接上;没接上就再试一次",
                        **({"number": ask.number} if ask.number else {}),
                    },
                    status_code=202,
                )
            if not said[0]:
                logger.info("没让它接入:device_id=%s —— %s", subject, said[1])
                return refuse(f"电脑上没有让它接入:{said[1]}", 403)
            if ask.number:
                throttle.clear(source)
            return await ask.reply(lambda: _admit(req, subject, ask.card))
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_claim", exc)

    @router.post("/api/v1/pair/renew")
    async def renew_token(req: RenewRequest):
        """凭一枚**还有效**的配对令牌换一枚新的。

        常驻设备不能到期就重新配一次对。换发条件三条都要满足:
        旧令牌签名对、没过期、没撤销;它签给的就是请求里的 device_id;这台设备
        还在对端名册里(被移除/拉黑的换不到)。新令牌的作用域按**当前**信任级别算;
        旧令牌过 :data:`RENEW_GRACE_S` 作废,不当场作废:设备没收到回包时还能拿旧的再续一次。

        和 claim 一样对鉴权豁免:设备手里只有配对令牌,没有 API 令牌。
        """
        try:
            from core.capability_token import issue_token, retire, verify_token
            from core.peer_trust import get_peer_trust_book

            device_id = req.device_id.strip()
            verdict = verify_token(req.token)
            if not verdict.valid or not device_id or verdict.subject != device_id:
                return JSONResponse(
                    {"success": False, "error": "令牌无效、已过期或不属于这台设备,请重新配对"},
                    status_code=401,
                )
            rec = get_peer_trust_book().get(device_id)
            scopes = _scopes_for_trust(rec.trust) if rec is not None else []
            if not scopes:
                return JSONResponse({"success": False, "error": "这台设备已被移除或拉黑"}, status_code=403)
            token = issue_token(device_id, scopes, ttl_s=paired_token_ttl(req.token_ttl_s))
            if verdict.jti:
                retire(verdict.jti, RENEW_GRACE_S)
            return JSONResponse({"success": True, "capability_token": token, "token_scopes": scopes})
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_renew", exc)

    @router.post("/api/v1/pair/prove")
    async def prove_identity(req: ProveRequest):
        """设备重新找到一台自称是它智能体的电脑:先让它证明,再把令牌交过去(core/agent_identity.py)。"""
        from core.agent_identity import agent_id, prove

        proof = await asyncio.to_thread(prove, req.claims, req.nonce, req.host)
        if not proof:
            return JSONResponse({"success": False, "error": "这不是这台电脑的地址"}, status_code=409)
        return JSONResponse({"success": True, "agent_id": agent_id(), "proof": proof})

    @router.post("/api/v1/pair/leave")
    async def leave(req: LeaveRequest):
        """设备自己退出:凭发给它的配对令牌,作废令牌、移出对端名册、设备名册与 tailnet。

        「加入」是设备自己的事(打开它的跨设备 / 手表配对),「退出」也该是:手表上点
        「解除配对」时,手里只有配对令牌,没有 API 令牌 —— 和 claim / renew 一样对鉴权
        豁免,端点自己核验:令牌要签名对、没过期、没撤销,并且签给的就是这台设备
        (``subject == device_id``)—— 否则一枚泄露的旧令牌就能把别的设备踢出去。
        令牌已过期的设备,由人在面板上移除(``DELETE /api/v1/pair/peers/{device_id}``)。
        """
        try:
            from core.capability_token import revoke, verify_token
            from core.device_onboarding.service import get_onboarding_service

            device_id = req.device_id.strip()
            verdict = verify_token(req.token)
            if not verdict.valid or not device_id or verdict.subject != device_id:
                return JSONResponse(
                    {"success": False, "error": "令牌无效、已过期、已撤销或不属于这台设备(过期的请在面板上移除)"},
                    status_code=401,
                )
            if verdict.jti:
                revoke(verdict.jti)
            done = await get_onboarding_service().remove(device_id)
            logger.info("device left by itself: device_id=%s peer_removed=%s", device_id, done["pairing"])
            return JSONResponse(
                {"success": True, "device_id": device_id, "removed": done["pairing"], **done["tailnet"]}
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_leave", exc)

    @router.get("/api/v1/pair/paths")
    async def get_path_status():
        """本机当前每条可达路径的状态 —— 面板的「路径状态盘」读它。

        为什么要有这么一屏
        ------------------
        设备连不上时,人唯一能做的判断是"是我这边的问题,还是那台电脑的问题"。
        没有这一屏的话,两边都只能看到"连不上",然后互相怀疑。

        这里回答的是**桌面这一侧**的事实:哪几条路现在是通的,Funnel 那条如果没开
        是被什么挡住的。设备侧的判断由 ``ConnectionPathPlanner`` 负责,两边合起来
        才拼得出全貌。

        ``funnel`` 那条要跑一次 ``tailscale serve status``,比另外两条贵 ——
        所以这个端点是**按需**的,不进任何轮询。
        """
        try:
            from core.agent_card import build_candidates, local_device_id
            from core.electron_launch_guard import resolve_gateway_port
            from core.tailscale_manager import TailscaleManager

            port = resolve_gateway_port()
            did = local_device_id()
            candidates = build_candidates(did, port)
            live_kinds = {c["kind"] for c in candidates}

            mgr = TailscaleManager()
            gate = mgr.funnel_preflight()

            paths = []
            for kind in mgr.NETWORK_PREFERENCE:
                cand = next((c for c in candidates if c["kind"] == kind), None)
                if cand is not None:
                    paths.append({"kind": kind, "up": True, "url": cand["url"], "reason": "", "how_to_fix": ""})
                    continue
                # 不在候选里 = 这条路现在不可用。**为什么**不可用要说清楚,
                # 否则这一屏只是把"连不上"换了个地方显示。
                if kind == "funnel" and not mgr.funnel_advertised():
                    # 没要它,就说"没开",而不是"坏了"或"没装 Tailscale" ——
                    # 那两种说法都会把人引去修一个本来就不该开的东西。
                    paths.append(
                        {
                            "kind": kind,
                            "up": False,
                            "url": "",
                            "reason": "not_enabled",
                            "how_to_fix": "默认不开公网入口(设备间只走内网)。确实需要时设 GALAXY_TS_FUNNEL=1",
                        }
                    )
                elif kind == "funnel" and not gate["ok"]:
                    paths.append(
                        {
                            "kind": kind,
                            "up": False,
                            "url": "",
                            "reason": gate["reason"],
                            "how_to_fix": gate["how_to_fix"],
                        }
                    )
                else:
                    paths.append(
                        {
                            "kind": kind,
                            "up": False,
                            "url": "",
                            "reason": "tailscale_unavailable" if kind != "lan" else "unavailable",
                            "how_to_fix": _how_to_join(TailscaleManager.get_install_guide()) if kind != "lan" else "",
                        }
                    )

            return JSONResponse(
                {
                    "success": True,
                    "device_id": did,
                    "port": port,
                    "paths": paths,
                    # 网关此刻是否**经本系统宣告**为公网可达。默认 false ——
                    # 设备间只走内网;只有显式开启 Funnel 且它真通时才是 true。
                    "public_reachable": "funnel" in live_kinds,
                    # 手表出门直连的前提:配对时能不能给它签发进 tailnet 的钥匙。
                    # 只看配置、不发请求 —— 这个端点不该因为 headscale 慢而变慢。
                    "watch_tailnet": _watch_tailnet_status(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_paths", exc)

    @router.get("/api/v1/pair/peers")
    async def list_peers():
        try:
            from core.peer_trust import get_peer_trust_book

            peers = [p.to_dict() for p in get_peer_trust_book().list_peers()]
            return JSONResponse({"success": True, "count": len(peers), "peers": peers})
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_list_peers", exc)

    @router.get("/api/v1/pair/peers/{device_id}")
    async def get_peer(device_id: str):
        try:
            from core.peer_trust import get_peer_trust_book

            book = get_peer_trust_book()
            rec = book.get(device_id)
            if rec is None:
                # 未登记不是错误:如实告知它当前按默认信任处理,而不是 404 让调用方
                # 以为"这台设备不存在"。
                return JSONResponse(
                    {
                        "success": True,
                        "registered": False,
                        "device_id": device_id,
                        "effective_trust": book.trust_of(device_id).value,
                        "hint": "该对端尚未配对,按默认信任级别处理",
                    }
                )
            return JSONResponse({"success": True, "registered": True, "peer": rec.to_dict()})
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_get_peer", exc)

    @router.post("/api/v1/pair/trust")
    async def set_trust(req: TrustRequest):
        """调整信任级别 / 自动放行模式。提升信任会同步扩大令牌作用域(下次签发生效)。"""
        try:
            from core.peer_trust import get_peer_trust_book

            book = get_peer_trust_book()
            rec = book.upsert(
                req.device_id,
                trust=req.trust,
                auto_accept=req.auto_accept,
                note=req.note,
            )
            if not _scopes_for_trust(rec.trust):
                from core.device_onboarding.service import cut_off

                await cut_off(req.device_id)
            return JSONResponse(
                {
                    "success": True,
                    "peer": rec.to_dict(),
                    "token_scopes_next_issue": _scopes_for_trust(rec.trust),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_set_trust", exc)

    @router.delete("/api/v1/pair/peers/{device_id}")
    async def remove_peer(device_id: str):
        try:
            from core.device_onboarding.service import get_onboarding_service

            done = await get_onboarding_service().remove(device_id)
            return JSONResponse(
                {"success": True, "removed": done["pairing"], "device_id": device_id, **done["tailnet"]}
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_remove_peer", exc)

    @router.get("/api/v1/tailnet/status")
    async def tailnet_status():
        """内网的总览:用谁的账号、这台电脑在不在里面、网里有哪些设备。"""
        try:
            from core.agent_identity import network_name
            from core.headscale_join import JoinUnavailable, join_status, uses_official_account
            from core.tailnet_membership import roster
            from core.tailnet_node import get_tailnet_node
            from core.tailnet_self_join import autojoin_enabled, current_state

            st = join_status()
            out: Dict[str, object] = {"success": True, **{k: v for k, v in st.items() if k != "user"}}
            out["autojoin"] = autojoin_enabled()
            out["this_computer"] = await asyncio.to_thread(current_state)
            out["tailscale_client"] = await asyncio.to_thread(_tailscale_client_facts)
            out["name"] = network_name()
            out["official"] = uses_official_account()
            out["login_url"] = get_tailnet_node().login_url
            out["error"] = get_tailnet_node().error
            try:
                out["nodes"] = [n.to_dict() for n in await asyncio.to_thread(roster) or []]
            except JoinUnavailable as exc:
                out["nodes"] = []
                out["headscale_error"] = exc.to_dict()
            return JSONResponse(out)
        except Exception as exc:  # noqa: BLE001
            return _server_error("tailnet_status", exc)

    @router.post("/api/v1/tailnet/join-this-computer")
    async def tailnet_join_this_computer():
        """让这台电脑加入内网(启动时也会自动做一次);用官方账号、还没登录时打开登录页。"""
        try:
            from core.tailnet_self_join import ensure_joined

            result = await asyncio.to_thread(ensure_joined, sign_in=True)
            return JSONResponse({"success": result["state"] == "joined", **result})
        except Exception as exc:  # noqa: BLE001
            return _server_error("tailnet_join_this_computer", exc)

    @router.post("/api/v1/tailnet/join-key")
    async def tailnet_join_key(req: JoinKeyRequest):
        """给另一台设备(手机 / 笔记本)签一把一次性加入钥匙,附上怎么用。

        手表不走这里 —— 手表配对时自动拿钥匙。这是给装了 Tailscale 官方客户端的设备用的。
        """
        try:
            from core.headscale_join import JoinUnavailable, issue_join_key
            from core.tailnet_self_join import join_command_for

            try:
                grant = await asyncio.to_thread(issue_join_key)
            except JoinUnavailable as exc:
                return JSONResponse({"success": False, **exc.to_dict()}, status_code=409)
            return JSONResponse(
                {
                    "success": True,
                    "expires_at": grant.expires_at,
                    "single_use": True,
                    **join_command_for(req.device_kind.lower(), grant),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("tailnet_join_key", exc)

    @router.post("/api/v1/pair/check")
    async def check_intent(req: CheckRequest):
        """试算判定,便于排障:为什么这台设备的这个动作被拦/被放行。"""
        try:
            from core.peer_trust import get_peer_trust_book

            book = get_peer_trust_book()
            result = book.check(req.device_id, req.intent)
            rec = book.get(req.device_id)
            return JSONResponse(
                {
                    "success": True,
                    "device_id": req.device_id,
                    "intent": req.intent,
                    "trust": book.trust_of(req.device_id).value,
                    "auto_accept": rec.auto_accept if rec else [],
                    "result": result.value,
                    "checked_at": time.time(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _server_error("pair_check", exc)

    return router
