"""偏好表没列、但已经配好且可用的厂商 —— 路由的最后一档备选。

## 被修的问题

``TASK_ROUTING_PREFERENCES`` 只列**我们核实过的直连厂商**。于是有两类**已注册、已验过、可用**的
提供商，在智能路由里是「不存在」的：

* **用户在面板上自己加的端点**（``source_type="user"``）与 **OneAPI 聚合网关** —— 它们根本不可能
  出现在一张写死在代码里的表上。面板那一段的说明写的是「通了才让它参与选路」，实际上它们只会在
  「所有列出来的厂商都不可用」时，被「任选一个」那条兜底碰到，而且不排序、没有备选。
* **配了 Key、却没被列进某个任务类型的直连厂商**（如只配了 Groq 的人做推理任务）—— 别的厂商一旦
  失败，故障转移链里没有它。那把 Key 白填了，也没有任何报错。

和上一次「agnes / moonshot / openrouter 注册了却没进任何偏好表、从未被自动选中」是同一类漏配，
只是这次漏的是**不可能进表的那一批**。

## 规则

1. 偏好表里列出的，照旧：按偏好 + 打分（本模块不碰）。
2. 没列、但已注册且可用的，排在它们**后面**，按同一个打分（``_order_cloud_by_fit``）排序，
   作为失败转移的后几档。**永远在列出来的后面** —— 偏好表是我们核实过的，用户端点是他自己声明的。
3. **有意不自动参与选路的不进这一档**：不在任何任务偏好表里的直连厂商（智谱编码套餐 —— 订阅制、
   仅编码场景，见 ``provider_registry`` 里那段说明）。它们只在「没有别的可用」时才作最后兜底，
   与原先「任选一个可用」的语义一致。

纯函数式、不碰网络、不改路由器状态。
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Any, Dict, List, Set

from core.model_catalog import SLOT_PERCEPTION, SLOT_REASONING


def _opt_in_names() -> Set[str]:
    """不在任何任务偏好表里的直连厂商 + 从未真正注册过的本地占位 —— 它们是有意不自动参与选路的。"""
    from core.multi_llm_router import PROVIDER_REGISTRY, TASK_ROUTING_PREFERENCES

    listed = {p for names in TASK_ROUTING_PREFERENCES.values() for p in names}
    return {e["name"] for e in PROVIDER_REGISTRY if e["name"] not in listed} | {"hf_local"}


def unlisted_available(router: Any, listed: List[str], task_type: Any, complexity: float, purpose: Any) -> List[str]:
    """已注册、可用、但 ``listed`` 里没有的厂商，按打分排好。有意不自动参与的不在其中。"""
    skip = set(listed) | _opt_in_names()
    names = [n for n, p in router.providers.items() if n not in skip and p.is_available()]
    ranked = router._order_cloud_by_fit(names, task_type, complexity, purpose)
    return sorted(ranked, key=lambda n: router.providers[n].spare)  # 临时找来的备用排最后,其余次序不变


def left_out(providers: Dict[str, Any], listed: List[str]) -> List[str]:
    """登记着、但 ``listed`` 里没有的厂商，临时找来的备用排最后。有意不自动参与的不在其中。"""
    skip = set(listed) | _opt_in_names()
    return sorted((n for n in providers if n not in skip), key=lambda n: bool(getattr(providers[n], "spare", False)))


def quick_stays_here(router: Any, order: List[str], task_type: Any) -> List[str]:
    """快答（说话、旁听判断）先用本机的模型 —— 不只是 Ollama，自己起的 llama-server / OpenVINO 也算。

    偏好表里只写了 ``ollama``；双模型档的两台服务是配出来的，不在表里，会被排到所有云端后面：明明本机有模型，
    每说一句话却去问一次云端。两台都在时先用能看能听的感知位那台，推理位那台留给做事。
    """
    from core.multi_llm_router import TaskType

    if task_type is not TaskType.FAST_RESPONSE:
        return order
    here = [n for n in ("local_openai", "ollama", "reasoning_openai") if n in router.providers]
    return here + [n for n in order if n not in here]


#: 此刻是交互,不是做事:一边在做事、一边陪人说的那一句(core/side_talk.py),自己看一眼要不要开口(core/ambient_decider.py)。
#: 说话走能看能听的那台,做事的那台忙它的
talking_aside: "ContextVar[bool]" = ContextVar("galaxy_talking_aside", default=False)

#: 两台本地服务各自的位子(见 ``multi_llm_router._LOCAL_OPENAI_LANES``)
_LANES = {SLOT_PERCEPTION: "local_openai", SLOT_REASONING: "reasoning_openai"}


def _seated(router: Any, seat: str) -> str:
    """本机两个模型分工时,坐在 ``seat`` 这一位上的是哪个(``厂商:型号``);不是双模型、或那一位没起来为空。"""
    from core.model_catalog import get_tier, load_tier, model_for_role

    tier = get_tier(load_tier())
    if tier and tier.slot_for(SLOT_PERCEPTION) is not tier.slot_for(SLOT_REASONING):
        hosted = router._provider_serving(model_for_role(seat))
        if hosted is not None and router.providers[hosted[0]].is_available():
            return f"{hosted[0]}:{hosted[1]}"
    if all(n in router.providers and router.providers[n].is_available() for n in _LANES.values()):
        return f"{_LANES[seat]}:{router.providers[_LANES[seat]].default_model}"
    return ""


def is_talk(task_type: Any) -> bool:
    """这一次是交互(说话、快答、自己看一眼),不是做事。"""
    return getattr(task_type, "value", task_type) == "fast_response" or talking_aside.get()


def right_seat(router: Any, candidates: List[str], messages: List[Any], task_type: Any) -> List[str]:
    """本机有两个模型时各干各的:说话、看图、听声音归感知位,其余的活归推理位(它是纯文本的)。

    只在本地的那几个之间调次序 —— 云端排在前面的照旧在前面;那一位没起来就不动,另一个顶上。
    此前只有快答分了座,别的活按打分落到同一台上,推理位那台一次都轮不到。
    """
    from core.modality import TEXT, modalities_in
    from core.multi_llm_router import is_local_provider

    def local(candidate: str) -> bool:
        name = candidate.partition(":")[0]
        return name in router.providers and is_local_provider(name, router.providers[name])

    first = next((i for i, c in enumerate(candidates) if local(c)), None)
    if first is None:
        return candidates
    talk = is_talk(task_type) or set(modalities_in(messages)) != {TEXT}
    own = _seated(router, SLOT_PERCEPTION if talk else SLOT_REASONING)
    return candidates[:first] + [own] + [c for c in candidates[first:] if c != own] if own else candidates


def seeing_first(router: Any, candidates: List[str], messages: List[Any]) -> List[str]:
    """这批消息带着图时，把核实过看不了图的云端型号挪到后面（``厂商:型号`` 的顺序表，其余次序不变）。

    不挪的话图会在发出前被摘掉，它只能说「没看到」。排在最前的是本地模型时不动：
    用本地是用户的选择，不能因为一张图就把整段对话改发给云端。
    """
    from core.modality import IMAGE, cannot_see, modalities_in
    from core.multi_llm_router import is_local_provider

    def blind(candidate: str) -> bool:
        name, _, model = candidate.partition(":")
        return cannot_see(model, name, router.providers.get(name))

    first = candidates[0].partition(":")[0] if candidates else ""
    if first not in router.providers or is_local_provider(first, router.providers[first]):
        return candidates
    return sorted(candidates, key=blind) if IMAGE in modalities_in(messages) else candidates


def _only_words_to_say(messages: List[Any], task_type: Any) -> bool:
    """人在等着听的一句话,而且没带画面、声音(那些不因为本机慢就发出去)。"""
    from core.modality import TEXT, modalities_in

    spoken = getattr(task_type, "value", task_type) == "fast_response" and not talking_aside.get()
    return spoken and not set(modalities_in(messages)) - {TEXT}


def keeps_up(router: Any, candidates: List[str], messages: List[Any], task_type: Any) -> List[str]:
    """本机那个刚刚慢得接不上话的(``talks_slow_until``),说话时排到别家后面;过一阵再试它。"""
    if not _only_words_to_say(messages, task_type):
        return candidates

    def slow(candidate: str) -> bool:
        cfg = router.providers.get(candidate.partition(":")[0])
        return cfg is not None and time.time() < cfg.talks_slow_until

    return sorted(candidates, key=slow)


def in_order(router: Any, candidates: List[str], messages: List[Any], task_type: Any) -> List[str]:
    """没点名要哪一家时,先问谁。"""
    candidates = right_seat(router, seeing_first(router, candidates, messages), messages, task_type)
    return keeps_up(router, candidates, messages, task_type)


async def in_time(
    asked: Any, router: Any, name: str, messages: List[Any], task_type: Any, others: bool, sink: Any
) -> Any:
    """等 *name* 答完。它在本机、人在等着听、又有别家能接时,限它几秒内出第一个字。"""
    from core import llm_trouble
    from core.multi_llm_router import is_local_provider

    cfg = router.providers[name]
    if sink is None or not others or not is_local_provider(name, cfg) or not _only_words_to_say(messages, task_type):
        return await asked
    try:
        return await llm_trouble.first_word(asked, sink)
    except llm_trouble.NoWordYet:
        cfg.talks_slow_until = time.time() + llm_trouble.TALK_ELSEWHERE_S
        raise


def last_resort(router: Any, listed: List[str]) -> List[str]:
    """什么都没有时的兜底：有意不自动参与的那几家里，可用的。保持原先「任选一个可用」的语义。"""
    skip = set(listed)
    return [
        n
        for n in sorted(_opt_in_names())
        if n not in skip and n in router.providers and router.providers[n].is_available()
    ]
