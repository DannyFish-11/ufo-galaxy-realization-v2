"""面板 feed 用的在场切片:相位、在场强度、一致性。

面板每次刷新(WS 推送、HTTP 轮询)都要这三个值,所以这里只算这三个,不顺带聚合别的。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict

logger = logging.getLogger("Galaxy.PanelPresence")


def _live_continuum_state() -> Any:
    from core.continuum.types import ContinuumPhase, ContinuumState

    try:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        state = getattr(get_desktop_presence_runtime(), "_continuum_state", None)
        if state is not None:
            return state
        from core.cognitive.cognitive_field_engine import get_cognitive_field_engine

        engine = get_cognitive_field_engine()
        state = getattr(engine, "continuum_state", None) or getattr(engine, "_state", None)
        if isinstance(state, ContinuumState):
            return state
    except Exception as exc:  # noqa: BLE001 — 取不到活的状态就按安静处理
        logger.debug("取不到活的连续体状态,按安静处理: %s", exc)
    return ContinuumState(phase=ContinuumPhase.SILENT)


def build_presence_slice() -> Dict[str, Any]:
    """返回 ``tri_state_phase`` / ``presence_intensity`` / ``coherence``;算不出来就是安静态。"""
    slice_: Dict[str, Any] = {"tri_state_phase": "silent", "presence_intensity": 0.0, "coherence": 0.0}
    try:
        from core.projection import build_runtime_projection

        projection = build_runtime_projection(continuum_state=_live_continuum_state(), timestamp=time.time())
        phase = getattr(projection, "tri_state_phase", None)
        if phase is not None:
            slice_["tri_state_phase"] = str(getattr(phase, "value", phase))
        slice_["presence_intensity"] = float(getattr(projection, "presence_intensity", 0.0) or 0)
        slice_["coherence"] = float(getattr(projection, "coherence", 0.0) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("面板在场切片算不出来,按安静态给: %s", exc)
    return slice_
