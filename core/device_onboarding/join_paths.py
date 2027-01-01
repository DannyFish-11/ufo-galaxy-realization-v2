"""core/device_onboarding/join_paths.py — 接入路径:一类设备怎么变成成员。

每条路径是一个类,声明它能接哪种候选、要人做什么,以及怎么接。**新增一种设备 =
新增一条路径类 + ``register_join_path()`` 一行**,接入服务本身不改。

路径只负责"接",不负责"登记":成功时返回 :class:`MemberRecord`,由接入服务统一写
UDM、花名册、在线通道、Mesh(见 service.py)。所以每条路径都拿不到、也不需要拿
UDM —— 登记口径只有一处。

有两种"成功"没有成员记录:经 Home Assistant 接入的集成与 Matter 设备。它们建好之后,
实体由 HA 桥按 ``bridge_id`` 逐个接入(见 core/ha_bridge.py),这里只报"接好了"。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from core import lan_services
from core.device_onboarding import ha_client
from core.device_onboarding.models import Candidate, HumanStep, JoinOutcome, MemberRecord
from core.device_onboarding.taxonomy import ADAPTER_BRIDGED_DEVICE, classify_type

logger = logging.getLogger("Galaxy.Onboarding.JoinPaths")


class JoinPath:
    """接入路径的基类。子类覆盖 ``name`` / ``human_step`` / ``can_handle`` / ``join``。"""

    name = "base"
    human_step = HumanStep.NONE
    description = ""
    #: True = 不论 ``GALAXY_ONBOARDING_AUTO`` 怎么设,都等人(没有任何别的依据能替人点头时)
    never_auto = False
    #: 第一次见到这类候选时在对话里怎么说「要人做什么」;空 = 按 ``human_step`` 的通用说法
    announce = ""
    #: True = 接不接得了要动手试了才知道:排队试它,但不拿它当「这台设备怎么接」的说法
    just_a_try = False

    def can_handle(self, cand: Candidate) -> bool:  # pragma: no cover - 抽象
        raise NotImplementedError

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:  # pragma: no cover - 抽象
        raise NotImplementedError


def _service_type(cand: Candidate) -> str:
    return str(cand.properties.get("service_type") or "")


# ── 开着本系统 App 的手机/手表、tailnet 里还没配对的机器 ──────────────────────────


class GalaxyPeerPath(JoinPath):
    """它自己讲 AIP,缺的只是"证明是你的"。签一个配对码,在那台设备上输入。

    设备上的确认不能由智能体代劳:否则局域网里任何一台装了 App 的设备都能被悄悄拉进来。
    设备领码成功(``/api/v1/pair/claim``)并连上网关后,会经正常登记路径成为成员,
    接入服务按地址把候选认领过去。
    """

    name = "galaxy_peer"
    human_step = HumanStep.CONFIRM_ON_DEVICE
    description = "在那台设备的 Galaxy App 里输入配对码"

    def can_handle(self, cand: Candidate) -> bool:
        if cand.source == "tailnet":
            return not (cand.properties or {}).get("is_computer")  # 电脑走 RunItTherePath
        return cand.source == "mdns" and "_galaxy" in _service_type(cand)

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        from core.agent_card import build_local_card, get_pairing_code_registry, to_link

        link = to_link(build_local_card())
        code, expires_at = get_pairing_code_registry().issue(link)
        who = cand.name or "那台设备"
        return JoinOutcome.ask(
            HumanStep.CONFIRM_ON_DEVICE,
            f"在「{who}」上打开 Galaxy App 的接入页:同一个 Wi-Fi 里直接点「连接」,不在同一个网络就输入配对码 {code}"
            "(10 分钟内有效,只能用一次);然后在这台电脑上点一下「接入」",
            code=code,
            link=link,
            expires_at=expires_at,
        )


# ── 设备自己找上门来登记的(REST,不带任何凭据) ──────────────────────────────────

#: 这类候选的来源名。``core/routes/devices.py`` 与 ``core/routes/compat.py`` 的登记口用它。
SELF_REGISTER_SOURCE = "self_register"


class SelfRegisteredPath(JoinPath):
    """设备自己发 ``POST /api/v1/devices/register``(或旧的 ``/api/devices/register``)来登记,不带任何凭据。

    原先这一步直接写进 UDM:同一局域网谁都能登记一台假设备,接到派过去的任务。所有者定:**在面板上确认**。
    登记口只把它记成候选;人在面板上点「接入」就是那一下确认,接入服务按统一口径写 UDM、花名册、Mesh。
    不受 ``GALAXY_ONBOARDING_AUTO=approve`` 放行 —— 来的请求没带任何凭据,除了人没有别的依据。
    设备之后再来登记时已是成员,登记口走原来那条完整路径(能力表、兼容缓存、广播)。
    """

    name = "self_registered"
    human_step = HumanStep.APPROVE
    never_auto = True
    announce = "它自己找上门来登记的;在面板「全部设置」最上面点「接入」就行,或者跟我说一声"
    description = "设备自己来登记的,你同意了才接入"

    def can_handle(self, cand: Candidate) -> bool:
        return cand.source == SELF_REGISTER_SOURCE

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        reg = dict(cand.properties.get("registration") or {})
        device_id = str(cand.identity.get("device_id") or cand.key)
        kept = ("device_id", "device_name", "device_type", "capabilities", "status", "registered_at", "last_seen")
        return JoinOutcome.joined(
            MemberRecord(
                device_id=device_id,
                device_name=str(reg.get("device_name") or cand.name or device_id),
                device_type=str(reg.get("device_type") or "unknown"),
                aip_device_type=cand.aip_device_type,
                capabilities=list(reg.get("capabilities") or cand.capabilities),
                metadata={k: v for k, v in reg.items() if k not in kept},
                join_path=self.name,
                candidate_id=cand.candidate_id,
            )
        )


# ── Home Assistant:它自己发现、等人确认的集成 ────────────────────────────────────

#: 看起来像"只有人手里才有"的字段名 —— 出现在表单里就是物理码类步骤。
_SECRET_FIELD = re.compile(r"pin|code|password|passcode|pairing|token|key", re.I)


#: 要填的那几格叫什么;没列的照原名(各个集成的字段数不过来)
_LABELS = {
    "code": "设备上的配网码",
    "pairing_code": "设备上的配对码",
    "pin": "PIN 码",
    "host": "地址",
    "ip_address": "地址",
    "port": "端口",
    "username": "用户名",
    "password": "密码",
}


def _form_inputs(schema: Any) -> List[Dict[str, Any]]:
    out = []
    for f in schema or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        out.append(
            {
                "name": f["name"],
                "label": _LABELS.get(f["name"], f["name"]),
                "required": bool(f.get("required")),
                "type": f.get("type", "string"),
                **({"options": [o[0] if isinstance(o, list) else o for o in f["options"]]} if f.get("options") else {}),
                **({"default": f["default"]} if "default" in f else {}),
            }
        )
    return out


#: HA 常见的几种没成,说成人话;别的照它的原词
_FLOW_TROUBLE = {
    "cannot_connect": "Home Assistant 连不上它",
    "connection_error": "Home Assistant 连不上它",
    "invalid_response": "Home Assistant 连不上它",
    "invalid_auth": "账号、密码或码不对",
    "authentication_error": "账号、密码或码不对",
    "no_devices": "Home Assistant 没找到能配的设备,看看它是不是已经配给别的 App 了",
    "no_devices_found": "Home Assistant 没找到这种设备",
}

#: HA 表单里问「它在哪」的字段 —— 我们扫到它时就知道了,不问人
_HOST_FIELDS = ("host", "ip_address")


async def start_ha_flow(handler: str, cand: Candidate) -> JoinOutcome:
    """HA 还没发现它:替人在 HA 里发起 *handler* 这个集成,地址填我们扫到的那个。"""
    try:
        step = await ha_client.ha_rest(
            "POST", "/api/config/config_entries/flow", {"handler": handler}, timeout_s=ha_client.FLOW_TIMEOUT_S
        )
    except ha_client.HAUnavailable as exc:
        return JoinOutcome.fail(exc.reason)
    host = next(iter(cand.addresses), "")
    known = {k: host for k in _HOST_FIELDS if host}
    return await advance_ha_flow(str(step.get("flow_id") or ""), {}, label=cand.name, step=step, known=known)


_TYPES = {"integer": int, "float": float, "boolean": lambda v: str(v).strip().lower() in ("1", "true", "yes", "on")}


def _typed(fields: List[Dict[str, Any]], given: Dict[str, Any]) -> Dict[str, Any]:
    """人填的都是文字,HA 要的是它声明的类型;空着的选填项不送。"""
    kinds = {f["name"]: _TYPES.get(str(f["type"])) for f in fields}
    out = {}
    for k, v in given.items():
        if v == "" or v is None:
            continue
        try:
            out[k] = kinds[k](v) if kinds.get(k) else v
        except ValueError:
            out[k] = v  # 填错了交给 HA 去说哪里不对
    return out


async def _flow_step(flow_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """推进一步;*body* 不给就只看它停在哪一步 —— 空着往前推,HA 按「没填必填项」拒绝。"""
    where = f"/api/config/config_entries/flow/{flow_id}"
    if body is None:
        return await ha_client.ha_rest("GET", where)
    return await ha_client.ha_rest("POST", where, body, timeout_s=ha_client.FLOW_TIMEOUT_S)


async def advance_ha_flow(
    flow_id: str,
    inputs: Dict[str, Any],
    *,
    label: str = "",
    step: Optional[Dict[str, Any]] = None,
    known: Optional[Dict[str, Any]] = None,
) -> JoinOutcome:
    """把 HA 的一个配置流往前推。无字段的确认步自动走,要字段就告诉人要填什么。

    *step*:刚发起的流,第一步已经在手里。*known*:我们替人填得上的字段。"""
    try:
        given = {k: v for k, v in inputs.items() if k != "flow_id"}
        step = step or await _flow_step(flow_id)
        if given:
            step = await _flow_step(flow_id, _typed(_form_inputs(step.get("data_schema")), given))
        for _ in range(4):  # 大多数流一两步;设上限防止对端异常时死循环
            kind = str(step.get("type", ""))
            if kind == "create_entry":
                title = step.get("title") or label or step.get("handler", "")
                return JoinOutcome(
                    kind="joined", needs={"what": f"已在 Home Assistant 里添加「{title}」,设备会自动出现"}
                )
            if kind == "abort":
                reason = str(step.get("reason") or "")
                if reason in ("single_instance_allowed", "already_configured"):
                    return JoinOutcome(kind="joined", needs={"what": "Home Assistant 里已经有它了,会自动出现"})
                return JoinOutcome.fail(f"Home Assistant 没接成:{_FLOW_TROUBLE.get(reason, reason or '没说原因')}")
            if kind != "form":
                # external / progress / menu:这一步只能在 HA 的界面里完成
                return JoinOutcome.ask(
                    HumanStep.APPROVE,
                    "这一步要在 Home Assistant 的界面里完成(设置 → 设备与服务)",
                    url=f"{ha_client.ha_settings()['url']}/config/integrations",
                    flow_id=flow_id,
                )
            fields, errors = _form_inputs(step.get("data_schema")), step.get("errors") or {}
            body = {f["name"]: f["default"] for f in fields if "default" in f}
            body.update({f["name"]: known[f["name"]] for f in fields if f["name"] in (known or {})})
            known = None  # 只替人填一次:填了还报错,就把错误交给人看
            missing = [f for f in fields if f["required"] and f["name"] not in body]
            if errors or missing:
                trouble = "、".join(_FLOW_TROUBLE.get(str(e), str(e)) for e in dict.fromkeys(errors.values()))
                secret = any(_SECRET_FIELD.search(f["name"]) for f in missing)
                return JoinOutcome.ask(
                    HumanStep.PHYSICAL_CODE if secret else HumanStep.APPROVE,
                    (f"上一步没成({trouble})。" if trouble else "")
                    + f"添加「{label or step.get('handler', '')}」需要填写:"
                    + "、".join(f["label"] for f in missing or fields),
                    inputs=missing or fields,
                    errors=errors,
                    flow_id=flow_id,
                )
            step = await _flow_step(flow_id, body)
    except ha_client.HAUnavailable as exc:
        return JoinOutcome.fail(exc.reason)
    return JoinOutcome.fail("Home Assistant 的配置流步数异常,已停止")


class HAFlowPath(JoinPath):
    name = "ha_flow"
    human_step = HumanStep.APPROVE
    description = "确认 Home Assistant 已发现的集成"

    def can_handle(self, cand: Candidate) -> bool:
        return cand.source == "ha_flow"

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        return await advance_ha_flow(cand.key, inputs, label=cand.name)


# ── Matter:配网码经 HA 的 Matter 集成 ────────────────────────────────────────────


class MatterViaHAPath(JoinPath):
    name = "matter_via_ha"
    human_step = HumanStep.PHYSICAL_CODE
    description = "输入设备上的 Matter 配网码"

    def can_handle(self, cand: Candidate) -> bool:
        return cand.source == "mdns" and _service_type(cand).startswith("_matterc")

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        if not ha_client.ha_configured():
            return _asks_for_ha(cand)
        code = str(inputs.get("code") or "").strip()
        if not code:
            return JoinOutcome.ask(
                HumanStep.PHYSICAL_CODE,
                "需要设备上的 Matter 配网码(贴纸或二维码:MT: 开头,或 11 位数字)",
                inputs=[{"name": "code", "label": _LABELS["code"], "required": True, "type": "string"}],
            )
        try:
            await ha_client.ha_ws_command({"type": "matter/commission", "code": code})
        except ha_client.HAUnavailable as exc:
            return JoinOutcome.fail(exc.reason)
        return JoinOutcome(kind="joined", needs={"what": "已交给 Home Assistant 入网,设备会自动出现"})


# ── Home Assistant 自己,和其他局域网设备(投屏、HomeKit、UPnP):经 HA 的对应集成 ─────────


def _asks_for_ha(cand: Candidate, handlers: Tuple[str, ...] = ()) -> JoinOutcome:
    """要经 Home Assistant、而它还没连上:找到了就给登录网址,没找到就说清楚差什么。"""
    from core.device_onboarding.ha_login import found_hub, login_url

    hub = found_hub()
    if hub:
        return JoinOutcome.ask(
            HumanStep.APPROVE,
            f"「{cand.name}」要经 Home Assistant 接入。在打开的网页里登录 Home Assistant,登录好它会接着接入",
            url=login_url(hub, then=cand.candidate_id),
        )
    return JoinOutcome.ask(
        HumanStep.APPROVE,
        "这类设备要经 Home Assistant 接入,网络里没找到它。已经装了的,在「全部设置 → 设备」里填上它的地址和令牌;"
        "没装的,可以让我另找一个能控制它的驱动",
        ha_integration=(handlers or ("",))[0],
    )


class HomeAssistantHubPath(JoinPath):
    """Home Assistant 自己:在它的网页上登录一次,不用手抄地址和令牌(见 ha_login.py)。"""

    name = "home_assistant"
    human_step = HumanStep.CREDENTIAL
    announce = "点「接入」后登录一次,它管着的家电就都能用了"
    description = "登录一次 Home Assistant"

    def can_handle(self, cand: Candidate) -> bool:
        return cand.source == "mdns" and lan_services.HOME_ASSISTANT in _service_type(cand)

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        from core.device_onboarding.ha_login import hub_address, login_url

        return JoinOutcome.ask(
            HumanStep.CREDENTIAL,
            "在打开的网页里登录 Home Assistant,登录好就接上了",
            url=login_url(hub_address(cand), then=cand.candidate_id),
        )


class ViaHomeAssistantPath(JoinPath):
    """局域网里能看见、但本系统没有专门驱动的设备:交给 HA 那 3000 多种集成。

    HA 自己已经发现的,推进它那个待确认的流;还没发现的,替人发起对应集成的流,地址由我们填。
    """

    name = "via_home_assistant"
    human_step = HumanStep.APPROVE
    description = "经 Home Assistant 的对应集成接入"

    def can_handle(self, cand: Candidate) -> bool:
        # 蓝牙:HA 的 bluetooth 集成会自己发现、建流;这里按名字找到那个流推进。电脑没有集成可走
        return cand.source in ("mdns", "ssdp", "bluetooth") and not cand.properties.get("is_computer")

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        row = lan_services.describe(_service_type(cand), str(cand.properties.get("device_type_urn") or ""))
        handlers = row.ha if row else ()
        if not ha_client.ha_configured():
            return _asks_for_ha(cand, handlers)
        flow_id = str(inputs.get("flow_id") or "") or await self._find_flow(cand, handlers)
        if flow_id:
            return await advance_ha_flow(flow_id, inputs, label=cand.name)
        if handlers:
            return await start_ha_flow(handlers[0], cand)
        return JoinOutcome.ask(
            HumanStep.APPROVE,
            f"Home Assistant 还没发现「{cand.name}」,也看不出该用它的哪个集成;在它的「设备与服务」里添加后会自动出现",
            url=f"{ha_client.ha_settings()['url']}/config/integrations",
        )

    @staticmethod
    async def _find_flow(cand: Candidate, handlers: Tuple[str, ...]) -> str:
        try:
            flows = await ha_client.ha_rest("GET", "/api/config/config_entries/flow")
        except ha_client.HAUnavailable:
            return ""
        name = (cand.name or "").strip().lower()
        hosts = {a.lower() for a in cand.addresses}
        same = [f for f in flows or [] if not handlers or f.get("handler") in handlers]
        for f in same:
            ctx = f.get("context") or {}
            placeholders = {str(v).lower() for v in (ctx.get("title_placeholders") or {}).values()}
            if (name and any(name in p or p in name for p in placeholders if p)) or (hosts & placeholders):
                return str(f.get("flow_id", ""))
        return str(same[0].get("flow_id", "")) if handlers and len(same) == 1 else ""


# ── 局域网里开着远程登录的电脑:智能体登进去装客户端 ──────────────────────────────


class RunItTherePath(JoinPath):
    """没开远程登录的电脑:人在它上面跑一条命令。"""

    name = "run_it_there"
    human_step = HumanStep.RUN_COMMAND
    description = "在那台电脑上跑一条命令"

    def can_handle(self, cand: Candidate) -> bool:
        p = cand.properties or {}
        return cand.source in ("mdns", "tailnet") and bool(p.get("is_computer")) and not p.get("remote_login")

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        if cand.source == "tailnet":
            # 它已经在内网里,人不一定在同一个 Wi-Fi:带上配对码和内网地址
            from core.agent_card import build_local_card, get_pairing_code_registry, to_link
            from core.device_onboarding.gateway_address import gateway_http_base

            card = build_local_card()
            code, _expires = get_pairing_code_registry().issue(to_link(card))
            return JoinOutcome.ask(
                HumanStep.RUN_COMMAND,
                f"在「{cand.name}」上的本仓库目录里执行下面这条(要有 Python,10 分钟内有效),再在这台电脑上点「接入」",
                commands=[
                    f"python -m device_client --pair {code}"
                    f" --gateway {gateway_http_base(card, 'tailscale')} --install-autostart"
                ],
            )
        return JoinOutcome.ask(
            HumanStep.RUN_COMMAND,
            f"「{cand.name}」没开远程登录,我进不去。在它上面的本仓库目录里执行下面这条(要有 Python),再在这台电脑上点「接入」",
            commands=["python -m device_client --pair --install-autostart"],
        )


class RemoteInstallPath(JoinPath):
    """一台开着远程登录的电脑:人给一次登录凭据,其余由智能体做完(见 remote_install.py)。

    这条路省掉的是"人去敲命令",**不是"那台电脑同意"**:它得先自己打开远程登录,
    人还得把凭据给我们一次。两样都齐了才有这条路 —— 所以 ``human_step`` 是
    ``credential``,它不在 ``AUTOMATABLE`` 里,**永远不会被自动接入**。

    没广播 ``_ssh``/``_sftp-ssh``(``remote_login``)的登不进去,走 :class:`RunItTherePath`;
    Windows 能登进去但执行层还不能远程装,同样如实给一条在它上面执行的命令。
    """

    name = "remote_install"
    human_step = HumanStep.CREDENTIAL
    description = "我登进那台电脑,把客户端装好并配对(需要你给一次登录凭据)"

    def can_handle(self, cand: Candidate) -> bool:
        p = cand.properties or {}
        return cand.source == "mdns" and bool(p.get("is_computer")) and bool(p.get("remote_login"))

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        from core.device_onboarding.remote_install import (
            RemoteInstallError,
            credential_inputs,
            install_and_pair,
        )

        host = next((a for a in cand.addresses if a), "") or str((cand.properties or {}).get("mdns_server") or "")
        if not host:
            return JoinOutcome.fail("不知道那台电脑的地址")
        if not str(inputs.get("username") or "").strip() or not (inputs.get("password") or inputs.get("private_key")):
            return JoinOutcome.ask(
                HumanStep.CREDENTIAL,
                f"要我登进「{cand.name}」({host})把客户端装好的话,给我它的登录用户名和密码(或一份私钥)。"
                "凭据只用这一次,不会存下来",
                inputs=credential_inputs(),
                host=host,
            )

        from core.agent_card import build_local_card, get_pairing_code_registry, to_link
        from core.device_onboarding.gateway_address import gateway_http_base
        from core.pairing_consent import ask_person, get_pairing_consent

        card = build_local_card()
        # 动手之前先在电脑上问:等它装完再问,那台电脑会一直挂在配对那一步
        agreed, why = await ask_person(cand.name or host, "computer", host, "")
        if not agreed:
            return JoinOutcome.fail(f"没有批准让「{cand.name or host}」接入:{why}")
        get_pairing_consent().agreed(card)
        code, _expires = get_pairing_code_registry().issue(to_link(card))
        gateway = gateway_http_base(card)
        try:
            out = await install_and_pair(host, inputs, code, gateway)
        except RemoteInstallError as exc:
            return JoinOutcome.fail(f"{exc}(下一步:{exc.how_to_fix})")
        if not out.get("installed"):
            # Windows:登进去了,但执行层还不能远程装 —— 如实给命令,不假装装好了
            return JoinOutcome.ask(
                HumanStep.RUN_COMMAND,
                f"{out.get('why', '这台电脑不能远程装客户端')}。在它上面执行:{out['commands'][0]}",
                commands=out.get("commands", []),
                facts=out.get("facts", {}),
            )
        # 装好了、配对了,但**还不算成员** —— 成员身份由它自己连上主脑时经配对链产生
        # (见 core/routes/pairing.py)。这里只报"手上这步做完了",接入平面按地址认领它。
        return JoinOutcome.ask(
            HumanStep.NONE,
            f"已经在「{cand.name}」上装好客户端并配对,它连上来我就告诉你",
            remote=out,
        )


# ── 插在主脑本机上的:串口设备、CAN 总线 ──────────────────────────────────────────


class LocalBusPath(JoinPath):
    """插在主脑这台机器上的串口设备 / CAN 总线(见 local_buses.py)。

    点一下同意就登记为成员:有了固定身份和在线通道(拔掉、断开都看得到),传输记为
    ``serial`` / ``canbus``,本机路径(``/dev/ttyUSB0``、``can0``)放在 ``transport_target``。
    **登记不等于会说它的协议**:串口那头是 Arduino 自定义指令还是 Modbus,CAN 上跑的是
    CANopen 还是 J1939,都要驱动来讲 —— 登记后智能体按能力 ``serial_io`` / ``canbus``
    去找驱动(MCP / 技能),找不到就如实说。
    """

    name = "local_bus"
    human_step = HumanStep.APPROVE
    description = "同意把插在主脑上的这个设备登记为成员"

    _TRANSPORT = {"serial": "serial", "can": "canbus"}

    def can_handle(self, cand: Candidate) -> bool:
        return cand.source in self._TRANSPORT

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        device_id = cand.identity.get("device_id") or ""
        if not device_id:
            return JoinOutcome.fail("候选缺少设备 id")
        props = dict(cand.properties)
        target = str(props.get("device") or props.get("interface") or "")
        info = classify_type(cand.aip_device_type)
        return JoinOutcome.joined(
            MemberRecord(
                device_id=device_id,
                device_name=cand.name or device_id,
                device_type=info.platform,
                aip_device_type=info.aip_device_type,
                transport=self._TRANSPORT[cand.source],
                execution_model=ADAPTER_BRIDGED_DEVICE,
                capabilities=list(cand.capabilities),
                metadata={"transport_target": target, "attached_to": "gateway_host", "bus_properties": props},
                join_path=self.name,
                candidate_id=cand.candidate_id,
            )
        )


# ── 注册表 ──────────────────────────────────────────────────────────────────────

_REGISTRY: List[JoinPath] = []


def register_join_path(path: JoinPath, *, before: str = "") -> None:
    """登记一条路径。*before*:排在哪一条前面(更专门的先试);不给就排最后。"""
    global _REGISTRY
    _REGISTRY = [p for p in _REGISTRY if p.name != path.name]
    at = next((i for i, p in enumerate(_REGISTRY) if p.name == before), len(_REGISTRY))
    _REGISTRY.insert(at, path)


def join_paths_for(cand: Candidate) -> List[JoinPath]:
    """能试的全部接法,按优先级排好 —— 前一条不通就试下一条。"""
    out = []
    for p in _REGISTRY:
        try:
            if p.can_handle(cand):
                out.append(p)
        except Exception as exc:  # noqa: BLE001 — 一条路径判断出错不影响其余
            logger.debug("接入路径 %s 判断失败: %s", p.name, exc)
    return out


def find_join_path(cand: Candidate) -> Optional[JoinPath]:
    """最先会走的那一条(给人看「这台怎么接」)。"""
    return next((p for p in join_paths_for(cand) if not p.just_a_try), None)


def get_join_path(name: str) -> Optional[JoinPath]:
    return next((p for p in _REGISTRY if p.name == name), None)


def list_join_paths() -> List[Dict[str, str]]:
    return [{"name": p.name, "human_step": p.human_step.value, "description": p.description} for p in _REGISTRY]


# 顺序即优先级:自己会说本系统协议的在前,"经 HA"这条兜底在最后。驱动那两条由 drivers.py 插进来。
for _p in (
    SelfRegisteredPath(),
    GalaxyPeerPath(),
    HomeAssistantHubPath(),
    MatterViaHAPath(),
    LocalBusPath(),
    RemoteInstallPath(),
    RunItTherePath(),
    HAFlowPath(),
    ViaHomeAssistantPath(),
):
    register_join_path(_p)
