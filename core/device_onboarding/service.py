"""core/device_onboarding/service.py — 接入服务:候选 → 成员 这一段的唯一编排处。

``observe()``  发现来源看见了东西 → 认领已有成员,或记成候选(不进 UDM)。
``join()``     接一个候选:选路径、执行、按结果推进候选状态;成了就 ``admit()``。
``admit()``    成员登记的唯一口径:UDM(身份)+ 花名册(持久)+ Mesh 编入。
``remove()``   移除成员:UDM、花名册、在线通道、tailnet 身份、Mesh、配对簿一并收回。
``overview()`` 成员(按角色分组、在线通道、驱动)+ 候选 —— 面板与智能体工具读同一份。

在线态不在这里:它归 UCM(``report_presence``),发现来源自己报。
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import time
from typing import Any, Dict, List, Optional

from core import lan_services
from core.device_names import give
from core.device_onboarding import drivers as _drivers  # noqa: F401,E402 — 登记「用已知驱动」这条接入路径
from core.device_onboarding.join_paths import find_join_path, get_join_path, join_paths_for, list_join_paths
from core.device_onboarding.models import (
    AUTOMATABLE,
    Candidate,
    CandidateStatus,
    HumanStep,
    JoinOutcome,
    MemberRecord,
    Observation,
    candidate_id_for,
)
from core.device_onboarding.store import JsonRecordStore
from core.device_onboarding.taxonomy import (
    POSITION_LABELS,
    DevicePosition,
    classify_type,
    has_window,
    is_native_transport,
    position_of,
)

logger = logging.getLogger("Galaxy.Onboarding")

#: 候选「接入要人做什么」的口语说法 —— 用在对话里的播报。
_HUMAN_STEP_WORDS = {
    HumanStep.NONE.value: "可以直接接入",
    HumanStep.APPROVE.value: "你点个头就能接入",
    HumanStep.PHYSICAL_CODE.value: "接入要设备上的配网码",
    HumanStep.CONFIRM_ON_DEVICE.value: "接入要在设备上确认一下",
    HumanStep.RUN_COMMAND.value: "接入要在它上面执行一条命令",
    HumanStep.CREDENTIAL.value: "给我那台机器的登录凭据,剩下的我来做",
}

#: 自动接入到哪一级:off = 全等人;none = 只自动走不需要人的;approve = 连"同意"类也自动。
AUTO_LEVELS = ("off", "none", "approve")


def onboarding_enabled() -> bool:
    return os.getenv("GALAXY_ONBOARDING_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def auto_level() -> str:
    v = os.getenv("GALAXY_ONBOARDING_AUTO", "none").strip().lower()
    return v if v in AUTO_LEVELS else "none"


def _auto_allows(step: str) -> bool:
    level = auto_level()
    if level == "off":
        return False
    allowed = {HumanStep.NONE.value} | ({HumanStep.APPROVE.value} if level == "approve" else set())
    # 物理码、设备上确认、执行命令 永远不在自动化范围内 —— 不看配置。
    return step in allowed and step in {s.value for s in AUTOMATABLE}


async def cut_off(device_id: str) -> None:
    """不再信任这台设备:作废签给它的全部令牌,并断开它此刻的连接。只改名册的话,它手里的令牌到期之前照样连得进来。"""
    from core.capability_token import revoke_subject
    from core.nats_access import revoke_worker

    revoke_subject(device_id)
    await asyncio.to_thread(revoke_worker, device_id)  # 是执行端的话,它在消息总线上的凭据一并收回
    await _ucm().close_device(device_id, code=4401, reason="device_removed")


def _udm():
    from core.unified.device_manager import get_unified_device_manager

    return get_unified_device_manager()


def _ucm():
    from core.unified.connection_manager import get_unified_connection_manager

    return get_unified_connection_manager()


def mesh_roles_for(classes: List[str]) -> List[Any]:
    """能力类 → Mesh 角色(感知 / 执行 / 在场)。"""
    from core.mesh.body_mesh_registry import DeviceRole

    cls = set(classes)
    roles = []
    if cls & {
        "SENSOR_CAMERA",
        "SENSOR_MIC",
        "SENSOR_MOTION",
        "SENSOR_GPS",
        "HOME_SENSOR",
        "GUI_READ",
        "GUI_SCREENSHOT",
    }:
        roles.append(DeviceRole.PERCEPTION)
    if any(c.startswith(("GUI_WRITE", "INPUT_", "SYSTEM_SHELL", "HOME_", "COMPUTE")) for c in cls - {"HOME_SENSOR"}):
        roles.append(DeviceRole.ACTION)
    if cls & {"SYSTEM_NOTIFICATION", "GUI_STREAM", "HOME_MEDIA"}:
        roles.append(DeviceRole.PRESENCE)
    return roles


#: 位置 → 总览里的分组名。
_GROUP_OF = {
    DevicePosition.RELATIVE_SUBJECT.value: "subjects",
    DevicePosition.MEMBER.value: "members",
    DevicePosition.BRIDGED.value: "bridged",
    DevicePosition.OBSERVER.value: "observers",
}


def _type_of(d: Any) -> str:
    """细分类型;分类认不出(别家生态、新种类)时照设备自己报的原话 —— 不往分类表里加种类。"""
    t = str(d.aip_device_type or "")
    if t and t != "unknown":
        return t
    meta = d.metadata if isinstance(getattr(d, "metadata", None), dict) else {}
    said = str(meta.get("reported_type") or "").strip()
    return said or t or str(d.device_type)


def _telling(c: Candidate) -> int:
    p = c.properties
    return lan_services.rank(
        lan_services.describe(str(p.get("service_type") or ""), str(p.get("device_type_urn") or ""))
    )


class OnboardingService:
    def __init__(self) -> None:
        self.candidates: JsonRecordStore[Candidate] = JsonRecordStore(
            "onboarding_candidates.json", to_dict=Candidate.to_dict, from_dict=Candidate.from_dict
        )
        self.roster: JsonRecordStore[MemberRecord] = JsonRecordStore(
            "onboarding_members.json", to_dict=MemberRecord.to_dict, from_dict=MemberRecord.from_dict
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: set = set()

    # ── 生命周期 ────────────────────────────────────────────────────────

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """发现来源常在别的线程回调(zeroconf);自动接入要回到这个事件循环上跑。"""
        self._loop = loop

    def rehydrate(self) -> int:
        """把花名册里的成员以**离线**身份回灌 UDM。身份 ≠ 在线:在线等来源来报。"""
        from core.unified.models import UnifiedDeviceStatus

        udm = _udm()
        n = 0
        for rec in self.roster.values():
            if udm.get_device(rec.device_id) is not None:
                continue
            try:
                udm.register_device_from_dict(rec.device_id, rec.registration_dict())
                udm.update_device_status(rec.device_id, UnifiedDeviceStatus.OFFLINE)
                n += 1
            except Exception as exc:  # noqa: BLE001 — 一台回灌失败不影响其余
                logger.warning("成员 %s 回灌失败: %s", rec.device_id, exc)
        if n:
            logger.info("已把 %d 个成员回灌进设备表(离线,等来源报在线)", n)
        return n

    # ── 发现 ────────────────────────────────────────────────────────────

    def link(self, obs: Observation) -> Optional[str]:
        """看它是不是已有成员。强标识优先,地址最后;对不上不猜。"""
        from core.device_onboarding import ha_client
        from core.device_onboarding.ha_login import is_hub

        if is_hub(obs.properties) and ha_client.ha_configured():
            return "home_assistant"  # 已经登录过的那个中枢,不再当新东西列出来
        udm = _udm()
        ident = {k: str(v) for k, v in (obs.identity or {}).items() if v}
        for key in ("device_id", "worker_id"):
            if ident.get(key) and udm.get_device(ident[key]) is not None:
                return ident[key]
        if ident.get("ha_entity_id") and udm.get_device(f"ha_{ident['ha_entity_id']}") is not None:
            return f"ha_{ident['ha_entity_id']}"
        ips = {ident.get("ip", "")} | set(obs.addresses or [])
        ips.discard("")
        if ips and obs.source in ("mdns", "ssdp", "tailnet"):
            for d in udm.list_devices():
                meta = d.metadata or {}
                if str(getattr(d, "bridge_id", "") or ""):
                    continue
                if {str(d.ip_address or ""), str(meta.get("ip", "")), str(meta.get("remote_ip", ""))} & ips:
                    return d.device_id
        return None

    def observe(self, obs: Observation) -> Optional[Candidate]:
        """发现来源的唯一入口。返回候选(已是成员时返回 None)。"""
        if not onboarding_enabled() or not obs.key:
            return None
        cid = candidate_id_for(obs.source, obs.key)
        existing = self.candidates.get(cid)
        linked = self.link(obs)
        if linked:
            if existing and existing.status != CandidateStatus.JOINED.value:
                existing.status = CandidateStatus.JOINED.value
                existing.linked_device_id = linked
                existing.last_seen = time.time()
                self.candidates.put(cid, existing)
            return None

        now = time.time()
        if existing is None and not obs.present:
            return None  # 没记过的东西走了,没什么可记
        if existing is None:
            info = classify_type(obs.kind_hint, hints=obs.properties)
            cand = Candidate(
                candidate_id=cid,
                source=obs.source,
                key=obs.key,
                name=obs.name or obs.key,
                aip_device_type=info.aip_device_type,
                first_seen=now,
            )
        else:
            cand = existing
        cand.last_seen = now
        cand.present = bool(obs.present)
        if obs.name:
            cand.name = obs.name
        cand.addresses = list(obs.addresses or cand.addresses)
        cand.identity = {**cand.identity, **{k: str(v) for k, v in (obs.identity or {}).items() if v}}
        cand.properties = {**cand.properties, **(obs.properties or {})}
        if obs.capabilities:
            cand.capabilities = list(obs.capabilities)
        if cand.status in (CandidateStatus.NEW.value, CandidateStatus.FAILED.value) or not cand.join_path:
            path = find_join_path(cand)
            cand.join_path = path.name if path else ""
            cand.human_step = path.human_step.value if path else HumanStep.NONE.value
            if not path:
                cand.needs = {"what": "还没有能接入这类设备的路径;可以让智能体找一个驱动(MCP/技能)"}
        self.candidates.put(cid, cand)

        if existing is None and cand.present and cand.status == CandidateStatus.NEW.value:
            path_obj = get_join_path(cand.join_path) if cand.join_path else None
            if path_obj is not None and not path_obj.never_auto and _auto_allows(cand.human_step):
                self._schedule(self.join(cid))
            elif not self._same_device(cand):
                # 第一次见到、又不会自动接入的:在对话里说一声,不等人来问。同一台设备的第二、三条广播不再说。
                from core.device_onboarding.conversation import note_new_candidate

                note_new_candidate(
                    cand.name,
                    getattr(path_obj, "announce", "")
                    or _HUMAN_STEP_WORDS.get(cand.human_step if cand.join_path else "", "还没有现成的接入方式"),
                )
        return cand

    def _schedule(self, coro: Any) -> None:
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                coro.close()
                return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            t = loop.create_task(coro)
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
        else:
            asyncio.run_coroutine_threadsafe(coro, loop)

    # ── 接入 ────────────────────────────────────────────────────────────

    async def join(self, candidate_id: str, inputs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            return {"success": False, "error": f"没有这个候选:{candidate_id}"}
        if cand.status == CandidateStatus.JOINED.value:
            return {"success": True, "candidate": cand.to_dict(), "outcome": {"kind": "joined", "already": True}}
        paths = join_paths_for(cand)
        if not paths:
            return {
                "success": False,
                "candidate": cand.to_dict(),
                "error": cand.needs.get("what") or "没有可用的接入路径",
            }
        given = dict(inputs or {})
        if given and cand.status == CandidateStatus.NEEDS_HUMAN.value:
            # 人填好了上一条接法要的东西:从那一条接着走,不从头试
            paths = paths[next((i for i, p in enumerate(paths) if p.name == cand.join_path), 0) :]
            if cand.needs.get("flow_id"):
                given.setdefault("flow_id", cand.needs["flow_id"])
        cand.status = CandidateStatus.JOINING.value
        self.candidates.put(candidate_id, cand)
        # 一条不通自动换下一条;要人做一件具体的事就停下来说,都不通才算没接成。
        tried = []
        for path in paths:
            try:
                outcome = await path.join(cand, given)
            except Exception as exc:  # noqa: BLE001 — 路径实现的意外错误也要落到候选上,不能卡在 joining
                logger.warning("接入 %s 失败(%s): %s", candidate_id, path.name, exc)
                outcome = JoinOutcome.fail(f"{path.name} 出错:{exc}")
            if outcome.kind != "failed":
                break
            if outcome.error:
                tried.append((path.name, outcome.error))
        if outcome.kind == "failed":
            outcome = JoinOutcome.fail(";".join(dict.fromkeys(e for _, e in tried)) or "试过的接法都接不上它")
        if outcome.kind != "failed" or not path.just_a_try:
            cand.join_path = path.name

        if outcome.kind == "joined":
            cand.status = CandidateStatus.JOINED.value
            cand.error = ""
            cand.needs = dict(outcome.needs or {})
            if outcome.member is not None:
                self.admit(outcome.member)
                cand.linked_device_id = outcome.member.device_id
        elif outcome.kind == "needs_human":
            cand.status = CandidateStatus.NEEDS_HUMAN.value
            cand.human_step = outcome.human_step
            cand.needs = dict(outcome.needs)
        else:
            cand.status = CandidateStatus.FAILED.value
            cand.error = outcome.error
        self.candidates.put(candidate_id, cand)
        logger.info("接入 %s 经 %s → %s", cand.name, path.name, outcome.kind)
        if outcome.kind == "joined":
            _off_the_island(candidate_id)
            for other in self._same_device(cand):
                self._settle(other, CandidateStatus.JOINED, cand.linked_device_id)
        return {"success": outcome.kind != "failed", "candidate": cand.to_dict(), "outcome": outcome.to_dict()}

    def ignore(self, candidate_id: str) -> Dict[str, Any]:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            return {"success": False, "error": f"没有这个候选:{candidate_id}"}
        for c in (cand, *self._same_device(cand)):
            self._settle(c, CandidateStatus.IGNORED)
        _off_the_island(candidate_id)
        return {"success": True, "candidate": cand.to_dict()}

    def _settle(self, cand: Candidate, status: CandidateStatus, device_id: str = "") -> None:
        cand.status = status.value
        cand.linked_device_id = device_id or cand.linked_device_id
        self.candidates.put(cand.candidate_id, cand)

    def _same_device(self, cand: Candidate) -> List[Candidate]:
        """同一台设备的另外几条广播(电视:投屏 + AirPlay + DLNA)。

        按地址认。同一个地址上同一种广播出现两次的,是一台主机替好几样东西在广播(HomeKit 桥),不合并。
        """
        here = [
            c
            for c in self.candidates.values()
            if c.source in ("mdns", "ssdp")
            and c.status not in (CandidateStatus.JOINED.value, CandidateStatus.IGNORED.value)
            and c.present
            and not c.properties.get("is_computer")
            and c.join_path not in ("galaxy_peer", "home_assistant")
        ]
        if cand.candidate_id not in {c.candidate_id for c in here}:
            here.append(cand)
        near = [c for c in here if set(c.addresses) & set(cand.addresses)]
        kinds = [c.properties.get("service_type") for c in near if c.source == "mdns"]
        single = cand.candidate_id in {c.candidate_id for c in near} and len(set(kinds)) == len(kinds)
        return [c for c in near if c.candidate_id != cand.candidate_id] if single else []

    def home_assistant_connected(self, then: str = "") -> None:
        """Home Assistant 登录好了:它自己不再算候选,等着它的那些重新能接,人刚才点的那台接着接。"""
        from core.device_onboarding.ha_login import is_hub

        for c in list(self.candidates.values()):
            if is_hub(c.properties):
                self._settle(c, CandidateStatus.JOINED)
            elif c.status == CandidateStatus.NEEDS_HUMAN.value and "/auth/authorize?" in str(c.needs.get("url") or ""):
                c.needs = {}
                self._settle(c, CandidateStatus.NEW)
        cand = self.candidates.get(then)
        if cand is not None and cand.status != CandidateStatus.JOINED.value:
            self._schedule(self.join(then))

    def admit(self, member: MemberRecord, *, persist: bool = True) -> Any:
        """成员登记的唯一口径。"""
        device = _udm().register_device_from_dict(member.device_id, member.registration_dict())
        if persist:
            member.aip_device_type = device.aip_device_type
            member.execution_model = device.execution_model
            self.roster.put(member.device_id, member)
        try:
            from core.mesh.mesh_auto_enrollment import get_auto_enrollment_service

            get_auto_enrollment_service().on_device_registered(
                member.device_id,
                roles=mesh_roles_for(device.capability_classes),
                metadata={"join_path": member.join_path, "execution_model": device.execution_model},
            )
        except Exception as exc:  # noqa: BLE001 — Mesh 编入失败不影响成员身份
            logger.debug("Mesh 编入 %s 跳过: %s", member.device_id, exc)
        return device

    def rename(self, device_id: str, name: str) -> Dict[str, Any]:
        """给设备起名。面板、智能体、对话里从此都用这个名字;空串 = 用回它自己报的(它下次连上时生效)。"""
        from core.device_onboarding.board import THIS_COMPUTER
        from core.lumiv_websocket_bridge import panel_feed_changed

        device = _udm().get_device(device_id)
        if device is None and device_id != THIS_COMPUTER:
            return {"success": False, "error": f"没有这个成员:{device_id}"}
        kept = give(device_id, name)
        if device is not None and kept:
            _udm().upsert_device_state(device_id, {"device_name": kept}, source="owner_rename")
        panel_feed_changed()
        return {"success": True, "device_id": device_id, "name": kept}

    async def remove(self, device_id: str) -> Dict[str, Any]:
        """移除成员:该收回的都收回,并如实报告每一项做没做成。面板、智能体、设备自己退出都走这里。"""
        done: Dict[str, Any] = {"device_id": device_id}
        await cut_off(device_id)  # 先断:不断开、不作废令牌,它一重连又登记回来了
        done["roster"] = self.roster.pop(device_id) is not None
        udm = _udm()
        known = udm.get_device(device_id)
        device_dict = {"device_id": device_id, "remote_ip": getattr(known, "ip_address", "") or ""} if known else None
        if known is not None:
            udm.unregister_device(device_id)
        done["device_table"] = known is not None
        _ucm().clear_presence(device_id)
        give(device_id, "")
        try:
            from core.tailnet_membership import forget_device

            done["tailnet"] = await asyncio.to_thread(forget_device, device_id, device_dict)
        except Exception as exc:  # noqa: BLE001
            done["tailnet"] = {"tailnet_removed": False, "reason": str(exc)}
        try:
            from core.peer_trust import get_peer_trust_book

            done["pairing"] = bool(get_peer_trust_book().remove(device_id))
        except Exception as exc:  # noqa: BLE001
            done["pairing"] = False
            logger.debug("配对簿移除 %s 跳过: %s", device_id, exc)
        try:
            from core.mesh.mesh_auto_enrollment import get_auto_enrollment_service

            get_auto_enrollment_service().on_device_lost(device_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Mesh 退出 %s 跳过: %s", device_id, exc)
        # 指向它的候选一并清掉,之后再被看见就是一个新候选
        for c in self.candidates.values():
            if c.linked_device_id == device_id:
                self.candidates.pop(c.candidate_id)
        self._not_a_stranger(done["tailnet"])
        done["success"] = bool(done["roster"] or done["device_table"] or done["pairing"])
        return done

    def _not_a_stranger(self, tailnet: Dict[str, Any]) -> None:
        """刚移除、但还留在内网名单里的那一台,别又当新设备推荐给人。"""
        node = tailnet.get("node") or {}
        if not node or tailnet.get("tailnet_removed"):
            return
        key = str(node.get("node_id") or node.get("name") or "")
        cid = candidate_id_for("tailnet", key)
        cand = self.candidates.get(cid) or Candidate(
            candidate_id=cid, source="tailnet", key=key, name=str(node.get("name") or key), first_seen=time.time()
        )
        self._settle(cand, CandidateStatus.IGNORED)

    # ── 总览(面板与智能体读同一份) ───────────────────────────────────────

    def _driver_for(self, d: Any) -> Dict[str, Any]:
        if is_native_transport(getattr(d, "transport", "")):
            return {"kind": "native"}
        try:
            from core.device_node_resolver import get_resolver

            m = get_resolver().resolve(
                device_type=d.aip_device_type or None,
                transport=d.transport or None,
                capabilities=list(d.capability_classes or []),
            )
        except Exception:  # noqa: BLE001
            m = None
        return {"kind": "node", "node": m.implementation.node} if m else {"kind": "none"}

    def member_view(self, d: Any) -> Dict[str, Any]:
        from contracts.registered_runtime_device import from_udm_device

        rrd = from_udm_device(d)
        ucm = _ucm()
        channels = ucm.channel_presence(d.device_id)
        online = any(c.get("online") for c in channels.values()) if channels else bool(rrd.online)
        rec = self.roster.get(d.device_id)
        model = str(getattr(d, "execution_model", "") or "")
        meta = dict(getattr(d, "metadata", None) or {})
        position = position_of(model, meta)
        return {
            "device_id": d.device_id,
            "name": d.device_name or d.device_id,
            "type": _type_of(d),
            "form_factor": d.form_factor,
            "role": model,
            "position": position,
            "position_label": POSITION_LABELS[position],
            "has_window": has_window(meta),
            "online": online,
            "channels": {k: bool(v.get("online")) for k, v in channels.items()},
            # 最近一次任一通道报到的时间(秒);0 = 从没报到过
            "last_seen": max((float(v.get("last_seen") or 0.0) for v in channels.values()), default=0.0),
            "capability_classes": list(d.capability_classes or []),
            "capabilities": list(d.capabilities or []),
            "bridge_id": d.bridge_id,
            "transport": d.transport,
            "driver": self._driver_for(d),
            "join_path": rec.join_path if rec else "",
            "remembered": rec is not None,
        }

    def overview(self, *, include_ignored: bool = False) -> Dict[str, Any]:
        groups: Dict[str, List[Dict[str, Any]]] = {"subjects": [], "members": [], "bridged": [], "observers": []}
        for d in _udm().list_devices():
            if (d.metadata or {}).get("has_presence_runtime"):
                continue  # 智能体自己此刻的(或搬家前的)那个身子,就是中心,不是又一台设备
            v = self.member_view(d)
            groups[_GROUP_OF[v["position"]]].append(v)
        for g in groups.values():
            g.sort(key=lambda v: (not v["online"], v["name"]))

        rows, ignored = [], 0
        for c in self.candidates.values():
            if c.status == CandidateStatus.JOINED.value:
                continue
            if c.status == CandidateStatus.IGNORED.value:
                ignored += 1
                if not include_ignored:
                    continue
            rows.append(c)
        # 同一台设备发几种广播的,只列最能说明它是什么的那一条
        rows.sort(key=lambda c: (not c.present, _telling(c), -c.last_seen))
        cands, covered = [], set()
        for c in rows:
            if c.candidate_id in covered:
                continue
            covered |= {o.candidate_id for o in self._same_device(c)}
            path = get_join_path(c.join_path)
            cands.append({**c.to_dict(), "how": path.description if path else str(c.needs.get("what") or "")})
        cands.sort(key=lambda c: (not c["present"], -c["last_seen"]))
        members_all = [v for g in groups.values() for v in g]
        return {
            "center": {
                "name": platform.node() or "center",
                "position": DevicePosition.CENTER.value,
                "position_label": POSITION_LABELS[DevicePosition.CENTER.value],
                "has_window": True,
            },
            "groups": groups,
            "candidates": cands,
            "summary": {
                "members": len(members_all),
                "online": sum(1 for v in members_all if v["online"]),
                "candidates": len([c for c in cands if c["status"] != CandidateStatus.IGNORED.value]),
                "needs_human": sum(1 for c in cands if c["status"] == CandidateStatus.NEEDS_HUMAN.value),
                "ignored": ignored,
            },
            "auto_level": auto_level(),
            "join_paths": list_join_paths(),
        }


_service: Optional[OnboardingService] = None


def get_onboarding_service() -> OnboardingService:
    global _service
    if _service is None:
        _service = OnboardingService()
    return _service


def reset_onboarding_service() -> None:
    """测试用。"""
    global _service
    _service = None


def _off_the_island(candidate_id: str) -> None:
    """人已经在面板上定了(接入 / 不接入):灵动岛上「有设备在等你同意」那张卡撤掉(core.routes._self_register 推的)。"""
    from core.island_cards import remove_card

    remove_card(f"device:pending:{candidate_id}")
