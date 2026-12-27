"""操作电脑时灵动岛上那张卡怎么写(从 core/computer_use_loop.py 搬出来的,内容没变)。"""

from __future__ import annotations

from typing import Any, Dict

from core.island_cards import post_card

#: 岛上那一句里动作怎么说(没列的照原名写)
_ACTION_WORD = {
    "click": "点击",
    "double_click": "双击",
    "right_click": "右键",
    "type": "输入",
    "press_key": "按键",
    "hotkey": "组合键",
    "scroll": "滚动",
    "move": "移动",
    "drag": "拖动",
    "wait": "等一下",
}


def island_step(card_id: str, step: int, limit: int, last_action: str) -> None:
    """灵动岛:走到第几步(带进度)。进行中的卡不过期,岛上画「停下」。"""
    last = _ACTION_WORD.get(last_action, last_action)
    post_card(
        card_id,
        kind="computer_use",
        title="正在操作电脑",
        subtitle=f"第 {step}/{limit} 步" + (f" · 刚{last}" if last else ""),
        progress=(step - 1) / max(1, limit),
        priority="high",
        ttl_s=None,
        action="stop",
    )


def island_finished(card_id: str, result: Dict[str, Any]) -> None:
    """灵动岛:跑完了。说做完了的先写「核对中」,核对的结论(core.computer_use_verdict)接着原地换上;
    没做完的直接写没做成 —— 那本来就没说做完,不进核对。"""
    if result.get("stop_reason") == "done":
        post_card(card_id, kind="computer_use", title="做完了", subtitle="对着屏幕核对中…", progress=1.0, ttl_s=30)
        return
    post_card(
        card_id,
        kind="computer_use",
        title="没做成",
        subtitle=str(result.get("message") or result.get("stop_reason") or ""),
        body=str(result.get("message") or ""),
        tone="error",
        ttl_s=12,
    )
