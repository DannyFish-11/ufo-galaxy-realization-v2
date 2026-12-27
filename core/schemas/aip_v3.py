"""
core/schemas/aip_v3.py
=====================
PR-AIPV3-UNIFIED: Canonical AIP v3 Protocol Models

Single unified Pydantic model layer for ALL inter-device communication in Galaxy.
Based on the mature Android AIP v3 implementation (AipModels.kt) and extended
to cover NATS, Mesh, DAG, and local node invocation.

Design principles:
  - ONE model file for all device-facing messages
  - Every message carries: type, device_id, timestamp, trace_id
  - Pydantic v2 validation, JSON serialization, backward-compatible defaults
  - Used directly by NATS Bus, Mesh Engine, DAG Scheduler, CommandRouter

Usage::
    from core.schemas.aip_v3 import (
        DeviceRegisterMsg, TaskAssignMsg, TaskResultMsg,
        MeshJoinMsg, MeshResultMsg, CapabilityReportMsg,
        AIPMessage, MsgType,
    )
"""

from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ---------------------------------------------------------------------------
# MsgType enum — mirrors AipModels.kt MsgType exactly
# ---------------------------------------------------------------------------


class MsgType(str, Enum):
    """Canonical AIP v3 message type identifiers.

    Mirrors Android AipModels.kt MsgType enum exactly.
    All message types used across the unified device protocol.
    """

    # ── Device lifecycle ──
    DEVICE_REGISTER = "device_register"
    DEVICE_UNREGISTER = "device_unregister"
    HEARTBEAT = "heartbeat"
    HEARTBEAT_ACK = "heartbeat_ack"
    CAPABILITY_REPORT = "capability_report"

    # ── Task / execution ──
    TASK_SUBMIT = "task_submit"
    TASK_ASSIGN = "task_assign"
    TASK_RESULT = "task_result"
    TASK_CANCEL = "task_cancel"
    CANCEL_RESULT = "cancel_result"
    COMMAND_RESULT = "command_result"
    GOAL_EXECUTION = "goal_execution"
    GOAL_RESULT = "goal_result"
    GOAL_EXECUTION_RESULT = "goal_execution_result"
    PARALLEL_SUBTASK = "parallel_subtask"

    # ── Mesh coordination ──
    MESH_JOIN = "mesh_join"
    MESH_LEAVE = "mesh_leave"
    MESH_RESULT = "mesh_result"
    MESH_TOPOLOGY = "mesh_topology"
    COORD_SYNC = "coord_sync"

    # ── Peer / takeover ──
    PEER_ANNOUNCE = "peer_announce"
    PEER_EXCHANGE = "peer_exchange"
    TAKEOVER_REQUEST = "takeover_request"
    TAKEOVER_RESPONSE = "takeover_response"

    # ── Signals ──
    DELEGATED_EXECUTION_SIGNAL = "delegated_execution_signal"
    RECONCILIATION_SIGNAL = "reconciliation_signal"
    OPERATOR_ACTION_REQUEST = "operator_action_request"
    OPERATOR_ACTION_RESULT = "operator_action_result"

    # ── Ack / generic ──
    ACK = "ack"
    BROADCAST = "broadcast"

    # ── Extended: state events (unified from StateEventBus) ──
    STATE_EVENT = "state_event"

    # ── Extended: capability query ──
    CAPABILITY_QUERY = "capability_query"

    # ── Extended: WebRTC control ──
    WEBRTC_BIND = "webrtc_bind"
    WEBRTC_UNBIND = "webrtc_unbind"
    WEBRTC_TRANSPORT_STATE = "webrtc_transport_state"

    # ── Extended: 实时语音通话(设备 ↔ AI,像打电话一样)──
    # 音频本身走 WebRTC 媒体轨,不走这条控制通道 —— 这里只承载信令、事件与打断。
    # 分工的理由:WebSocket 建立在 TCP 上,丢一个包后面全堵,而重传回来的是过期音频;
    # 实时语音里迟到的音频没有价值。手表天线小、贴在手腕上、跟着人走,又是最容易
    # 落在弱信号下的设备,所以媒体必须走能丢包补偿、能抖动缓冲的 WebRTC。
    VOICE_CALL_START = "voice_call_start"
    VOICE_CALL_ACCEPTED = "voice_call_accepted"
    VOICE_CALL_END = "voice_call_end"
    VOICE_ICE = "voice_ice"
    VOICE_EVENT = "voice_event"
    VOICE_INTERRUPT = "voice_interrupt"

    # 智能体主动发给设备的一句话。见 galaxy_gateway/protocol/aip_v3.MessageType
    # 里同名成员的说明:它同时补上了「推送」与「上下文」两个缺口。
    AGENT_MESSAGE = "agent_message"
    DECISION_REQUEST = "decision_request"
    DECISION_WITHDRAW = "decision_withdraw"
    EXECUTION_PROPOSAL = "execution_proposal"
    EXECUTION_COMMITMENT = "execution_commitment"
    EXECUTION_COMMIT = "execution_commit"

    # 对外 A2A:中心智能体与派出去的 Agent(手机上的桥接 Agent、Linux / 云载体)之间的通话。
    # 信封在 payload 里,必达语义见 core/a2a_link.py。
    A2A = "a2a"


# ---------------------------------------------------------------------------
# Base model — every AIP v3 message extends this
# ---------------------------------------------------------------------------


class AIPMessage(BaseModel):
    """Base class for ALL AIP v3 messages.

    Every message on every transport (WebSocket, NATS, Mesh, Local)
    carries these fields so that consumers can always identify:
    - what type of message it is (type)
    - which device it concerns (device_id)
    - when it was sent (timestamp)
    - how to correlate it (trace_id, task_id, session_id)
    """

    type: MsgType = Field(..., description="AIP v3 message type discriminator")
    device_id: str = Field(default="", description="Primary device identifier")
    timestamp: int = Field(
        default_factory=lambda: int(time.time() * 1000),
        description="Unix timestamp in milliseconds",
    )
    trace_id: str = Field(default="", description="End-to-end trace identifier")
    task_id: str = Field(default="", description="Associated task identifier")
    session_id: str = Field(default="", description="Session-level identifier")
    correlation_id: str = Field(
        default_factory=lambda: f"corr_{uuid.uuid4().hex[:8]}",
        description="Message-level correlation ID for request/response pairing",
    )
    aip_version: str = Field(default="3.0", description="AIP protocol version")

    model_config = ConfigDict(populate_by_name=True, use_enum_values=True)


# ---------------------------------------------------------------------------
# Device lifecycle messages
# ---------------------------------------------------------------------------


class DeviceRegisterMsg(AIPMessage):
    """DEVICE_REGISTER — device announces itself to the system.

    Used by: Android WebSocket, NATS Worker registration, Mesh auto-enrollment
    """

    type: MsgType = Field(default=MsgType.DEVICE_REGISTER)
    device_name: str = Field(default="", description="Human-readable device name")
    device_type: str = Field(default="", description="Device type: android_phone, worker, ble, mqtt, ...")
    transport: str = Field(default="", description="Transport: websocket, nats, mesh, local, ble, mqtt, serial")
    ip_address: str = Field(default="", description="Device IP address if available")
    port: int = Field(default=0, description="Service port if applicable")
    capabilities: List[str] = Field(default_factory=list, description="Device capability list")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Additional device metadata")
    status: str = Field(default="online", description="Device status: online, offline, busy, error")


class DeviceUnregisterMsg(AIPMessage):
    """DEVICE_UNREGISTER — device leaves the system."""

    type: MsgType = Field(default=MsgType.DEVICE_UNREGISTER)
    reason: str = Field(default="", description="Unregister reason: shutdown, disconnect, error, ...")


class HeartbeatMsg(AIPMessage):
    """HEARTBEAT — periodic liveness signal from device.

    Used by: Android WebSocket heartbeat, NATS Worker heartbeat, Mesh keepalive
    """

    type: MsgType = Field(default=MsgType.HEARTBEAT)
    status: str = Field(default="online", description="Current device status")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Runtime metadata: load, memory, battery, ...")


class HeartbeatAckMsg(AIPMessage):
    """HEARTBEAT_ACK — server acknowledges device heartbeat."""

    type: MsgType = Field(default=MsgType.HEARTBEAT_ACK)
    server_timestamp: int = Field(default=0, description="Server timestamp for latency calculation")


class CapabilityReportMsg(AIPMessage):
    """CAPABILITY_REPORT — device reports its capabilities.

    Used by: Android capability_report, NATS Worker capability announcement,
    Mesh peer_exchange, local node capability declaration
    """

    type: MsgType = Field(default=MsgType.CAPABILITY_REPORT)
    capabilities: List[str] = Field(default_factory=list, description="List of supported capability/action names")
    actions: List[str] = Field(default_factory=list, description="Detailed action list with parameters")
    version: str = Field(default="1.0.0", description="Capability schema version")


class CapabilityQueryMsg(AIPMessage):
    """CAPABILITY_QUERY — query available capabilities in the system."""

    type: MsgType = Field(default=MsgType.CAPABILITY_QUERY)
    query_filter: str = Field(default="", description="Optional filter: device_type, capability_name, ...")


# ---------------------------------------------------------------------------
# Task / execution messages
# ---------------------------------------------------------------------------


class TaskAssignMsg(AIPMessage):
    """TASK_ASSIGN — assign a task to a device for execution.

    Used by: Android goal_execution, NATS task dispatch, Mesh subtask assignment,
    DAG node execution, local node invocation
    """

    type: MsgType = Field(default=MsgType.TASK_ASSIGN)
    action: str = Field(default="", description="Action/command to execute")
    params: Dict[str, Any] = Field(default_factory=dict, description="Action parameters")
    priority: str = Field(default="normal", description="Task priority: critical, high, normal, low")
    timeout_ms: int = Field(default=30000, description="Execution timeout in milliseconds")
    goal: str = Field(default="", description="Natural-language goal description")
    constraints: List[str] = Field(default_factory=list, description="Execution constraints")
    context: Dict[str, Any] = Field(default_factory=dict, description="Execution context: previous results, state, ...")
    ui_graph: Optional[Dict[str, Any]] = Field(
        default=None,
        description="结构化界面态(AG-UI): 序列化的 core.schemas.ui_element.UIGraph。"
        "执行侧优先对着结构化控件图 grounding(点名为『发送』的控件),而非像素坐标;"
        "缺失/第三方封锁时回退视觉。以 dict 携带,保持协议层自洽、可 JSON 序列化。",
    )


class TaskResultMsg(AIPMessage):
    """TASK_RESULT — device reports task execution result.

    Used by: Android goal_execution_result, NATS task result, Mesh result,
    DAG node completion, local node return
    """

    type: MsgType = Field(default=MsgType.TASK_RESULT)
    status: str = Field(default="", description="Result status: completed, failed, timeout, cancelled, partial")
    result: Any = Field(default=None, description="Execution result (any JSON-serializable value)")
    error: str = Field(default="", description="Error message if status is failed/timeout/cancelled")
    duration_ms: int = Field(default=0, description="Execution duration in milliseconds")
    partial_results: List[Dict[str, Any]] = Field(
        default_factory=list, description="Partial results from multi-step execution"
    )

    @field_validator("duration_ms", mode="before")
    @classmethod
    def _coerce_duration_ms(cls, v: Any) -> Any:
        # 多处构造点传入 (time.time()-t)*1000.0 的浮点毫秒;毫秒粒度取整即可。
        # 否则 pydantic int_from_float 校验会在结果封装处抛错并被上游 try/except
        # 静默吞掉,导致 TASK_RESULT 无法正常构造/上报。
        return int(round(v)) if isinstance(v, float) else v

    ui_graph: Optional[Dict[str, Any]] = Field(
        default=None,
        description="动作后的结构化界面态(AG-UI): 序列化的 UIGraph。与 TASK_ASSIGN 的 "
        "ui_graph 对比即可做闭环校验(点击后是否真跳到目标界面),无需再截一张图让模型比对。",
    )


class TaskCancelMsg(AIPMessage):
    """TASK_CANCEL — request cancellation of a running task."""

    type: MsgType = Field(default=MsgType.TASK_CANCEL)
    force: bool = Field(default=False, description="Force cancel even if cleanup fails")
    reason: str = Field(default="", description="Cancellation reason")


class CancelResultMsg(AIPMessage):
    """CANCEL_RESULT — device acknowledges task cancellation."""

    type: MsgType = Field(default=MsgType.CANCEL_RESULT)
    cancelled: bool = Field(default=False, description="Whether cancellation succeeded")
    cleanup_status: str = Field(default="", description="Cleanup result: clean, partial, failed")


class GoalExecutionMsg(AIPMessage):
    """GOAL_EXECUTION — high-level goal execution request (Android-specific)."""

    type: MsgType = Field(default=MsgType.GOAL_EXECUTION)
    goal: str = Field(default="", description="Natural-language goal")
    params: Dict[str, Any] = Field(default_factory=dict, description="Goal parameters")
    parallel_subtasks: List[Dict[str, Any]] = Field(default_factory=list, description="Parallel subtask definitions")
    source_device_id: str = Field(default="", description="Device that initiated the goal")


class GoalExecutionResultMsg(AIPMessage):
    """GOAL_EXECUTION_RESULT — result of a goal execution."""

    type: MsgType = Field(default=MsgType.GOAL_EXECUTION_RESULT)
    status: str = Field(default="", description="completed, failed, timeout, cancelled")
    result_summary: str = Field(default="", description="Human-readable result summary")
    result: Any = Field(default=None, description="Structured result data")
    error: str = Field(default="", description="Error message if failed")
    duration_ms: int = Field(default=0, description="Total execution duration")

    @field_validator("duration_ms", mode="before")
    @classmethod
    def _coerce_duration_ms(cls, v: Any) -> Any:
        # 见 TaskResultMsg._coerce_duration_ms:浮点毫秒取整,避免 int_from_float 校验失败。
        return int(round(v)) if isinstance(v, float) else v


# ---------------------------------------------------------------------------
# Mesh coordination messages
# ---------------------------------------------------------------------------


class MeshJoinMsg(AIPMessage):
    """MESH_JOIN — device requests to join a mesh session.

    Used by: Android mesh_join handler, Mesh auto-enrollment, NATS mesh coordination
    """

    type: MsgType = Field(default=MsgType.MESH_JOIN)
    mesh_id: str = Field(default="", description="Mesh session identifier")
    role: str = Field(default="participant", description="Role: coordinator, participant, observer")
    capabilities: List[str] = Field(default_factory=list, description="Capabilities offered to mesh")
    formation_role: str = Field(default="", description="Formation-specific role")


class MeshLeaveMsg(AIPMessage):
    """MESH_LEAVE — device leaves a mesh session."""

    type: MsgType = Field(default=MsgType.MESH_LEAVE)
    mesh_id: str = Field(default="", description="Mesh session identifier")
    reason: str = Field(default="", description="Leave reason: completed, error, timeout, disconnected")


class MeshResultMsg(AIPMessage):
    """MESH_RESULT — device reports aggregated parallel-subtask results.

    Used by: Android mesh_result handler, Mesh barrier result aggregation
    """

    type: MsgType = Field(default=MsgType.MESH_RESULT)
    mesh_id: str = Field(default="", description="Mesh session identifier")
    subtask_results: List[Dict[str, Any]] = Field(default_factory=list, description="Per-subtask results")
    aggregated_result: Any = Field(default=None, description="Aggregated result across all subtasks")
    participant_count: int = Field(default=0, description="Number of participants contributed")


class MeshTopologyMsg(AIPMessage):
    """MESH_TOPOLOGY — mesh topology query or update.

    Used by: Android mesh_topology handler, MeshCoordinator topology sync
    """

    type: MsgType = Field(default=MsgType.MESH_TOPOLOGY)
    mesh_id: str = Field(default="", description="Mesh session identifier")
    topology: Dict[str, Any] = Field(default_factory=dict, description="Topology data: peers, connections, roles")
    peer_count: int = Field(default=0, description="Number of known peers")
    request_type: str = Field(default="query", description="query | update | full_sync")


class CoordSyncMsg(AIPMessage):
    """COORD_SYNC — coordination synchronization tick between coordinator and participants.

    Used by: Mesh barrier coordination, barrier state synchronization
    """

    type: MsgType = Field(default=MsgType.COORD_SYNC)
    mesh_id: str = Field(default="", description="Mesh session identifier")
    sync_type: str = Field(default="tick", description="tick | barrier_request | barrier_release | status_query")
    barrier_status: str = Field(default="", description="waiting | released | failed | not_required")
    participant_statuses: Dict[str, str] = Field(default_factory=dict, description="device_id → status mapping")
    tick_sequence: int = Field(default=0, description="Monotonic sync tick counter")


# ---------------------------------------------------------------------------
# Peer / takeover messages
# ---------------------------------------------------------------------------


class PeerAnnounceMsg(AIPMessage):
    """PEER_ANNOUNCE — announce a new peer device joining the session."""

    type: MsgType = Field(default=MsgType.PEER_ANNOUNCE)
    peer_device_id: str = Field(default="", description="Announced peer device ID")
    peer_device_type: str = Field(default="", description="Peer device type")
    peer_capabilities: List[str] = Field(default_factory=list, description="Peer capabilities")
    mesh_id: str = Field(default="", description="Associated mesh/session")


class PeerExchangeMsg(AIPMessage):
    """PEER_EXCHANGE — capability exchange between peer devices."""

    type: MsgType = Field(default=MsgType.PEER_EXCHANGE)
    peer_device_id: str = Field(default="", description="Target peer device ID")
    offered_capabilities: List[str] = Field(default_factory=list, description="Capabilities this device offers")
    requested_capabilities: List[str] = Field(default_factory=list, description="Capabilities this device needs")


class TakeoverRequestMsg(AIPMessage):
    """TAKEOVER_REQUEST — request another device to take over execution.

    Used by: Android takeover_request, cross-device handoff
    """

    type: MsgType = Field(default=MsgType.TAKEOVER_REQUEST)
    target_device_id: str = Field(default="", description="Device being asked to take over")
    source_device_id: str = Field(default="", description="Device initiating the takeover")
    task_context: Dict[str, Any] = Field(default_factory=dict, description="Task state to transfer")
    urgency: str = Field(default="normal", description="normal, high, critical")
    constraints: List[str] = Field(default_factory=list, description="Takeover constraints")


class TakeoverResponseMsg(AIPMessage):
    """TAKEOVER_RESPONSE — device responds to a takeover request."""

    type: MsgType = Field(default=MsgType.TAKEOVER_RESPONSE)
    request_correlation_id: str = Field(default="", description="Correlation ID from the takeover request")
    accepted: bool = Field(default=False, description="Whether takeover was accepted")
    rejection_reason: str = Field(default="", description="Reason if rejected: ineligible, busy, error, ...")
    runtime_host_id: str = Field(default="", description="ID of the accepting runtime host")


# ---------------------------------------------------------------------------
# Signal messages
# ---------------------------------------------------------------------------


class DelegatedExecutionSignalMsg(AIPMessage):
    """DELEGATED_EXECUTION_SIGNAL — lifecycle signal during delegated execution.

    Signals: ACK, PROGRESS, RESULT, TIMEOUT, CANCELLED
    """

    type: MsgType = Field(default=MsgType.DELEGATED_EXECUTION_SIGNAL)
    signal_kind: str = Field(default="", description="ACK | PROGRESS | RESULT | TIMEOUT | CANCELLED")
    payload: Dict[str, Any] = Field(default_factory=dict, description="Signal-specific payload")
    progress_pct: int = Field(default=0, description="Progress percentage (0-100) for PROGRESS signals")


class ReconciliationSignalMsg(AIPMessage):
    """RECONCILIATION_SIGNAL — state reconciliation between devices.

    Used by: Android reconciliation_signal, cross-device state sync
    """

    type: MsgType = Field(default=MsgType.RECONCILIATION_SIGNAL)
    signal_kind: str = Field(
        default="",
        description="TASK_RESULT | TASK_CANCELLED | TASK_FAILED | PARTICIPANT_STATE | RUNTIME_TRUTH_SNAPSHOT",
    )
    payload: Dict[str, Any] = Field(default_factory=dict, description="Signal payload")
    source_runtime_truth: Dict[str, Any] = Field(
        default_factory=dict, description="Source device's runtime truth snapshot"
    )


# ---------------------------------------------------------------------------
# State event message (unified from StateEventBus)
# ---------------------------------------------------------------------------


class StateEventMsg(AIPMessage):
    """STATE_EVENT — unified state event for observability.

    Consolidates: phase transitions, task lifecycle, skill invocation,
    executor actions, device state, mesh updates, HITL evaluations.
    """

    type: MsgType = Field(default=MsgType.STATE_EVENT)
    event_category: str = Field(default="", description="phase | task | skill | executor | device | mesh | hitl")
    event_action: str = Field(default="", description="started | done | failed | updated | evaluated | ...")
    payload: Dict[str, Any] = Field(default_factory=dict, description="Event-specific data")


# ---------------------------------------------------------------------------
# WebRTC control messages
# ---------------------------------------------------------------------------


class WebRTCBindMsg(AIPMessage):
    """WEBRTC_BIND — bind a WebRTC session to a task/device."""

    type: MsgType = Field(default=MsgType.WEBRTC_BIND)
    webrtc_session_id: str = Field(default="", description="WebRTC session identifier")
    bind_target: str = Field(default="task", description="task | device | stream")
    offer_sdp: str = Field(default="", description="SDP offer for WebRTC negotiation")


class WebRTCUnbindMsg(AIPMessage):
    """WEBRTC_UNBIND — unbind a WebRTC session."""

    type: MsgType = Field(default=MsgType.WEBRTC_UNBIND)
    webrtc_session_id: str = Field(default="", description="WebRTC session identifier")
    reason: str = Field(default="", description="Unbind reason")


class WebRTCTransportStateMsg(AIPMessage):
    """WEBRTC_TRANSPORT_STATE — WebRTC transport state change notification."""

    type: MsgType = Field(default=MsgType.WEBRTC_TRANSPORT_STATE)
    webrtc_session_id: str = Field(default="", description="WebRTC session identifier")
    transport_state: str = Field(default="", description="connecting | connected | degraded | disconnected | failed")
    previous_state: str = Field(default="", description="Previous transport state")


# ---------------------------------------------------------------------------
# ACK / generic
# ---------------------------------------------------------------------------


class AckMsg(AIPMessage):
    """ACK — generic acknowledgement message."""

    type: MsgType = Field(default=MsgType.ACK)
    ack_for_type: str = Field(default="", description="Type of message being acknowledged")
    ack_for_correlation_id: str = Field(default="", description="Correlation ID of message being acknowledged")
    status: str = Field(default="ok", description="ok | error | retry")


# ---------------------------------------------------------------------------
# Message factory / dispatcher
# ---------------------------------------------------------------------------

# Mapping from MsgType → message class


# ---------------------------------------------------------------------------
# 实时语音通话消息(控制平面)
# ---------------------------------------------------------------------------
#
# 分工:**信令与事件走这里,音频走 WebRTC 媒体轨**。
#
# 为什么音频不走这条通道:AIP WebSocket 建立在 TCP 上。丢一个包,它后面的所有数据都
# 被堵住(队头阻塞),而重传回来的是**过期音频** —— 实时语音里迟到的音频没有价值,
# 只会把延迟越堆越高。WebRTC 走 UDP,丢了就丢了,配合抖动缓冲与丢包补偿,听感上
# 只是一瞬轻微失真。手表天线小、贴在手腕上、跟着人移动,是最容易落在弱信号下的
# 设备;而独立流量(LTE)下网络更不可控 —— 所以媒体面必须是 WebRTC。
#
# 为什么信令还走这条通道:设备已经连着它了,不必为通话再开一条连接;而且文字事件
# (转写、回复增量)本来就属于控制面,和任务、心跳共用同一条有序可靠通道最自然。


class VoiceCallStartMsg(AIPMessage):
    """VOICE_CALL_START —— 设备发起一次实时语音通话,并带上 WebRTC offer。

    发起即协商:把 SDP offer 直接放在这条消息里,省掉一次往返。设备侧的交互是
    「点一下进入通话」,那一下就应该开始建立媒体通道,而不是先问一句再开始。
    """

    type: MsgType = Field(default=MsgType.VOICE_CALL_START)
    sdp: str = Field(default="", description="设备侧生成的 WebRTC offer(SDP 文本)")
    sdp_type: str = Field(default="offer", description="SDP 类型,恒为 offer")
    sample_rate: int = Field(default=48000, description="设备侧采集采样率(Hz);WebRTC 默认 48k")
    locale: str = Field(default="", description="期望的对话语言,如 zh-CN;留空由服务端决定")


class VoiceCallAcceptedMsg(AIPMessage):
    """VOICE_CALL_ACCEPTED —— 网关接受通话,回 answer。

    ``call_id`` 是这一通电话的标识:后续的 ICE、事件、打断、挂断都带它。设备可能
    在极短时间内连点两次,没有它就分不清哪条事件属于哪一通。
    """

    type: MsgType = Field(default=MsgType.VOICE_CALL_ACCEPTED)
    call_id: str = Field(default="", description="本次通话标识,后续所有语音消息都要带")
    sdp: str = Field(default="", description="网关侧的 WebRTC answer(SDP 文本)")
    sdp_type: str = Field(default="answer", description="SDP 类型,恒为 answer")
    provider: str = Field(
        default="", description="实际接通的后端,如 openai_realtime / qwen_realtime / gemini_live / step_realtime"
    )


class VoiceIceMsg(AIPMessage):
    """VOICE_ICE —— 双向的 ICE candidate 交换。

    刻意做成独立消息而不是塞进 offer/answer:Trickle ICE 能让媒体通道在候选还在
    收集时就开始建立。等收齐再发,建连时间会明显变长 —— 用户点了「通话」却要
    干等,正是这类产品最劝退的地方。
    """

    type: MsgType = Field(default=MsgType.VOICE_ICE)
    call_id: str = Field(default="", description="所属通话")
    candidate: str = Field(default="", description="ICE candidate 字符串;空串表示候选收集结束")
    sdp_mid: str = Field(default="", description="candidate 所属的 media stream id")
    sdp_m_line_index: int = Field(default=0, description="candidate 所属的 m-line 序号")


class VoiceEventMsg(AIPMessage):
    """VOICE_EVENT —— 通话过程中的下行事件(转写、回复文字、回合边界)。

    ``event`` 直接取 :class:`core.voice_duplex_session.DuplexEventType` 的字符串值,
    **不重新命名**。中间再翻译一层就等于给自己造一份会漂的映射表 —— 上游加一个
    事件类型,这边不跟就静默丢掉,而丢掉的偏偏是新功能。
    """

    type: MsgType = Field(default=MsgType.VOICE_EVENT)
    call_id: str = Field(default="", description="所属通话")
    event: str = Field(default="", description="DuplexEventType 的值,如 partial_transcript")
    text: str = Field(default="", description="转写或回复文本(视事件类型而定)")
    error: str = Field(default="", description="event=error 时的原因")


class VoiceInterruptMsg(AIPMessage):
    """VOICE_INTERRUPT —— 用户插话,让服务端立刻停口(barge-in)。

    走控制面而不是靠服务端 VAD 自己发现:设备侧知道得更早、更准(它手里有本地
    麦克风与平台 AEC 的结果),而「被打断后还要说完半句」是双工语音里最出戏的
    一种失败。
    """

    type: MsgType = Field(default=MsgType.VOICE_INTERRUPT)
    call_id: str = Field(default="", description="所属通话")
    reason: str = Field(default="user_speech", description="打断原因:user_speech / user_tap")


class VoiceCallEndMsg(AIPMessage):
    """VOICE_CALL_END —— 挂断。双向:用户挂断,或服务端侧异常终止。

    两侧都能发起是刻意的:设备掉线时网关必须能单方面收尾,否则 provider 那头的
    会话会一直挂着计费。
    """

    type: MsgType = Field(default=MsgType.VOICE_CALL_END)
    call_id: str = Field(default="", description="所属通话")
    reason: str = Field(default="user_hangup", description="挂断原因:user_hangup / error / timeout / device_gone")


class AgentMessageMsg(AIPMessage):
    """AGENT_MESSAGE —— 智能体主动发给设备的一句话。

    为什么需要单独一类
    ==================
    协议里此前没有任何一条类型能表达「智能体想跟你说一句话」:

      · ``decision_request`` 是「请你做个决定」—— 带选项、等你选,语义是阻塞的;
      · ``voice_query`` 只有设备→网关一个方向;
      · ``event`` / ``liquid_event`` 是客户端本地 UI 事件,不是对话内容。

    手表上这个缺口同时造成两件事说不通:通知路径无东西可推(只接得住
    decision_request),会话存储无东西可存(于是手表上一条记录都没有)。

    ``conversation_id`` 是「同一套上下文」的依据
    ==========================================
    同一段对话在手机、手表、电脑上看到的应该是同一串消息。靠时间戳拼不出来 ——
    多设备各自的钟不一致,而且同一时刻可能有两段对话在进行。所以由发起方给出
    会话标识,设备按它归拢。

    ``requires_ack`` 与投递
    ======================
    默认不要求回执:绝大多数推送就是给人看一眼。要求回执时设备应在**展示给用户**
    之后回一条 ``ack``,而不是在收到字节时就回 —— 前者才是「人看到了」的证据,
    后者只证明网络通。
    """

    type: MsgType = Field(default=MsgType.AGENT_MESSAGE)
    conversation_id: str = Field(default="", description="所属会话;跨设备按它归拢同一串上下文")
    text: str = Field(default="", description="要展示给用户的正文")
    title: str = Field(default="", description="通知标题;留空由设备用默认标题")
    role: str = Field(default="assistant", description="发话方:assistant / system")
    requires_ack: bool = Field(
        default=False,
        description="是否要求设备在展示给用户后回 ack(不是收到字节就回)",
    )
    reply_expected: bool = Field(
        default=False,
        description="是否期待用户回一句;为真时设备应在通知上给出直接回复入口",
    )


class DecisionWithdrawMsg(AIPMessage):
    """DECISION_WITHDRAW —— 这条决策不用管了,收起来。

    为什么必须有
    ============
    一条 ``decision_request`` 会被**并行分叉**给所有连着的手表与手机
    (``pending_decision_registry._discover_target_devices``)。服务端处理了重复回答
    ——「first reply wins」—— 但此前**没有任何东西告诉其余设备把通知撤下来**。

    后果是用户可见的:手表上答完,手机上那条还挂着。点它服务端是 no-op,可手机本地的
    ``ReplyReceiver`` 会把通知消掉,于是用户以为"答成功了",实际什么都没发生;更糟的
    是他可能在那边给了个**不同**的答案。

    这是 SIP 分叉的 CANCEL(RFC 3261 §16.7):某一支回了 200 OK,代理立刻向其余每一支
    发 CANCEL,那些终端停止振铃。没有这一步,接起电话之后别的分机还在响。

    只带 decision_id 和 reason
    ==========================
    设备要做的只是"把这条收起来",不需要知道别人答了什么。把答案一起发出去,等于把
    一次私人决定广播给每一台设备。

    ``reason`` 是**封闭枚举**(见 ``core.interaction.decision_withdrawal.WithdrawReason``),
    不是自由文本 —— 设备要据此决定怎么呈现:"别人已经答了"静默收起,"超时了"可以留
    一条痕迹。自由文本做不到这件事,设备只能把它当字符串显示或者去猜。
    """

    type: MsgType = Field(default=MsgType.DECISION_WITHDRAW)
    decision_id: str = Field(default="", description="要收回的那次决策")
    reason: str = Field(
        default="cancelled",
        description="为什么收回:answered_elsewhere / timed_out / cancelled / superseded",
    )


class ExecutionProposalMsg(AIPMessage):
    """EXECUTION_PROPOSAL —— 动手之前先问一句:你能不能、你愿不愿意。

    **只说做什么,不说怎么做。** 怎么做是对端 Agent 自己的事 —— 它有自己的四级降级链
    (System API → UIA → 坐标 → VLM)和自己的就位自检。中心替它决定"点哪个按钮",
    就是第二份实现,而且中心手里那份界面状态是几百毫秒前的。

    这和 ``core.perception_grounding`` 的 POLICY_1 对 Android 说的是同一件事。
    """

    type: MsgType = Field(default=MsgType.EXECUTION_PROPOSAL)
    proposal_id: str = Field(default="", description="这一轮协商的标识;承诺按它认领")
    intent: str = Field(default="", description="要做的事,自然语言")
    deadline_ms: int = Field(default=0, description="期望在这个时间点之前做完(Unix 毫秒);0=不限")
    risk_level: str = Field(default="", description="动作风险分级,设备可据此自行加严")


class ExecutionCommitmentMsg(AIPMessage):
    """EXECUTION_COMMITMENT —— 设备自己判断之后的回答。

    ``valid_until_ms`` 不是可选的
    =============================
    设备说"我能做"时看到的那一屏,几秒之后可能已经不在了。这和截图节流、控件树
    复定位是同一类问题:**一个在时刻 T 成立的判断,不能无限期当成在 T+n 也成立。**

    没有有效期的承诺等于让中心去赌"从收到承诺到真正派发之间什么都没变"。过期的
    承诺一律作废重来,不赌。

    ``decline_reason`` 是封闭枚举
    =============================
    借 SIP/Q.850 的纪律:拒绝永远带一个机器可读的原因,取自封闭集合。见
    ``core.coordination_consensus.DeclineReason``。自由文本让中心只能把它当字符串
    记进日志,没法据此换策略(忙 → 换一台;不就绪 → 等一会儿再问;权限不足 → 去问人)。
    """

    type: MsgType = Field(default=MsgType.EXECUTION_COMMITMENT)
    proposal_id: str = Field(default="", description="认领哪一轮提议")
    accepted: bool = Field(default=False, description="能不能做。默认 False —— fail-closed")
    valid_until_ms: int = Field(default=0, description="这条承诺到什么时候失效(Unix 毫秒)")
    decline_reason: str = Field(default="", description="不接时的原因,封闭枚举")
    best_level: str = Field(default="", description="自报能走到哪一级(system_api/uia/gui/vlm)")


class ExecutionCommitMsg(AIPMessage):
    """EXECUTION_COMMIT —— 选定了,就是你(或者:这次不是你)。

    落选的设备**也要收到**。否则它会一直占着为这次提议留的资源,而且不知道自己
    已经出局 —— 和决策分叉不撤回是同一个形状的问题。
    """

    type: MsgType = Field(default=MsgType.EXECUTION_COMMIT)
    proposal_id: str = Field(default="", description="哪一轮提议")
    selected: bool = Field(default=False, description="这台是不是被选中的那台")
    reason: str = Field(default="", description="没选中时说明为什么")


class A2AMsg(AIPMessage):
    """A2A —— 中心智能体与派出去的 Agent 之间的一条消息(跨设备整体方案阶段 2)。

    和 ``agent_message`` 不是一回事:那条是智能体对**人**说一句话;这条是智能体对**另一个 Agent**
    说话 —— 派桥接 Agent、交接上下文、桥接对话、委派整段目标、调对方能力、交还上下文。
    ``payload`` 是一份 ``a2a/1`` 信封(``core/a2a_link.Envelope``):消息号、序号、链路身份、要不要确认。
    去重、按序交付、补发都由信封自己的字段保证,不靠这一层。
    """

    type: MsgType = Field(default=MsgType.A2A)
    payload: Dict[str, Any] = Field(default_factory=dict, description="a2a/1 信封")


_MSG_TYPE_TO_CLASS: Dict[MsgType, type] = {
    MsgType.A2A: A2AMsg,
    MsgType.AGENT_MESSAGE: AgentMessageMsg,
    MsgType.DECISION_WITHDRAW: DecisionWithdrawMsg,
    MsgType.EXECUTION_PROPOSAL: ExecutionProposalMsg,
    MsgType.EXECUTION_COMMITMENT: ExecutionCommitmentMsg,
    MsgType.EXECUTION_COMMIT: ExecutionCommitMsg,
    MsgType.VOICE_CALL_START: VoiceCallStartMsg,
    MsgType.VOICE_CALL_ACCEPTED: VoiceCallAcceptedMsg,
    MsgType.VOICE_CALL_END: VoiceCallEndMsg,
    MsgType.VOICE_ICE: VoiceIceMsg,
    MsgType.VOICE_EVENT: VoiceEventMsg,
    MsgType.VOICE_INTERRUPT: VoiceInterruptMsg,
    MsgType.DEVICE_REGISTER: DeviceRegisterMsg,
    MsgType.DEVICE_UNREGISTER: DeviceUnregisterMsg,
    MsgType.HEARTBEAT: HeartbeatMsg,
    MsgType.HEARTBEAT_ACK: HeartbeatAckMsg,
    MsgType.CAPABILITY_REPORT: CapabilityReportMsg,
    MsgType.CAPABILITY_QUERY: CapabilityQueryMsg,
    MsgType.TASK_ASSIGN: TaskAssignMsg,
    MsgType.TASK_RESULT: TaskResultMsg,
    MsgType.TASK_CANCEL: TaskCancelMsg,
    MsgType.CANCEL_RESULT: CancelResultMsg,
    MsgType.TASK_SUBMIT: TaskAssignMsg,
    MsgType.COMMAND_RESULT: TaskResultMsg,
    MsgType.PARALLEL_SUBTASK: TaskAssignMsg,
    MsgType.OPERATOR_ACTION_REQUEST: TaskAssignMsg,
    MsgType.OPERATOR_ACTION_RESULT: TaskResultMsg,
    MsgType.BROADCAST: StateEventMsg,
    MsgType.GOAL_EXECUTION: GoalExecutionMsg,
    MsgType.GOAL_RESULT: GoalExecutionResultMsg,  # alias for GOAL_EXECUTION_RESULT
    MsgType.GOAL_EXECUTION_RESULT: GoalExecutionResultMsg,
    MsgType.MESH_JOIN: MeshJoinMsg,
    MsgType.MESH_LEAVE: MeshLeaveMsg,
    MsgType.MESH_RESULT: MeshResultMsg,
    MsgType.MESH_TOPOLOGY: MeshTopologyMsg,
    MsgType.COORD_SYNC: CoordSyncMsg,
    MsgType.PEER_ANNOUNCE: PeerAnnounceMsg,
    MsgType.PEER_EXCHANGE: PeerExchangeMsg,
    MsgType.TAKEOVER_REQUEST: TakeoverRequestMsg,
    MsgType.TAKEOVER_RESPONSE: TakeoverResponseMsg,
    MsgType.DELEGATED_EXECUTION_SIGNAL: DelegatedExecutionSignalMsg,
    MsgType.RECONCILIATION_SIGNAL: ReconciliationSignalMsg,
    MsgType.STATE_EVENT: StateEventMsg,
    MsgType.WEBRTC_BIND: WebRTCBindMsg,
    MsgType.WEBRTC_UNBIND: WebRTCUnbindMsg,
    MsgType.WEBRTC_TRANSPORT_STATE: WebRTCTransportStateMsg,
    MsgType.ACK: AckMsg,
}


def parse_aip_message(data: Dict[str, Any]) -> AIPMessage:
    """Parse a raw dict into the correct AIP v3 message subclass.

    Usage::
        raw = json.loads(nats_msg)
        msg = parse_aip_message(raw)
        if msg.type == MsgType.TASK_ASSIGN:
            assert isinstance(msg, TaskAssignMsg)
            print(msg.action, msg.params)
    """
    if not isinstance(data, dict):
        raise ValueError(f"AIP v3 message must be a dict, got {type(data).__name__}")

    msg_type_str = data.get("type", "")
    # Handle string type
    try:
        msg_type = MsgType(msg_type_str) if isinstance(msg_type_str, str) else msg_type_str
    except ValueError:
        # Unknown type — parse as base AIPMessage
        return AIPMessage(**data)

    msg_class = _MSG_TYPE_TO_CLASS.get(msg_type, AIPMessage)
    return msg_class(**data)


def create_aip_message(
    msg_type: MsgType,
    device_id: str = "",
    **kwargs: Any,
) -> AIPMessage:
    """Factory: create an AIP v3 message of the given type.

    Usage::
        msg = create_aip_message(
            MsgType.TASK_ASSIGN,
            device_id="phone_01",
            action="screenshot",
            params={"quality": "high"},
            trace_id="trace_abc123",
        )
        # Returns TaskAssignMsg instance
    """
    msg_class = _MSG_TYPE_TO_CLASS.get(msg_type, AIPMessage)
    return msg_class(type=msg_type, device_id=device_id, **kwargs)
