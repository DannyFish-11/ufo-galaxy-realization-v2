"""``team__work``:主智能体自己决定要不要叫几个人一起做、用哪种方式。

此前组不组队只看话里有没有「团队」「并行」这几个词:「给团队写封邮件」会叫来一队人,「多找几个人分头查」却没人来。
现在明说的照样直达(:func:`core.collaboration_mode_policy.wants_a_team`),其余交给看得懂意思、也看得见整段对话的
主智能体:它判断这件事适不适合拆,把队员该知道的写成交底,再选一种方式。真正干活的还是 :mod:`core.agent_team` 那一套。

组队不是越多越好(Kim 等,arXiv 2512.08296:能拆开各做的事 +81%,一步扣一步的事 −70%),所以什么时候**不用**也写在
工具说明里。
"""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import Any, Dict, List

from core.agent.multimodal_messages import MAX_IMAGES
from core.agent_handover import SPEAK
from core.agent_specialists import SPECIALIST_ROLE_NAMES
from core.carry_on import seen_now, words_now
from core.collaboration_mode_policy import TEAM_MODES
from core.human_wait import run_within, waiting_on_team
from core.session_memory_facade import with_earlier_pictures
from core.tool_call_validator import is_read_only_tool

logger = logging.getLogger("Galaxy.TeamTool")

TOOL = "team__work"
#: 一队人最多做多久(秒);等人点头、等设备的时间不算。
TEAM_LIMIT_S = 600.0
MAX_PARTS = 6

#: 正在队里干活的人不能再叫一队:一层就够,再套下去费用翻着倍涨。
_in_a_team: ContextVar[bool] = ContextVar("galaxy_in_a_team", default=False)

_WAYS = "\n".join(f"- {name}:{about}" for name, about in TEAM_MODES.items())

TEAM_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": TOOL,
            "description": (
                "叫几个 Agent 一起做一件事,做完拿回合成好的结论。结论里写着「还分不清」「还没弄清」的,能查的你接着查,"
                "查不到就把几种可能照实告诉他。\n"
                "用:① 用户的意思是要多个人 / 多个 Agent / 多个角度一起上,怎么说都算(「找几个人分头查」「派个小队」"
                "「让几个模型各说各的」「做完找人挑挑毛病」);② 你自己判断这件事能拆成几份互不依赖的活、每份都不小,"
                "或者对错很要紧、值得另一个人复核。\n"
                "不用:你自己几步就能做完的;一步扣一步、后面全看前面的(分开做反而更差);让几台设备同时动作的"
                "(用 devices__plan)。话里只是提到「团队」这类词、不是要叫人来做,也不用。\n"
                f"方式:\n{_WAYS}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "这是件什么事、他要的是什么,写到不看对话也懂。"
                        "他没说死的别替他定死,写成「还没弄清」",
                    },
                    "mode": {"type": "string", "enum": list(TEAM_MODES), "description": "哪种方式"},
                    "known": {
                        "type": "string",
                        "description": "交底:你查到的事实和出处、文件或链接在哪、图里看到的;还有哪些没弄清。只写用户说过的和你真查到的,没有就不写,"
                        "不要替用户编数字和要求。用户这次的原话会自动带给每个人,不用重复。" + SPEAK,
                    },
                    "screen": {
                        "type": "boolean",
                        "description": "要看着电脑屏幕此刻的画面才做得了时给 true,画面会发给每个人。用户这次和前几句发来的图会自动带上,不用管",
                    },
                    "parts": {
                        "type": "array",
                        "maxItems": MAX_PARTS,
                        "description": "特种小队分成哪几份,互不重复。写了就按特种小队做:一人一份。不写由队里自己拆",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "description": {"type": "string", "description": "这一份要做什么、交出什么"},
                                "role": {"type": "string", "enum": list(SPECIALIST_ROLE_NAMES)},
                            },
                            "required": ["title", "description"],
                        },
                    },
                },
                "required": ["goal", "mode"],
            },
        },
    }
]


#: 每个人答同一道题的方式。
_SAME_QUESTION = ("swarm", "parallel")


def in_a_team() -> bool:
    return _in_a_team.get()


def give_tools(team: Any, session_id: str) -> None:
    """各干各的一份活时手里要有工具;几个人答同一道题的队形不给:一件事会被做好几遍。"""
    from core.agent.toolbox import Toolbox
    from core.openclawd import get_openclawd

    if team.strategy.value not in ("specialized", "pipeline", "critic"):
        return
    clawd = get_openclawd()
    catalogue = [t for t in clawd._collect_tools() if (t.get("function") or {}).get("name") != TOOL]
    if team.strategy.value == "critic":  # 改稿子会来回好几轮:只给能查的,要动手的由叫队的人做,免得做两遍
        catalogue = [t for t in catalogue if is_read_only_tool(t["function"]["name"])]
    box = Toolbox(catalogue, session_id)
    team.set_tools(box.tools, dispatch_fn=box.through(clawd._dispatch_tool_call))


async def dispatch_team_tool(action: str, arguments: Dict[str, Any], *, session_id: str = "") -> Dict[str, Any]:
    if action != "work":
        return {"success": False, "error": f"没有 team__{action}"}
    goal, mode = str(arguments.get("goal") or "").strip(), str(arguments.get("mode") or "")
    if not goal:
        return {"success": False, "error": "goal 不能为空"}
    if mode not in TEAM_MODES:
        return {"success": False, "error": f"没有「{mode}」这种方式;有:{'、'.join(TEAM_MODES)}"}
    if in_a_team():
        return {"success": False, "error": "你已经在一个队里了,不能再叫一队;把自己这一份做完"}

    parts = usable_parts(arguments.get("parts"))
    if parts and mode in _SAME_QUESTION:
        mode = "specialized"  # 活已经分好了:照「每人答同一题」去做,分工就白分了

    room = MAX_IMAGES - bool(arguments.get("screen"))
    pictures = with_earlier_pictures(session_id, seen_now(), room=room)
    if arguments.get("screen"):
        pictures = with_the_screen(pictures)
        if pictures is None:
            return {"success": False, "error": "此刻拿不到电脑屏幕的画面(可能暂停了)。把你看到的写进 known 再叫"}

    from core.agent.task_context import task_context
    from core.agent_factory import get_agent_factory
    from core.agent_team import TeamManager
    from core.openclawd import get_openclawd

    router = get_openclawd()._get_router()
    manager = TeamManager(agent_factory=get_agent_factory(router), llm_router=router)
    team = await manager.create_team(strategy=mode, task_hint=goal)
    token = _in_a_team.set(True)
    try:
        give_tools(team, session_id)
        team.parts = parts
        brief = briefing(goal, str(arguments.get("known") or ""), words_now())
        async with waiting_on_team():
            done = await run_within(
                team.execute(brief, task_context(session_id=session_id), multimodal_context=pictures), TEAM_LIMIT_S
            )
    except asyncio.TimeoutError:
        return {
            "success": False,
            "error": f"这一队 {TEAM_LIMIT_S:.0f} 秒还没做完,已经叫停。把事情拆小一点,或者你自己做",
        }
    finally:
        _in_a_team.reset(token)
        manager.disband_team(team.team_id)

    people = [
        {"name": r.member.agent_name, "ok": r.success, **({"error": r.error} if r.error else {})}
        for r in done.member_results
    ]
    result = {"mode": mode, "answer": done.synthesized, "members": people, "messages": len(done.messages)}
    if not done.success:
        return {"success": False, "error": done.synthesized or "没有一个人做成", "result": result}
    return {"success": True, "result": result}


def briefing(goal: str, known: str = "", said: str = "") -> str:
    """交给全队的任务书。用户的原话由代码原样带上:主智能体转述时会漏掉要求,也会顺手编几条。"""
    out = [goal]
    if known.strip():
        out.append(f"【叫你们来的人写的交底】(没写出处的只当线索,用之前先核实)\n{known.strip()}")
    if said.strip() and said.strip() != goal:
        out.append(f"【用户的原话】(和上面对不上时以这里为准)\n{said.strip()}")
    return "\n\n".join(out)


def with_the_screen(sent: Any) -> Any:
    """用户发来的图,后面加上电脑屏幕此刻的画面。拿不到画面为 ``None``。

    屏幕不像用户自己发的图那样自动带上:一队人可能用着好几家的模型,多半的事又跟屏幕无关。
    """
    from core.perception.desktop_perception_store import get_desktop_perception_store
    from core.schemas.multimodal import MultiModalContext

    now = get_desktop_perception_store().build_multimodal_context()
    screen = [im for im in getattr(now, "images", None) or [] if im.source == "desktop_screen"]
    if not screen:
        return None
    sent = sent or MultiModalContext()
    return sent.model_copy(update={"images": [*sent.images[: MAX_IMAGES - 1], *screen]})


def usable_parts(parts: Any) -> List[Dict[str, str]]:
    """主智能体分好的几份;少于两份就当没分,由队里自己拆。"""
    out = [
        {k: str(p.get(k) or "").strip() for k in ("title", "description", "role")}
        for p in (parts if isinstance(parts, list) else [])
        if isinstance(p, dict) and str(p.get("title") or "").strip() and str(p.get("description") or "").strip()
    ][:MAX_PARTS]
    return out if len(out) >= 2 else []


__all__ = ["TEAM_TOOLS", "TOOL", "dispatch_team_tool", "give_tools", "in_a_team", "usable_parts", "with_the_screen"]
