"""
galaxy_gateway/android/handlers/capability_report.py

Handles capability_report messages from Android devices.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core.android_device_state_store import absorb_capability_report_semantics
from core.capability_runtime.capability_state import CapabilityAvailability
from core.unified.capability_authority import CapabilityAuthority
from core.unified.capability_contract import CapabilityContract, CapabilitySource
from core.unified.gateway_capability_projection import normalize_gateway_exec_mode
from galaxy_gateway.android.message_builder import MessageBuilder

if TYPE_CHECKING:
    from galaxy_gateway.android_bridge import AndroidBridge

logger = logging.getLogger(__name__)


def _sync_supported_actions_to_capability_authority(
    *,
    device_id: str,
    supported_actions: List[Any],
    capability_schemas: List[Any],
    version: Any,
    action_descriptions: Optional[Dict[str, Any]] = None,
) -> int:
    """Project Android-reported actions into canonical gateway capability contracts."""
    action_descriptions = action_descriptions if isinstance(action_descriptions, dict) else {}
    schema_by_action: dict[str, dict[str, Any]] = {}
    for schema_entry in capability_schemas:
        if isinstance(schema_entry, dict) and schema_entry.get("action"):
            schema_by_action[str(schema_entry["action"])] = dict(schema_entry)

    authority = CapabilityAuthority.get_instance()
    upserted = 0

    for action in supported_actions:
        action_str = action if isinstance(action, str) else str(action)
        schema_dict = dict(schema_by_action.get(action_str, {}))
        # 设备给的一句话说明(capability_schemas[].description,或旧式 action_descriptions 映射)
        # 原样进能力权威面 —— 模型在设备整体卡里读到的就是它(core/device_onboarding/device_card.py)。
        said = str(schema_dict.get("description") or action_descriptions.get(action_str) or "").strip()
        if version and not schema_dict.get("version"):
            schema_dict["version"] = str(version)

        exec_mode = normalize_gateway_exec_mode(schema_dict.get("exec_mode"))
        capability_name = f"gateway__{device_id}__{action_str}"
        registered_at = time.time()

        authority.upsert_contract(
            CapabilityContract(
                name=capability_name,
                description=said[:200] or f"[Gateway:{device_id}] Device capability: {action_str}",
                source=CapabilitySource.GATEWAY,
                source_id=device_id,
                version=str(schema_dict.get("version") or "1.0"),
                parameters=dict(schema_dict.get("params") or {}),
                available=True,
                tags=list(schema_dict.get("tags") or []),
                metadata={
                    "device_id": device_id,
                    "action": action_str,
                    "returns": dict(schema_dict.get("returns") or {}),
                    "exec_mode": exec_mode,
                    "registered_at": registered_at,
                },
            ),
            mutation_source="android.capability_report",
            publication_source="android_capability_report",
            lifecycle_event="capability_registered",
            sync_runtime_registry=False,
        )
        authority.update_runtime(
            capability_name,
            availability=CapabilityAvailability.AVAILABLE.value,
            device_bindings=[device_id],
            preferred_device_ids=[device_id],
            metadata={
                "participant_kind": "gateway",
                "exec_mode": exec_mode,
                "network_reachability": "reachable",
                "report_origin": "android_capability_report",
            },
            mutation_source="android.capability_report",
            lifecycle_event="capability_runtime_registered",
        )
        upserted += 1

    # 这次没报的动作撤掉:人在手机上收回了权限、新版 App 不再报做不了的动作。设备整体卡列的是能力权威面里
    # 这台设备的全部 gateway__<id>__*(core/device_onboarding/device_card.py),留着旧的,智能体就会去调、再失败。
    reported = {f"gateway__{device_id}__{a if isinstance(a, str) else str(a)}" for a in supported_actions}
    prefix = f"gateway__{device_id}__"
    for record in authority.list_records(CapabilitySource.GATEWAY):
        name = record.canonical_name
        if name.startswith(prefix) and name not in reported:
            authority.remove(name, mutation_source="android.capability_report.no_longer_reported")

    return upserted


# ---------------------------------------------------------------------------
# Role derivation helper
# ---------------------------------------------------------------------------


def _derive_roles_from_supported_actions(supported_actions: List) -> List[Any]:
    """Derive :class:`~core.mesh.body_mesh_registry.DeviceRole` values from a
    list of supported action strings reported by the device.

    Mapping:
    - PERCEPTION  — actions containing any of: camera, photo, scan, mic,
                    audio, record, sensor
    - ACTION      — actions containing any of: tap, swipe, type, keyboard,
                    click, input, write, exec, shell, install
    - PRESENCE    — actions containing any of: screenshot, screen, display,
                    notify, notification, speak, tts

    A device with no matched roles defaults to ACTION to ensure every device
    has at least one role.
    """
    try:
        from core.mesh.body_mesh_registry import DeviceRole
    except ImportError:
        return []

    _PERCEPTION_KEYWORDS = frozenset({"camera", "photo", "scan", "mic", "audio", "record", "sensor"})
    _ACTION_KEYWORDS = frozenset(
        {"tap", "swipe", "type", "keyboard", "click", "input", "write", "exec", "shell", "install"}
    )
    _PRESENCE_KEYWORDS = frozenset({"screenshot", "screen", "display", "notify", "notification", "speak", "tts"})

    roles: List[Any] = []
    actions_lower = {(a.lower() if isinstance(a, str) else str(a).lower()) for a in supported_actions}

    # Single-pass over the action strings, accumulating matched role categories
    has_perception = has_action = has_presence = False
    for action in actions_lower:
        if not has_perception and any(k in action for k in _PERCEPTION_KEYWORDS):
            has_perception = True
        if not has_action and any(k in action for k in _ACTION_KEYWORDS):
            has_action = True
        if not has_presence and any(k in action for k in _PRESENCE_KEYWORDS):
            has_presence = True
        if has_perception and has_action and has_presence:
            break  # all roles found, no need to continue

    if has_perception:
        roles.append(DeviceRole.PERCEPTION)
    if has_action:
        roles.append(DeviceRole.ACTION)
    if has_presence:
        roles.append(DeviceRole.PRESENCE)

    if not roles:
        roles.append(DeviceRole.ACTION)

    return roles


async def handle_capability_report(bridge: "AndroidBridge", websocket: Any, message: Dict[str, Any]) -> Dict[str, Any]:
    """处理设备能力上报，持久化 supported_actions 并同步到 canonical capability plane。

    能力命名规则（稳定且可被 LLM tool schema 使用）：
        ``gateway__<device_id>__<action_name>``

    新字段（Round 3）
    -----------------
    ``capability_schemas`` : list[dict]
        每个元素描述一条能力的完整 schema::

            {
              "action"    : "tap",
              "params"    : { ... },      # 可选 JSON Schema
              "returns"   : { ... },      # 可选
              "version"   : "1.0",        # 可选
              "exec_mode" : "local",      # "local"|"remote"|"both"，缺省 "both"
              "tags"      : ["ui", ...]   # 可选标签
            }

    若客户端仅上报 ``supported_actions``（旧格式），则以 exec_mode="both"
    补全，保持向后兼容。
    """
    # 设备自述(core/device_self.py):带了 self_description 的,展开成下面读的这些旧字段;
    # 新旧两种都读成同一个自述对象,记进 UDM(设备卡片从那里读)
    from core.device_self import absorb  # noqa: PLC0415

    message, self_description = absorb(message)
    device_id = message.get("device_id")
    platform = message.get("platform")
    supported_actions = message.get("supported_actions", [])
    version = message.get("version")
    capability_schemas: list = message.get("capability_schemas") or []

    logger.info(
        "Capability report from %s: platform=%s, actions=%s, version=%s, schemas=%d",
        device_id,
        platform,
        supported_actions,
        version,
        len(capability_schemas),
    )

    # 根因：_devices 为 transport cache（SSOT 在 UDM）；transport handle
    # 的 supported_actions/心跳字段写入封装到 AndroidDevice.update_supported_actions()。
    #
    # 这条腿必须是**非致命**的。它写的是明确声明为「非事实来源」的 transport cache，
    # 而紧随其后的 _sync_supported_actions_to_capability_authority() 写的才是权威能力面。
    # 此前它是本函数里唯一没有 try 兜的一条腿，又恰好排在最前面 —— 于是缓存写一旦抛异常，
    # 权威写连同后面所有步骤会被一起吞掉，设备的能力就此在权威面上「不存在」，而调用方
    # 只会看到一个异常，完全看不出权威面没被写。非权威的写不该给权威的写当门槛。
    try:
        async with bridge._lock:
            if device_id in bridge._devices:
                bridge._devices[device_id].update_supported_actions(list(supported_actions))
    except Exception as cache_exc:
        logger.warning(
            "capability_report: transport cache 更新失败（非致命，权威能力面照写）: device_id=%s error=%s",
            device_id,
            cache_exc,
        )

    if device_id:
        # 设备自己声明的几件事(能回答提问、能显示消息、显示请求进度,见 core.device_declarations):
        # 中心按声明对待它,不看它是什么类型的设备。每次登记会换掉元数据,所以每次报能力都记一遍;
        # 没声明的记 False —— 不再声明的(新版 App 去掉了某项)跟着撤掉。
        try:
            from core.device_declarations import declared_in  # noqa: PLC0415
            from core.unified.device_manager import get_unified_device_manager  # noqa: PLC0415

            get_unified_device_manager().upsert_device_state(
                device_id,
                {"metadata": {**declared_in(message), "self_description": self_description}},
                source="capability_report",
            )
        except Exception as declarations_exc:  # noqa: BLE001
            logger.debug(
                "capability_report: device declarations non-fatal: device_id=%s error=%s", device_id, declarations_exc
            )
        try:
            absorb_capability_report_semantics(device_id, message)
        except Exception as semantics_exc:
            logger.debug(
                "capability_report: semantic metadata absorb non-fatal: device_id=%s error=%s",
                device_id,
                semantics_exc,
            )

    # ── 1. Sync directly to the canonical capability plane ────────────────
    if device_id:
        try:
            upserted = _sync_supported_actions_to_capability_authority(
                device_id=device_id,
                supported_actions=supported_actions,
                capability_schemas=capability_schemas,
                version=version,
                action_descriptions=message.get("action_descriptions"),
            )

            logger.info(
                "capability_report: upserted %d capabilities for device %s to canonical capability authority",
                upserted,
                device_id,
            )
        except Exception as canonical_sync_err:
            logger.warning(
                "capability_report: canonical capability sync failed: %s",
                canonical_sync_err,
            )

    # ── 2. Update BodyMeshRegistry roles based on supported_actions ───────────
    # This ensures that even if a device registered with no/partial capabilities,
    # a subsequent capability_report can update its body mesh role assignment.
    # Behaviour is idempotent: re-registration merges roles.
    _cap_roles: List[Any] = []
    if device_id:
        try:
            from core.mesh.body_mesh_registry import get_body_mesh_registry

            _cap_roles = _derive_roles_from_supported_actions(supported_actions)
            get_body_mesh_registry().register(
                device_id,
                roles=_cap_roles,
                metadata={"capability_report_trigger": True, "platform": platform},
            )
            logger.info(
                "BodyMeshRegistry: updated device_id=%s roles=%s via capability_report",
                device_id,
                [r.value for r in _cap_roles],
            )
        except Exception as _bmr_exc:
            logger.debug(
                "capability_report: BodyMeshRegistry update non-fatal: device_id=%s error=%s",
                device_id,
                _bmr_exc,
            )

    # ── 3. PR-I: notify auto-enrollment service so that MeshMembership and
    #    Formation auto-enrollment are triggered after capability is reported.
    if device_id:
        try:
            from core.mesh.mesh_auto_enrollment import notify_capability_reported

            notify_capability_reported(
                device_id,
                roles=_cap_roles,
                metadata={"capability_report_trigger": True, "platform": platform},
            )
        except Exception as _ae_exc:
            logger.debug(
                "capability_report: auto_enrollment notify non-fatal: device_id=%s error=%s",
                device_id,
                _ae_exc,
            )

    ack = MessageBuilder.capability_report_ack(
        device_id=device_id or "unknown",
        accepted=True,
        message="capability_report accepted",
    )
    if device_id:
        try:
            from core.android_network_participation import (  # noqa: PLC0415
                AndroidParticipationTransitionSignal,
                refresh_participation_state_from_runtime,
            )

            participation_state = refresh_participation_state_from_runtime(
                device_id,
                signal=AndroidParticipationTransitionSignal.capability_visibility_gained,
            )
            ack["network_participation_tier"] = participation_state.tier.value
        except Exception as participation_exc:
            logger.debug(
                "capability_report: participation refresh non-fatal: device_id=%s error=%s",
                device_id,
                participation_exc,
            )
        # 跨设备整体方案阶段 3:声明了能装桥接 Agent 的设备(新版手机、Agent 载体)报完能力,中心派一个过去
        # (后台,不挡这条连接)。没声明的(旧版 App)不派 —— 它不会回确认,派了只会每次重连都补发一遍。
        # 声明了就是能接 Agent(阶段 5:载体靠这一条在设备卡上显示 can_take_agent);每次登记会换掉
        # 元数据,所以每次报能力都记一遍。
        # 设备说自己能回答批准(「approvals」,core/approvers.py):记进登记,哪个生态、什么种类都一样认
        from core.approvers import remember as _remember_approvals  # noqa: PLC0415

        _remember_approvals(device_id, message, source="capability_report")
        try:
            from core.phone_bridge import declares_bridge_support, note_reported, schedule_dispatch  # noqa: PLC0415

            if declares_bridge_support(message):
                from core.unified.device_manager import get_unified_device_manager  # noqa: PLC0415

                get_unified_device_manager().upsert_device_state(
                    device_id, {"metadata": {"can_host_agent": True}}, source="capability_report"
                )
                schedule_dispatch(device_id)
            note_reported(device_id)
            from core.file_passing import resume  # noqa: PLC0415

            resume(device_id)
        except Exception as bridge_exc:  # noqa: BLE001
            logger.debug("capability_report: bridge dispatch non-fatal: device_id=%s error=%s", device_id, bridge_exc)
    return ack
