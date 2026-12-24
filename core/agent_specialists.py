"""分头干(``specialized``)时有哪几种专家、各自该用哪家的哪个模型。:mod:`core.agent_team` 用它。"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, NamedTuple

logger = logging.getLogger("Galaxy.AgentTeam")


class _Specialist(NamedTuple):
    """特种部队里的一个角色：用哪个 Agent 模板、叫什么、它的活属于哪类任务（选脑按这个）。"""

    template: str
    name: str
    task_type: str


#: 拆完任务、知道每个子任务要什么之后，才按这张表**现场生成** Agent —— 角色跟着子任务走，
#: 不是先固定造好一队再去凑。
_SPECIALIST_ROLES: Dict[str, _Specialist] = {
    "analyst": _Specialist("data_analyst", "分析专家", "analysis"),
    "coder": _Specialist("code_executor", "编码专家", "coding"),
    "planner": _Specialist("planner", "规划专家", "planning"),
    "researcher": _Specialist("research", "研究专家", "reasoning"),
}

SPECIALIST_ROLE_NAMES = tuple(_SPECIALIST_ROLES)

#: 每个队员交卷时都要写清的几样。只交一句结论,综合的人看不出谁说得准,只有一个人知道的事实也就丢了
#: (HiddenBench,arXiv 2505.11556:先亮出各自独有的事实和疑点再下结论,三个模型的正确率从 4%–17% 到 73%–80%)。
HAND_OVER = (
    "交卷时写清:① 结论;② 最关键的一两条依据、从哪来的,尤其是只有你查到的;"
    "③ 有什么可能说明这个结论不对;④ 没查到、没把握的。"
)

#: LLM 没标角色（或标得不在表里）时，按路由分类出的任务类型推断。
_TASK_TYPE_TO_ROLE: Dict[str, str] = {
    "coding": "coder",
    "planning": "planner",
    "agent_control": "planner",
    "analysis": "analyst",
    "reasoning": "analyst",
}


def _rank_cloud_brains(router: Any, task_type: Any, complexity: float, limit: int = 3) -> List[Any]:
    """给 Agent 生成选脑：智能路由按"Agent 用途"打分，**优先最优的云端 API**，返回前 ``limit`` 名。

    最优在前，后面的是失败时的备选。一个云端厂商都没配时，退回在全部厂商里选一个（含本地），
    不报错；连这也选不出来（或路由器不具备这些能力）返回空列表，由调用方沿用名册。
    """
    try:
        from core.multi_llm_router import RoutingPurpose, TaskType
    except Exception as exc:  # noqa: BLE001
        logger.debug("智能路由不可用，沿用名册: %s", exc)
        return []
    try:
        tt = task_type if isinstance(task_type, TaskType) else TaskType(str(getattr(task_type, "value", task_type)))
    except ValueError:  # 分类结果不认识就按通用
        tt = TaskType.GENERAL

    try:
        if hasattr(router, "rank_brains_for_task") and hasattr(router, "cloud_provider_names"):
            cloud = router.cloud_provider_names()
            if cloud:
                ranked = router.rank_brains_for_task(
                    tt, complexity, purpose=RoutingPurpose.AGENT, only_providers=cloud, limit=limit
                )
                if ranked:
                    return ranked
        if hasattr(router, "select_brain_for_task"):
            decision = router.select_brain_for_task(tt, complexity_score=complexity, purpose=RoutingPurpose.AGENT)
            if decision.provider != "none":
                return [decision]
        decision = router.route(tt)
        return [decision] if decision.provider != "none" else []
    except Exception as exc:  # noqa: BLE001 —— 选脑失败不该拖垮整队
        logger.debug("选脑失败，沿用名册: %s", exc)
        return []
