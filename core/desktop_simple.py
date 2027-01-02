"""说着话顺手就能做的电脑操作:打开、点有名字的按钮、往框里打字、翻页。

谁用:本机的 MiniCPM-o 5.5(``core.voice_call_agent`` 的 ``screen_do``)。它只说「点保存」,点哪儿由这里在系统报的
控件清单里找(:func:`core.desktop_automation.controls_in_front`),跟云端那条循环用同一双手、同一份清单。
拿不准就不做 —— 找不到、不止一个、读不出控件(游戏、自己画界面的软件)、做了画面没反应,都照实说,由调用方交给云端。

按下去收不回来的按钮(删除、付款、发送……)先问人,云端那条循环点它们也一样(:func:`may_press`)。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, List, Optional

from core.node_action_risk import pressing
from core.schemas.ui_element import UIElementNode, UIGraph

logger = logging.getLogger("Galaxy.DesktopSimple")

OPEN, CLICK, TYPE, SCROLL = "打开", "点", "输入", "翻页"
WHAT = (OPEN, CLICK, TYPE, SCROLL)
#: 翻一次滚几格
_NOTCHES = 5
#: 名字后面带的快捷键、省略号:「保存(S)」「Save As…」「另存为(&A)... Ctrl+Shift+S」,人说的时候不会说它。
_TAIL = re.compile(r"(\(&?\w\)|…|\.{3}|\b(ctrl|alt|shift)\+\S+|\s)+$", re.IGNORECASE)


@dataclass(frozen=True)
class Done:
    ok: bool
    words: str  # 做了什么,或者为什么没做成
    refused: bool = False  # 他没点头:别再换个办法去做


async def may_press(name: str, window: str) -> str:
    """要按的是收不回来的那种按钮就先问人。返回不能按的原因;空串 = 可以按。"""
    why = pressing(name)
    if not why:
        return ""
    from core.approval_gate import request_approval

    asked = await request_approval(
        key=f"desktop:press:{name}", target=window, what=f"在「{window}」里按「{name}」({why})", risk="high"
    )
    return "" if asked.approved else f"按「{name}」要他点头,没有按:{asked.reason}"


def _plain(name: str) -> str:
    return re.sub(r"\s+", "", _TAIL.sub("", name)).lower()


def named(front: UIGraph, name: str, *, editable: bool = False) -> List[UIElementNode]:
    """他说的是哪一个:名字一样的;没有一样的,就是名字里带着它的。"""
    want = _plain(name)
    nodes = [n for n in (front.root.children if front.root else []) if not editable or n.editable]
    if not want:
        return []
    return [n for n in nodes if _plain(n.label) == want] or [n for n in nodes if want in _plain(n.label)]


def _only(found: List[UIElementNode], name: str) -> str:
    return "" if len(found) == 1 else f"叫「{name}」的有 {len(found)} 个,分不清是哪个" if found else f"没找到「{name}」"


async def do(what: str, target: str = "", text: str = "") -> Done:
    """做这一下。会先等他把话说完(他正开口就不动手)。"""
    from core.change_of_mind import Ear
    from core.computer_use_loop import computer_use_enabled
    from core.desktop_automation import controls_in_front

    target = target.strip()
    if not computer_use_enabled():
        return Done(False, "操作电脑被关掉了", refused=True)
    if what not in WHAT:
        return Done(False, f"只会{'、'.join(WHAT)}")
    if not await Ear().clear_to_act():
        return Done(False, "他改口了,没有做", refused=True)
    if what == OPEN:
        return await _hand("open", {"target": target}, f"打开了{target}") if target else Done(False, "没说打开什么")

    front = await controls_in_front()
    if what == SCROLL:
        up = target.startswith(("上", "往上", "向上")) or target.lower() == "up"
        params: dict = {"clicks": _NOTCHES if up else -_NOTCHES}
        if front is not None and front.root is not None and front.root.bounds is not None:
            params["x"], params["y"] = front.root.bounds.center()
        return await _and_look(
            "scroll", params, f"往{'上' if up else '下'}翻了", "画面没动,多半已经到头了", still_ok=True
        )
    if front is None or front.root is None:
        return Done(False, "这个窗口读不出按钮和输入框")

    window = front.root.label
    if what == CLICK:
        found = named(front, target)
        if why := _only(found, target):
            return Done(False, f"「{window}」里{why}")
        one = found[0]
        if why := await may_press(one.label, window):
            return Done(False, why, refused=True)
        on = {"ref": one.node_id, "name": one.label}
        return await _and_look("find_and_click", on, f"点了「{one.label}」", f"点了「{one.label}」,画面没有变化")

    if not text or "\n" in text:  # 换行在聊天窗口里就是发出去,在命令行里就是执行
        return Done(False, "要输入的有好几行" if text else "没说输入什么")
    boxes = [n for n in front.root.children if n.editable]
    found = named(front, target, editable=True) if target else [n for n in boxes if n.focused] or boxes
    if why := _only(found, target or "输入框"):
        return Done(False, f"「{window}」里{why}")
    into = {"ref": found[0].node_id, "name": found[0].label, "text": text}
    return await _and_look("find_and_type", into, f"输入了「{text}」", f"输入了「{text}」,画面没有变化")


async def _hand(action: str, params: dict, did: str) -> Done:
    """动手,走操作电脑的那条路(:func:`core.computer_use_loop._default_act`),跟它一样先记一笔。"""
    from core.action_journal import OUTCOME_FAILED, journaled
    from core.computer_use_loop import _default_act
    from core.desktop_automation import DESKTOP_NODE

    with journaled("desktop_simple", action, params) as entry:
        out = await _default_act(action, params, DESKTOP_NODE)
        if out.get("success"):
            return Done(True, did)
        entry.outcome, entry.error = OUTCOME_FAILED, str(out.get("error") or "")
    return Done(False, entry.error or "没做成")


async def _and_look(action: str, params: dict, did: str, nothing: str, *, still_ok: bool = False) -> Done:
    """动手前后各看一眼屏幕:画面没变就照实说。屏幕看不了(感知没开)就只说做了。"""
    from core.perception.screen_now import ScreenNow

    eyes = ScreenNow()
    before = await _see(eyes)
    done = await _hand(action, params, did)
    if not done.ok or before is None:
        return done
    await eyes.settle()
    after = await _see(eyes)
    return done if after is None or eyes.news(before, after) else Done(still_ok, nothing)


async def _see(eyes: Any) -> Optional[Any]:
    return eyes.seen if await eyes.look() else None


__all__ = ["CLICK", "Done", "OPEN", "SCROLL", "TYPE", "WHAT", "do", "may_press", "named"]
