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
from typing import Any, Dict, List, Optional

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
        return cand.source == "tailnet" or (cand.source == "mdns" and "_galaxy" in _service_type(cand))

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        from core.agent_card import build_local_card, get_pairing_code_registry, to_link

        link = to_link(build_local_card())
        code, expires_at = get_pairing_code_registry().issue(link)
        who = cand.name or "那台设备"
        return JoinOutcome.ask(
            HumanStep.CONFIRM_ON_DEVICE,
            f"在「{who}」的 Galaxy App 接入页输入配对码 {code}(10 分钟内有效,只能用一次),然后在这台电脑上点一下「批准」",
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


def _form_inputs(schema: Any) -> List[Dict[str, Any]]:
    out = []
    for f in schema or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        out.append(
            {
                "name": f["name"],
                "required": bool(f.get("required")),
                "type": f.get("type", "string"),
                **({"default": f["default"]} if "default" in f else {}),
            }
        )
    return out


async def advance_ha_flow(flow_id: str, inputs: Dict[str, Any], *, label: str = "") -> JoinOutcome:
    """把 HA 的一个配置流往前推。无字段的确认步自动走,要字段就告诉人要填什么。"""
    body: Dict[str, Any] = dict(inputs or {})
    for _ in range(4):  # 大多数流一两步;设上限防止对端异常时死循环
        try:
            step = await ha_client.ha_rest("POST", f"/api/config/config_entries/flow/{flow_id}", body)
        except ha_client.HAUnavailable as exc:
            return JoinOutcome.fail(exc.reason)
        kind = str(step.get("type", ""))
        if kind == "create_entry":
            title = step.get("title") or label or step.get("handler", "")
            return JoinOutcome(kind="joined", needs={"what": f"已在 Home Assistant 里添加「{title}」,设备会自动出现"})
        if kind == "abort":
            return JoinOutcome.fail(f"Home Assistant 中止了:{step.get('reason', '未知原因')}")
        if kind == "form":
            fields = _form_inputs(step.get("data_schema"))
            missing = [f for f in fields if f["required"] and f["name"] not in body and "default" not in f]
            if not missing and not (step.get("errors") or {}):
                body = {f["name"]: f["default"] for f in fields if "default" in f}
                continue
            secret = any(_SECRET_FIELD.search(f["name"]) for f in missing)
            return JoinOutcome.ask(
                HumanStep.PHYSICAL_CODE if secret else HumanStep.APPROVE,
                f"添加「{label or step.get('handler', '')}」需要填写:"
                + "、".join(f["name"] for f in missing or fields),
                inputs=missing or fields,
                errors=step.get("errors") or {},
                flow_id=flow_id,
            )
        # external / progress / menu:这一步只能在 HA 的界面里完成
        return JoinOutcome.ask(
            HumanStep.APPROVE,
            "这一步要在 Home Assistant 的界面里完成(设置 → 设备与服务)",
            url=f"{ha_client.ha_settings()['url']}/config/integrations",
            flow_id=flow_id,
        )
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
        code = str(inputs.get("code") or "").strip()
        if not code:
            return JoinOutcome.ask(
                HumanStep.PHYSICAL_CODE,
                "需要设备上的 Matter 配网码(贴纸或二维码:MT: 开头,或 11 位数字)",
                inputs=[{"name": "code", "required": True, "type": "string"}],
            )
        if not ha_client.ha_configured():
            return JoinOutcome.fail(
                "Matter 设备经 Home Assistant 入网:先在面板填 HA 地址和令牌,并在 HA 里装 Matter 集成"
            )
        try:
            await ha_client.ha_ws_command({"type": "matter/commission", "code": code})
        except ha_client.HAUnavailable as exc:
            return JoinOutcome.fail(exc.reason)
        return JoinOutcome(kind="joined", needs={"what": "已交给 Home Assistant 入网,设备会自动出现"})


# ── 其他局域网设备(投屏、HomeKit、UPnP):经 HA 的对应集成 ───────────────────────

#: mDNS 服务类型 / SSDP 设备类型 → HA 集成名(用于在 HA 已发现的流里找到它)。
_HA_HANDLER_BY_SERVICE = {
    "_googlecast": "cast",
    "_hap": "homekit_controller",
    "_matter._tcp": "matter",
    "_ipp": "ipp",
    "_printer": "ipp",
    "_airplay": "apple_tv",
    "_spotify-connect": "spotify",
    "_sonos": "sonos",
    "_hue": "hue",
    "_esphomelib": "esphome",
    "_shelly": "shelly",
    "_miio": "xiaomi_miio",
    "_elg": "elgato",
    "_wled": "wled",
    "_androidtvremote2": "androidtv_remote",
    "mediarenderer": "dlna_dmr",
    "mediaserver": "dlna_dms",
    "internetgatewaydevice": "upnp",
}


def ha_handler_for(cand: Candidate) -> str:
    key = (_service_type(cand) + " " + str(cand.properties.get("device_type_urn", ""))).lower()
    for needle, handler in _HA_HANDLER_BY_SERVICE.items():
        if needle in key:
            return handler
    return ""


class ViaHomeAssistantPath(JoinPath):
    """局域网里能看见、但本系统没有专门驱动的设备:交给 HA 那 3000 多种集成。

    做法:在 HA 已发现、待确认的流里找到它(按名字或集成名),推进那个流。
    HA 还没发现它时,如实告诉人去 HA 里加哪个集成。
    """

    name = "via_home_assistant"
    human_step = HumanStep.APPROVE
    description = "经 Home Assistant 的对应集成接入"

    def can_handle(self, cand: Candidate) -> bool:
        # 蓝牙:HA 的 bluetooth 集成会自己发现、建流;这里按名字找到那个流推进
        return cand.source in ("mdns", "ssdp", "bluetooth")

    async def join(self, cand: Candidate, inputs: Dict[str, Any]) -> JoinOutcome:
        handler = ha_handler_for(cand)
        if not ha_client.ha_configured():
            return JoinOutcome.ask(
                HumanStep.APPROVE,
                "这类设备经 Home Assistant 接入:先在面板「设备」里填 HA 地址和令牌",
                ha_integration=handler,
            )
        flow_id = str(inputs.get("flow_id") or "") or await self._find_flow(cand, handler)
        if not flow_id:
            return JoinOutcome.ask(
                HumanStep.APPROVE,
                f"Home Assistant 还没发现「{cand.name}」"
                + (f";在 HA 里添加「{handler}」集成后再接一次" if handler else ";在 HA 里添加对应集成后再接一次"),
                ha_integration=handler,
                url=f"{ha_client.ha_settings()['url']}/config/integrations",
            )
        return await advance_ha_flow(flow_id, {k: v for k, v in inputs.items() if k != "flow_id"}, label=cand.name)

    @staticmethod
    async def _find_flow(cand: Candidate, handler: str) -> str:
        try:
            flows = await ha_client.ha_rest("GET", "/api/config/config_entries/flow")
        except ha_client.HAUnavailable:
            return ""
        name = (cand.name or "").strip().lower()
        hosts = {a.lower() for a in cand.addresses}
        same_handler = [f for f in flows or [] if not handler or f.get("handler") == handler]
        for f in same_handler:
            ctx = f.get("context") or {}
            placeholders = {str(v).lower() for v in (ctx.get("title_placeholders") or {}).values()}
            if (name and any(name in p or p in name for p in placeholders if p)) or (hosts & placeholders):
                return str(f.get("flow_id", ""))
        return str(same_handler[0].get("flow_id", "")) if len(same_handler) == 1 else ""


# ── 局域网里开着远程登录的电脑:智能体登进去装客户端 ──────────────────────────────


class RemoteInstallPath(JoinPath):
    """一台开着远程登录的电脑:人给一次登录凭据,其余由智能体做完(见 remote_install.py)。

    这条路省掉的是"人去敲命令",**不是"那台电脑同意"**:它得先自己打开远程登录,
    人还得把凭据给我们一次。两样都齐了才有这条路 —— 所以 ``human_step`` 是
    ``credential``,它不在 ``AUTOMATABLE`` 里,**永远不会被自动接入**。

    只有真广播了 ``_ssh``/``_sftp-ssh`` 的电脑才走这条(``remote_login``),否则登不进去,
    提议了也是白提。Windows 能登进去但执行层还不能远程装,那时如实回一条给人执行的命令。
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


def register_join_path(path: JoinPath, *, first: bool = False) -> None:
    """登记一条路径。``first=True`` 放到最前(更专门的路径应先于泛化路径被选中)。"""
    global _REGISTRY
    _REGISTRY = [p for p in _REGISTRY if p.name != path.name]
    if first:
        _REGISTRY.insert(0, path)
    else:
        _REGISTRY.append(path)


def find_join_path(cand: Candidate) -> Optional[JoinPath]:
    for p in _REGISTRY:
        try:
            if p.can_handle(cand):
                return p
        except Exception as exc:  # noqa: BLE001 — 一条路径判断出错不影响其余
            logger.debug("接入路径 %s 判断失败: %s", p.name, exc)
    return None


def get_join_path(name: str) -> Optional[JoinPath]:
    return next((p for p in _REGISTRY if p.name == name), None)


def list_join_paths() -> List[Dict[str, str]]:
    return [{"name": p.name, "human_step": p.human_step.value, "description": p.description} for p in _REGISTRY]


# 顺序即优先级:专门的在前,"经 HA"这条兜底在最后。
for _p in (
    SelfRegisteredPath(),
    MatterViaHAPath(),
    GalaxyPeerPath(),
    LocalBusPath(),
    RemoteInstallPath(),
    HAFlowPath(),
    ViaHomeAssistantPath(),
):
    register_join_path(_p)
