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

from core.agent_handover import SPEAK
from core.agent_specialists import SPECIALIST_ROLE_NAMES
from core.collaboration_mode_policy import TEAM_MODES
from core.human_wait import run_within, waiting_on_team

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
                "叫几个 Agent 一起做一件事,做完拿回合成好的结论。\n"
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
                    "goal": {"type": "string", "description": "整件事要做成什么样,写到不看对话也懂"},
                    "mode": {"type": "string", "enum": list(TEAM_MODES), "description": "哪种方式"},
                    "known": {
                        "type": "string",
                        "description": "交底:已经知道的事实、用户的要求和限制、文件或链接在哪。队员看不到你查过的东西,不写他们就不知道。"
                        + SPEAK,
                    },
                    "parts": {
                        "type": "array",
                        "maxItems": MAX_PARTS,
                        "description": "只在 mode=specialized 时用:分成哪几份,互不重复。不写就由队里自己拆",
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


def in_a_team() -> bool:
    return _in_a_team.get()


def give_tools(team: Any, session_id: str) -> None:
    """各干各的一份活时手里要有工具;几个人答同一道题的队形不给:一件事会被做好几遍。"""
    from core.agent.toolbox import Toolbox
    from core.openclawd import get_openclawd

    if team.strategy.value not in ("specialized", "pipeline"):
        return
    clawd = get_openclawd()
    catalogue = [t for t in clawd._collect_tools() if (t.get("function") or {}).get("name") != TOOL]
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

    from core.agent.task_context import task_context
    from core.agent_factory import get_agent_factory
    from core.agent_team import TeamManager
    from core.openclawd import get_openclawd

    router = get_openclawd()._get_router()
    manager = TeamManager(agent_factory=get_agent_factory(router), llm_router=router)
    team = await manager.create_team(strategy=mode, task_hint=goal)
    known = str(arguments.get("known") or "").strip()
    token = _in_a_team.set(True)
    try:
        give_tools(team, session_id)
        team.parts = usable_parts(arguments.get("parts"))
        brief = f"{goal}\n\n【已经知道的】\n{known}" if known else goal
        async with waiting_on_team():
            done = await run_within(team.execute(brief, task_context(session_id=session_id)), TEAM_LIMIT_S)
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


def usable_parts(parts: Any) -> List[Dict[str, str]]:
    """主智能体分好的几份;少于两份就当没分,由队里自己拆。"""
    out = [
        {k: str(p.get(k) or "").strip() for k in ("title", "description", "role")}
        for p in (parts if isinstance(parts, list) else [])
        if isinstance(p, dict) and str(p.get("title") or "").strip() and str(p.get("description") or "").strip()
    ][:MAX_PARTS]
    return out if len(out) >= 2 else []


__all__ = ["TEAM_TOOLS", "TOOL", "dispatch_team_tool", "give_tools", "in_a_team", "usable_parts"]
