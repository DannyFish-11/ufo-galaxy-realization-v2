"""core/multimodal/ingest_runtime.py — Runtime Shell: Native Multimodal Host Perception Bus

**Unified-Subject Architecture — Runtime Shell Ownership**
------------------------------------------------------------
This module is owned by :class:`~core.desktop_presence_runtime.DesktopPresenceRuntime`
(the outer Windows desktop runtime shell).  The runtime shell is responsible for
*continuous host perception* — sensing the ambient Windows environment (audio,
video, system signals) and making that context available to the subject core
(``OpenClawd``) when processing requests.

This is the **continuous host ingress path** — distinct from the
*request-bound* ``multimodal_context`` payload that callers attach to
individual requests and that is fused inside ``OpenClawd`` via
``MultimodalBus.ingest``.

Distinction summary::

    CONTINUOUS HOST PERCEPTION (this module — shell ownership)
        MultimodalIngressBus → PerceptionFrame stream
        → Ambient sensory context of the Windows environment
        → Available across all requests; independent of any single request

    REQUEST-BOUND MULTIMODAL CONTEXT (core/perception/multimodal_bus.py)
        MultimodalBus.ingest(multimodal_context=...) → fusion_summary
        → Per-request image/audio payloads attached by the caller
        → Fused inside OpenClawd for a single request cycle

The singleton :class:`~core.multimodal.ingress_bus.MultimodalIngressBus`
is optionally started on system boot when ``enable_multimodal_ingest``
config flag is ``True``.  Audio and video pipelines are wired in only when
the corresponding optional dependencies are present (``sounddevice``, ``cv2``).

Public API
----------
- :func:`get_ingest_bus` — return the singleton bus (may be ``None`` when
  ingest is disabled or failed to start).
- :func:`start_ingest_bus` — start the singleton bus; idempotent, safe to
  call multiple times.
- :func:`stop_ingest_bus` — stop and discard the singleton bus.

Backward-compatibility guarantee
---------------------------------
When ``enable_multimodal_ingest`` is ``False`` (the default) or when audio /
video dependencies are absent, this module degrades gracefully: no exception is
raised, no pipeline is started, and callers that check :func:`get_ingest_bus`
receive ``None``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable  # auto: missing import
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:  # 仅类型检查:MultimodalIngressBus 实际用时在函数内懒导入
    from core.multimodal.ingress_bus import MultimodalIngressBus

logger = logging.getLogger("Galaxy.MultimodalIngestRuntime")

# ---------------------------------------------------------------------------
# Canonical default path declaration
# ---------------------------------------------------------------------------

MULTIMODAL_INGEST_CANONICAL_DEFAULT_PATH: str = (
    "CANONICAL_DEFAULT_PATH::MULTIMODAL_INGEST_V1: "
    "Continuous host perception (MultimodalIngressBus) is the canonical default "
    "runtime path for ambient sensory input.  enable_multimodal_ingest defaults "
    "to True in the canonical configuration; the SAFE_DEFAULT (disabled) posture "
    "is an explicit opt-out preserved for constrained or text-only deployments, "
    "not the canonical default.  Any dispatch path that bypasses the ingest bus "
    "when it is running is classified as a compat/fallback path, not canonical."
)
"""Sentinel declaring :func:`start_ingest_bus` as the canonical default runtime path.

Prior to this PR the ambient continuous ingest path was default-off (SAFE_DEFAULT
profile, enable_multimodal_ingest=False).  This sentinel records the promotion:
continuous host perception is now the canonical default runtime path.
"""

# ---------------------------------------------------------------------------
# Module-level singleton state
# ---------------------------------------------------------------------------

_ingest_bus: Optional["MultimodalIngressBus"] = None  # type: ignore[name-defined]
_ingest_task: Optional[asyncio.Task] = None  # background task running bus.run()
_pipeline_tasks: list = []  # background tasks running pipeline.run()
_waiting: list = []  # 接好了线、还等着事件循环的管线 (pipeline, 名字)
_tick_ms: int = 200


def get_ingest_bus():
    """Return the running singleton :class:`~core.multimodal.ingress_bus.MultimodalIngressBus`.

    Returns ``None`` when the bus has not been started (i.e., when
    ``enable_multimodal_ingest`` is ``False`` or startup failed).
    """
    return _ingest_bus


def start_ingest_bus(
    *,
    runtime_session_id: Optional[str] = None,
    tick_ms: int = 200,
    goal_submitter: "Optional[Callable[[str], None]]" = None,
    source_registry: "Optional[Any]" = None,
) -> bool:
    """Start the singleton MultimodalIngressBus if not already running.

    Wires available audio/video pipelines into the bus callbacks.  Missing
    hardware drivers or optional deps are silently skipped.

    Args:
        runtime_session_id: Optional correlation ID for structured logs /
            EventBus observability.
        tick_ms: Tick interval for the ingress bus loop (default 200 ms).
        source_registry: 登记麦克风/摄像头来源的那一份;外壳在自己的构造函数里调到这里,得把自己的
            传进来 —— 不传就去取全局的外壳,那时它还没建完,会再建一个。

    可以在事件循环起来之前调:先把线接好,循环起来后再调一次才真正转起来(启动时由
    ``core/startup.py`` 调这第二次)。

    Returns:
        ``True`` when the bus exists after this call.
        ``False`` when startup was skipped due to a missing dependency or error.
    """
    global _ingest_bus, _tick_ms  # noqa: PLW0603

    # Check config flag —— import lazily to avoid circular imports at module load.
    # 默认 True：与 MULTIMODAL_INGEST_CANONICAL_DEFAULT_PATH 一致——连续宿主感知是
    # 规范默认路径；显式置 false 才走 SAFE_DEFAULT（text-only / 受限部署）opt-out。
    try:
        from core.unified_config import config as _cfg

        if not _cfg.get("enable_multimodal_ingest", True):
            logger.debug("enable_multimodal_ingest=false — skipping ingest bus startup")
            return False
    except Exception as _cfg_err:
        # 读不到配置时不再静默放弃：连续感知是规范默认，缺配置按默认开（仍会优雅降级）。
        logger.debug("unified_config unavailable (%s) — proceeding with canonical default ON", _cfg_err)

    if _ingest_bus is not None:  # 线已经接好:只差转起来(转着的话什么也不做)
        _spin_up()
        return True

    # ── Construct bus ─────────────────────────────────────────────────────
    try:
        from core.multimodal.ingress_bus import MultimodalIngressBus

        bus = MultimodalIngressBus(tick_ms=tick_ms)
    except Exception as _bus_err:
        logger.debug("MultimodalIngressBus unavailable: %s", _bus_err)
        return False

    # ── Wire audio pipeline (optional — skip if sounddevice missing) ──────
    audio_available = False
    try:
        from core.multimodal.audio_ingest import get_shared_audio_pipeline

        # 与语音循环共用同一路物理采集。这里只旁听,不开麦也不占引用:麦克风开不开跟着「语音」走,
        # 占着一份引用的话,人关了语音,麦克风还会一直开着。
        audio_pipeline = get_shared_audio_pipeline()
        audio_pipeline.add_callback(bus.update_audio)
        # 修复(误报"已启用"):构造 AudioIngestPipeline 成功只代表 Python 对象建好了,
        # 不代表 sounddevice 已装、能真正采集音频。如实取 audio_pipeline.is_available
        # (sounddevice 是否可导入),不再无条件 True 去骗健康标志。与下方 video 一致。
        audio_available = audio_pipeline.is_available
    except Exception as _audio_err:
        logger.debug("AudioIngestPipeline unavailable (non-fatal): %s", _audio_err)

    # ── Wire video pipeline (optional — skip if cv2 / camera missing) ─────
    video_available = False
    try:
        from core.multimodal.video_ingest import VideoIngestPipeline

        video_pipeline = VideoIngestPipeline()
        video_pipeline.add_callback(bus.update_video)
        _waiting.append((video_pipeline, "video"))
        # 修复(误报"已启用"):VideoIngestPipeline() 构造成功只说明 Python 对象建好了,
        # 不代表 aiortc 已装、更不代表真的连上了摄像头——这条 WebRTC ingest 管线在生产
        # 代码里目前没有任何调用方去 connect() 建立会话,永远收不到真实帧(真正在用的
        # 摄像头通路是桌面覆盖层 getUserMedia → DesktopPerceptionStore,走的是下面的
        # _start_desktop_perception_bridge,不受此标志影响)。这里如实取
        # video_pipeline.is_available(aiortc 是否可导入),不再无条件 True 去骗
        # PerceptionSourceRegistry / MULTIMODAL_INGEST_ACTIVE 说它"健康"。
        video_available = video_pipeline.is_available
    except Exception as _video_err:
        logger.debug("VideoIngestPipeline unavailable (non-fatal): %s", _video_err)

    # PR-ACTIVE-PERCEPTION: wire autonomous goal submitter (shell-owned)
    if goal_submitter is not None:
        bus._goal_submitter = goal_submitter

    _ingest_bus = bus
    _tick_ms = tick_ms
    spinning = _spin_up()

    # ── Emit observability event ──────────────────────────────────────────
    _emit_ingest_active(
        runtime_session_id=runtime_session_id,
        audio_available=audio_available,
        video_available=video_available,
    )

    # ── Register sources in the shell-owned PerceptionSourceRegistry ──────
    _register_ingest_sources(
        audio_available=audio_available,
        registry=source_registry,
    )

    logger.info(
        "MultimodalIngressBus wired — audio=%s video=%s running=%s goal_submitter=%s runtime_session_id=%s",
        audio_available,
        video_available,
        spinning,
        goal_submitter is not None,
        runtime_session_id or "n/a",
    )
    return True


def _spin_up() -> bool:
    """把接好线的感知真正转起来:取帧循环、桌面覆盖层三路、视频管线。已经在转就不动;还没有事件循环就先不转。"""
    global _ingest_task  # noqa: PLW0603
    if _ingest_bus is None:
        return False
    if _ingest_task is not None and not _ingest_task.done() and not _ingest_task.get_loop().is_closed():
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    coro = _ingest_bus.run()
    try:
        _ingest_task = loop.create_task(coro)
    except RuntimeError:  # 循环正在关
        coro.close()
        return False
    _start_desktop_perception_bridge(_ingest_bus, _tick_ms)
    for pipeline, name in _waiting:
        _schedule_pipeline(pipeline, name)
    _waiting.clear()
    return True


def begin_with_the_backend() -> Dict[str, str]:
    """后端开机时叫一次。起不来只记一笔,不拦开机。"""
    try:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        get_desktop_presence_runtime()
        return {"status": "ok" if start_ingest_bus() else "disabled"}
    except Exception as exc:
        logger.warning("持续感知启动失败(非致命): %s", exc)
        return {"status": "degraded", "error": str(exc)}


def stop_ingest_bus() -> list:
    """Stop and discard the singleton MultimodalIngressBus.

    Safe to call when the bus is not running.

    Returns:
        The list of cancelled background tasks. Async callers should await
        them (e.g. ``asyncio.gather(*tasks, return_exceptions=True)``) so the
        cancellations complete before the event loop closes.
    """
    global _ingest_bus, _ingest_task  # noqa: PLW0603

    cancelled: list = []

    if _ingest_bus is not None:
        try:
            _ingest_bus.stop()
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        _ingest_bus = None

    if _ingest_task is not None:
        try:
            _ingest_task.cancel()
            cancelled.append(_ingest_task)
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        _ingest_task = None

    for task in _pipeline_tasks:
        try:
            task.cancel()
            cancelled.append(task)
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
    _pipeline_tasks.clear()
    _waiting.clear()

    logger.debug("MultimodalIngressBus stopped")
    return cancelled


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


MICROPHONE, SHELL_MICROPHONE = "builtin:microphone", "shell:microphone"
WEBCAM, SCREEN = "builtin:webcam", "builtin:screen"


def _note_what_arrives(snap: Dict[str, Any], before: Dict[str, bool]) -> Dict[str, bool]:
    """哪几路真的在送东西,照实记进来源登记表;有一路断了或回来了,就重新选主来源。返回这一刻的情形。

    断开的那一路由采集的一方自己接(麦克风见 ``AudioIngestPipeline``,画面见 ``perception-capture.js``),
    这里只认结果。人暂停了感知不算断。
    """
    from core.desktop_presence_runtime import get_desktop_presence_runtime
    from core.multimodal.audio_ingest import get_shared_audio_pipeline

    mic = get_shared_audio_pipeline()
    now = {
        MICROPHONE: mic.delivering,
        SHELL_MICROPHONE: bool(snap.get("audio_b64")),
        WEBCAM: bool(snap.get("camera_b64")),
        SCREEN: bool(snap.get("screen_b64")),
    }
    if now == before:
        return now
    runtime = get_desktop_presence_runtime()
    registry, paused = runtime.source_registry, bool(snap.get("privacy_paused"))
    for source_id, arriving in now.items():
        if arriving == before.get(source_id, False):
            continue
        if arriving and registry.get(source_id).degradation_reasons:
            registry.mark_recovered(source_id)
        elif arriving:
            registry.mark_active(source_id)
        else:  # 麦克风被关掉(没在跑)和断了(在跑却没声音)是两回事
            broke = mic.lost if source_id == MICROPHONE else not paused
            registry.mark_inactive(source_id, "stopped delivering" if broke else None)
    if not paused:
        runtime.run_source_recovery_cycle()
    return now


async def _desktop_perception_bridge_loop(bus, period_s: float) -> None:
    """周期把【桌面覆盖层】采集的屏幕/摄像头/麦克风帧从 DesktopPerceptionStore
    推进 MultimodalIngressBus —— 让主动持续感知 bus 真正“看到屏幕、看到摄像头、听到麦克风”。

    - 屏幕/摄像头：真帧进 bus（image_b64 + 便宜的帧间变化分数，按 base64 长度变化估算、免解码）。
      摄像头此前只传空 VideoState“报个在场”，画面被丢在门外——常驻感知的世界里没有摄像头，
      而状态机与模型路由都吃这份世界；现已与屏幕同款处理。
    - 麦克风：以“在场”特征态如实反映（具体特征仍由本地 sounddevice 管道补充）。
    store 为空（未启用覆盖层感知）时各模态保持 missing，bus 自然降级，绝不抛错。
    """
    import asyncio as _asyncio

    try:
        from core.multimodal.audio_features import AudioState
        from core.multimodal.frame_gate import FrameGate
        from core.multimodal.perception_frame import ScreenState, SystemAudioState
        from core.multimodal.signal_quality import SignalQuality
        from core.multimodal.video_features import VideoState
        from core.perception.desktop_perception_store import get_desktop_perception_store
    except Exception as exc:  # noqa: BLE001
        logger.debug("desktop perception bridge deps unavailable: %s", exc)
        return
    store = get_desktop_perception_store()
    # 采集层唯一门控（感知指纹）。此前这里用 base64 长度差估变化，把"同尺寸不同
    # 内容"当成没变化；而注意力循环另有一套感知指纹门控 —— 同一份数据两套判据。
    # 现统一到 frame_gate：这里算一次，消费方读帧上的 change_score/change_seq。
    screen_gate = FrameGate()
    cam_gate = FrameGate()
    # 系统播放声走同一个门控实现:它同样需要"这一段跟上一段是不是同一份"的判断,
    # 而慢节拍消费方靠 change_seq 判断"我上次看之后换过没有"。
    sys_audio_gate = FrameGate()
    perception_epoch = getattr(store, "epoch", None)
    arriving: Dict[str, bool] = {}
    while True:
        try:
            snap = store.snapshot_media()
            arriving = _note_what_arrives(snap, arriving)
            # 隐私世代变更（暂停→恢复）后必须丢弃暂停前的指纹：否则恢复后的第一帧
            # 会与"被遮住之前"那帧做差，等于让变化量泄露被遮住期间发生了什么。
            _epoch = getattr(store, "epoch", None)
            if _epoch != perception_epoch:
                perception_epoch = _epoch
                screen_gate.reset()
                cam_gate.reset()
                # 系统播放声比画面更敏感(等于用户正在听的一切内容),同样不得跨隐私边界
                # 携带指纹 —— 否则恢复后的第一段会与被遮住之前那段做差。
                sys_audio_gate.reset()

            scr = snap.get("screen_b64")
            if scr:
                change = screen_gate.score(scr)
                bus.update_screen(
                    ScreenState(
                        image_b64=scr,
                        mime=snap.get("screen_mime", "image/jpeg"),
                        change_score=change,
                        change_seq=screen_gate.change_seq,
                        change_score_degraded=screen_gate.degraded,
                        meta=snap.get("screen_meta"),
                        has_image=True,
                    ),
                    SignalQuality.ok(),
                )
            cam = snap.get("camera_b64")
            if cam:
                # 与屏幕同款:真帧进 bus(此前只传空 VideoState 报"在场",画面被丢弃,
                # 常驻感知的世界里永远没有摄像头),变化度走同一个门控。
                cam_change = cam_gate.score(cam)
                bus.update_video(
                    VideoState(
                        image_b64=cam,
                        mime=snap.get("camera_mime", "image/jpeg"),
                        change_score=cam_change,
                        change_seq=cam_gate.change_seq,
                        change_score_degraded=cam_gate.degraded,
                        has_image=True,
                    ),
                    SignalQuality.ok(),
                )
            sys_aud = snap.get("system_audio_b64")
            if sys_aud:
                # 系统播放声必须进常驻感知:此前它只写进 store,只有【每次请求】那条
                # 注入路径看得到 —— 注意力循环/三相状态机/模态路由共同消费的"世界"里
                # 完全没有"用户此刻在听什么"这一路。与麦克风严格分槽。
                sys_change = sys_audio_gate.score(sys_aud)
                bus.update_system_audio(
                    SystemAudioState(
                        audio_b64=sys_aud,
                        mime=snap.get("system_audio_mime", "audio/webm"),
                        change_score=sys_change,
                        change_seq=sys_audio_gate.change_seq,
                        change_score_degraded=sys_audio_gate.degraded,
                        has_audio=True,
                    ),
                    SignalQuality.ok(),
                )
            if snap.get("audio_b64") and not bus.has_fresh_measured_audio():
                # 本机特征管线活着时它才是权威:此前这里无条件写一个全零 AudioState 并
                # 标成 OK,把管线刚算出的 energy / is_speaking 周期性覆盖成"安静"。
                # 人体场(core/continuum/human_field.py)正是拿这几项算注意力/疲劳/意图,
                # 于是"用户正在说话"被抹成"安静且疲劳"——凭空捏造的结论。
                # 没有管线时只能如实报"在场但未测量":features_measured=False + degraded,
                # 让下游能把「没测」和「测出来是 0」分开,而不是当成安静。
                bus.update_audio(
                    AudioState(features_measured=False),
                    SignalQuality.degraded("shell reported microphone presence; features not measured locally"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("desktop perception bridge tick error: %s", exc)
        await _asyncio.sleep(period_s)


def _start_desktop_perception_bridge(bus, tick_ms: int) -> bool:
    """把桌面感知桥接循环调度为后台任务。无运行中的事件循环时跳过（返回 False）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("No running event loop — desktop perception bridge not scheduled")
        return False
    period_s = max(0.5, tick_ms / 1000.0)
    coro = _desktop_perception_bridge_loop(bus, period_s)
    try:
        _pipeline_tasks.append(loop.create_task(coro))
        logger.debug("Scheduled desktop perception bridge (period=%.2fs)", period_s)
        return True
    except RuntimeError:
        coro.close()
        return False


def _schedule_pipeline(pipeline, name: str) -> None:
    """Schedule a pipeline's ``run()`` coroutine as a background asyncio task."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug(
            "No running event loop — %s pipeline not scheduled (will start on first loop)",
            name,
        )
        return
    coro = pipeline.run()
    try:
        _pipeline_tasks.append(loop.create_task(coro))
        logger.debug("Scheduled %s pipeline as background task", name)
    except RuntimeError:
        # Loop is shutting down — close the coroutine to avoid a leak.
        coro.close()
        logger.debug("Event loop closing — %s pipeline not scheduled", name)


def _emit_ingest_active(
    *,
    runtime_session_id: Optional[str],
    audio_available: bool,
    video_available: bool,
) -> None:
    """Emit a ``MULTIMODAL_INGEST_ACTIVE`` event on the StateEventBus."""
    active_modalities = [
        name for name, available in (("audio", audio_available), ("video", video_available)) if available
    ]
    # 麦克风采集的订阅方数量：麦克风是进程级共享的一路物理流，这个数字让运维
    # 看得见"现在有几方在听同一条流"。异常值（0 但音频可用 / 远大于预期）正是
    # 采集收口出问题的第一现场信号。
    try:
        from core.multimodal.audio_ingest import shared_audio_pipeline_refcount

        _mic_subscribers = shared_audio_pipeline_refcount()
    except Exception:  # noqa: BLE001
        _mic_subscribers = -1  # 取不到就如实标 -1，不谎报 0
    try:
        from core.state_event_bus import StateEventType
        from core.state_event_bus import emit as _seb_emit

        _seb_emit(
            StateEventType.MULTIMODAL_INGEST_ACTIVE,
            source="multimodal.ingest_runtime",
            payload={
                "audio_available": audio_available,
                "video_available": video_available,
                "modalities": active_modalities,
                "mic_subscribers": _mic_subscribers,
            },
            runtime_session_id=runtime_session_id or "",
        )
    except Exception as _seb_err:
        logger.debug("StateEventBus emit failed (non-fatal): %s", _seb_err)


def _register_ingest_sources(
    *,
    audio_available: bool,
    registry: Any = None,
) -> None:
    """PR-17: Register microphone and local camera sources in the shell registry.

    Called from :func:`start_ingest_bus` after the bus starts so that the
    ``PerceptionSourceRegistry`` owned by ``DesktopPresenceRuntime`` reflects
    the sources that are actually wired into the ingress pipeline.

    Degrades silently: if the runtime singleton or the registry are unavailable
    (e.g. during unit tests that do not instantiate the runtime shell) this
    helper is a no-op.
    """
    try:
        if registry is None:
            from core.desktop_presence_runtime import get_desktop_presence_runtime

            registry = get_desktop_presence_runtime().source_registry

        from core.multimodal.perception_source_registry import (
            PerceptionSourceType,
            SourceHealthStatus,
            SourceModality,
        )

        # 登记时都还没有东西进来:在不在收,由 _note_what_arrives 按真的收到的说
        mic, screen, webcam = PerceptionSourceType.MICROPHONE, PerceptionSourceType.SCREEN, PerceptionSourceType.WEBCAM
        sound, picture = SourceModality.AUDIO, SourceModality.VIDEO
        for source_id, kind, modality, name, priority in (
            (MICROPHONE, mic, sound, "System Microphone", 10),
            (SHELL_MICROPHONE, mic, sound, "Microphone (desktop shell)", 20),
            (WEBCAM, webcam, picture, "Local Webcam", 10),
            (SCREEN, screen, picture, "Screen", 20),
        ):
            registry.register(
                source_type=kind,
                modality=modality,
                source_id=source_id,
                display_name=name,
                transport="local",
                priority=priority,
                health=SourceHealthStatus.UNKNOWN,
            )
        if not audio_available:
            registry.mark_unavailable(MICROPHONE, "sounddevice library unavailable or no microphone hardware")
    except Exception as _err:
        logger.debug("_register_ingest_sources: skipped (non-fatal): %s", _err)
