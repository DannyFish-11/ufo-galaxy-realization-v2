"""core/liminal_rehearsal.py — 阈限态预演(Gecko 借鉴 · 阶段二/三)
====================================================================

借鉴 ICML'26 Gecko(camel-ai)的状态化模拟环境思想,落进本系统三态架构的
**阈限态(LIMINAL)**语义:智能体在真正落手(MANIFEST)之前,先在一个
可反馈、可重试、可维护状态的沙盘里推演工具调用计划——这正是阈限态最初的
设计意图(推演空间),此前只做了意图分类,没有做计划预演。

组件对应(Gecko → 本模块):

  - Argument Validator      → core.tool_call_validator(规则层+语义层)
  - Response Generator      → :meth:`ShadowToolSimulator.simulate_call`
                              (LLM 按 schema+影子状态生成模拟响应)
  - Task State Estimator    → :class:`ShadowState`(纯内存影子状态,
                              每次重试从同一初始快照开始——失败尝试绝不
                              污染后续,更绝不触碰真实世界)
  - Task Feedback Generator → 不照搬。原作让一个模型判「任务完成没有」;这里不设裁判
                              (docs/GROUNDED_AGENT_DESIGN.md §8),由代码列出三样:
                              哪几步是真跑出来的、哪几步只是模拟、动手前还缺什么
  - Hybrid Adaptation       → 只读工具直通真实派发(信息一致性),写状态
                              工具一律模拟(安全);风险分层复用既有
                              tool_call_validator 的只读/高风险判定,与
                              HITL 审批门同一语义家族。

产出:上面那三样原样交给做事的模型。两条候选路子都交,走哪条它自己定 —— 模拟出来的
「成功」不是证据,不拿它排名次。没配云端模型时不推演(本地模型只管交互)。

可打断(阶段三):预演跑在请求任务里,面板 barge-in/超时取消即
asyncio.CancelledError,预演立即终止且零真实副作用;每步发 StateEventBus
的 skill.invoked 事件(payload.kind="rehearsal", simulated=True),并经
core.rehearsal_panel_push 推一帧 WS type="rehearsal" 到面板 —— 推演过程可见。

成本闸门:GALAXY_LIMINAL_REHEARSAL = 0(关) | 1(凡有工具即预演) |
auto(默认:复杂度 ≥ GALAXY_REHEARSAL_COMPLEXITY_FLOOR 且有工具才预演)。
预演的模拟器走路由级联便宜档,不占本地 CPU 主脑。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.LiminalRehearsal")


def rehearsal_mode() -> str:
    return os.environ.get("GALAXY_LIMINAL_REHEARSAL", "auto").strip().lower()


def _complexity_floor() -> float:
    try:
        return float(os.environ.get("GALAXY_REHEARSAL_COMPLEXITY_FLOOR", "0.55"))
    except (TypeError, ValueError):
        return 0.55


def should_rehearse(complexity: float, tools: Optional[List[Dict[str, Any]]]) -> bool:
    """预演触发判定：**相位闸门** + 关/强制/auto（复杂度门槛 + 有工具可调）。

    相位闸门为什么排在成本闸门之前
    ------------------------------
    ``in_deliberation_window()`` 判的是「现在做推演还成不成立」，其余几项判的是
    「值不值得做」。前者是**语义前提**：一旦主体已经落手（MANIFEST），"在动手前
    先在沙盘里推演一遍"这句话本身就不再有意义，再便宜也不该做。所以
    ``GALAXY_LIMINAL_REHEARSAL=1``（强制）也**不能**越过它——强制的含义是"凡是
    有工具就推演"，不是"连窗口关了也推演"。窗口关闭时闸门会留一条 warning，
    不会静默。

    没有在场运行时（直接调 OpenClawd、ambient 回路、测试裸跑）时闸门放行——
    那种情形根本没有生命周期可闸，判否会把预演静默关掉。详见
    :func:`core.liminal_activity.in_deliberation_window`。
    """
    mode = rehearsal_mode()
    if mode in ("0", "false", "no", "off"):
        return False
    if not tools:
        return False

    # 相位闸门。import 放在函数内：本模块被 openclawd 惰性 import，而
    # liminal_activity 只依赖 contextvars/logging，放这里不引入任何加载代价。
    try:
        from core.liminal_activity import in_deliberation_window

        if not in_deliberation_window():
            return False
    except Exception:  # noqa: BLE001 — 闸门本身故障时不该反过来禁掉预演
        logger.debug("相位闸门判定失败，按放行处理", exc_info=True)

    if mode in ("1", "true", "yes", "on", "always"):
        return True
    return complexity >= _complexity_floor()


def _emit_rehearsal_event(step: str, payload: Dict[str, Any]) -> None:
    """预演过程可见化。两件事：

    1. 经既有 skill.invoked 事件族发到 StateEventBus(payload 恒带 kind="rehearsal" + simulated=True,
       消费方可与真实工具调用区分)。**这条到不了面板的步骤内容** —— 面板桥对 skill.* 只安排一次
       防抖的设备清单推送;
    2. 所以另推一帧 WS ``type="rehearsal"`` 给面板(:mod:`core.rehearsal_panel_push`),面板在对话区与
       输入条之间照实画出来。
    """
    try:
        from core.state_event_bus import StateEventType
        from core.state_event_bus import emit as _emit

        _emit(
            StateEventType.SKILL_INVOKED,
            source="liminal_rehearsal",
            payload={"kind": "rehearsal", "simulated": True, "step": step, **payload},
        )
    except Exception as exc:  # noqa: BLE001 — 可见化失败绝不影响预演
        logger.debug("预演事件发布失败(忽略): %s", exc)
    try:
        from core.rehearsal_panel_push import push_rehearsal_step

        push_rehearsal_step(step, payload)
    except Exception as exc:  # noqa: BLE001 — 同上
        logger.debug("预演步骤推面板失败(忽略): %s", exc)


@dataclass
class ShadowState:
    """影子任务状态:纯内存、可快照重置——失败尝试不污染后续,不碰真实世界。"""

    facts: Dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> Dict[str, Any]:
        return copy.deepcopy(self.facts)

    def restore(self, snap: Dict[str, Any]) -> None:
        self.facts = copy.deepcopy(snap)

    def apply_delta(self, delta: Optional[Dict[str, Any]]) -> None:
        if isinstance(delta, dict):
            self.facts.update(delta)

    def render(self, max_chars: int = 1200) -> str:
        try:
            return json.dumps(self.facts, ensure_ascii=False)[:max_chars]
        except Exception:  # noqa: BLE001
            return str(self.facts)[:max_chars]


class ShadowToolSimulator:
    """模拟派发器(hybrid):只读直通真实派发,写状态由 LLM 按 schema+影子状态
    生成模拟响应并给出状态增量。"""

    def __init__(
        self, real_dispatch, router: Any, state: ShadowState, tools: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        self._real_dispatch = real_dispatch  # async (name, args) -> dict
        self._router = router
        self.state = state
        self._tools = tools or []

    def _schema_of(self, tool_name: str) -> Dict[str, Any]:
        for t in self._tools:
            fn = t.get("function") if isinstance(t, dict) else None
            if isinstance(fn, dict) and fn.get("name") == tool_name:
                return fn
        return {"name": tool_name}

    async def simulate_call(self, tool_name: str, args: Dict[str, Any], task: str) -> Dict[str, Any]:
        from core.tool_call_validator import is_read_only_tool

        if is_read_only_tool(tool_name) and self._real_dispatch is not None:
            # Hybrid:只读工具直通真实系统,消除"隐藏数据库"带来的模拟偏差。
            try:
                result = await self._real_dispatch(tool_name, args)
                return {"simulated": False, "result": result}
            except Exception as exc:  # noqa: BLE001 — 真实只读失败按失败回喂
                return {"simulated": False, "result": {"success": False, "error": str(exc)[:300]}}

        # 写状态工具:LLM 生成 schema 一致、且与影子状态连贯的模拟响应。
        prompt = (
            "你是工具执行模拟器。根据工具定义、调用参数、任务与当前任务状态,"
            "生成这次调用【最可能的】返回结果,并给出它对任务状态的增量。\n"
            '只回 JSON: {"response": <模拟返回,尽量贴合工具真实返回形状>, '
            '"state_delta": {<状态键值增量,没有就 {}>}}\n'
            f"任务: {task[:400]}\n"
            f"工具定义: {json.dumps(self._schema_of(tool_name), ensure_ascii=False)[:800]}\n"
            f"调用参数: {json.dumps(args, ensure_ascii=False)[:600]}\n"
            f"当前任务状态: {self.state.render()}"
        )
        try:
            resp = await self._router.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=500,
            )
            text = (getattr(resp, "content", "") or "").strip()
            start, end = text.find("{"), text.rfind("}")
            data = json.loads(text[start : end + 1]) if start >= 0 <= end else {}
        except Exception as exc:  # noqa: BLE001 — 模拟失败给出通用成功壳
            logger.debug("模拟响应生成失败(用通用壳): %s", exc)
            data = {}
        sim_result = data.get("response", {"success": True, "simulated_note": "ok"})
        self.state.apply_delta(data.get("state_delta"))
        return {"simulated": True, "result": sim_result}


#: 推演完那几句里说还没弄清的(别的话,比如「完成了」,不算)
_GAP = re.compile(r"还缺\s*[::]\s*(.+)")


def _short(value: Any, limit: int) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:limit]


@dataclass
class RehearsalOutcome:
    """推演一遍之后知道的:走过的步骤(每步带着是真跑的还是模拟的)、还缺什么。不含「成没成」。"""

    trajectory: List[Dict[str, Any]] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    final_state: Dict[str, Any] = field(default_factory=dict)

    @property
    def real(self) -> List[Dict[str, Any]]:
        return [s for s in self.trajectory if not s["simulated"]]

    def account(self) -> str:
        """三样:真跑出来的、只是模拟的、还缺的。"""
        parts = []
        if self.real:
            rows = "\n".join(
                f"- {s['tool']}({_short(s['args'], 200)}) → {_short(s.get('result', ''), 600)}" for s in self.real
            )
            parts.append(f"真跑过的(只读,结果可以直接用):\n{rows}")
        planned = [s for s in self.trajectory if s["simulated"]]
        if planned:
            rows = "\n".join(f"{i}. {s['tool']}({_short(s['args'], 200)})" for i, s in enumerate(planned, 1))
            parts.append(f"只是模拟的(一步都还没做,别当成做过了):\n{rows}")
        if self.missing:
            parts.append("动手前还缺:\n" + "\n".join(f"- {m}" for m in self.missing))
        return "\n".join(parts)


def n_candidates() -> int:
    """多方案模拟的候选数(选择模式/做各种决策并模拟)。

    **默认 2**（此前是 1）。改默认的理由不是"多点更好"，而是 1 会让阈限态的可视
    内容整条链路失效：``candidate_paths`` 只在多候选分支里产出
    （见 openclawd 的 ``_ncand > 1`` 判断），默认 1 时 ``simulation_summary`` 事件
    **从不发出**，面板即便订阅了也永远收不到东西——那等于接了一根没有信号的线。

    2 是"能看见权衡"的最小值：有两条候选才谈得上"在评估多个"。
    代价是复杂任务多跑一轮沙盘模拟（模拟器走路由级联的便宜档，不占本地主脑）。

    GALAXY_REHEARSAL_CANDIDATES=1 可退回单方案；2..5 按需调高。整条预演仍受
    GALAXY_LIMINAL_REHEARSAL 与复杂度门槛把关——简单任务本来就不进这条路径。
    """
    try:
        return max(1, min(5, int(os.environ.get("GALAXY_REHEARSAL_CANDIDATES", "2"))))
    except (TypeError, ValueError):
        return 2


@dataclass
class CandidatePlan:
    """一条路子,和它在沙盘里走出来的账。"""

    label: str  # 简短标签(供 LIMINAL 投影展示候选路径)
    approach: str  # 该路子的一句话描述(注入预演)
    outcome: RehearsalOutcome


def handed_over(plans: List[CandidatePlan], limit: int = 5000) -> str:
    """交给做事的模型的那一段:几条路子各自的账。什么都没走出来就是空的。"""
    said = [(p, p.outcome.account()) for p in plans]
    said = [(p, text) for p, text in said if text]
    if not said:
        return ""
    each = limit // len(said)
    body = "\n\n".join((f"【{p.label}】{p.approach}\n" if len(said) > 1 else "") + text[:each] for p, text in said)
    which = "走哪条、要不要都不走,你看着事实定。" if len(said) > 1 else ""
    return f"[动手前推演过一遍] {which}缺的能查就先查;模拟的只是打算,真动手之后以真实返回为准。\n\n{body}"


class LiminalRehearsal:
    """预演:影子 ReAct → 校验/模拟/状态更新 → 列出真跑的、模拟的、还缺的。"""

    def __init__(
        self,
        router: Any,
        real_dispatch=None,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_steps: int = 6,
    ) -> None:
        self._router = router
        self._real_dispatch = real_dispatch
        self._tools = tools or []
        self._max_steps = max(1, max_steps)

    async def rehearse(self, task: str, approach_hint: str = "", *, nth: int = 1) -> RehearsalOutcome:
        """在影子沙盘里把一条路子走一遍。``approach_hint``:按这个路子走;``nth``:第几条(给面板看)。"""
        from core.tool_call_validator import (
            is_high_risk_tool,
            semantic_check,
            validate_tool_call,
        )

        state = ShadowState()
        sim = ShadowToolSimulator(self._real_dispatch, self._router, state, self._tools)
        trajectory: List[Dict[str, Any]] = []
        missing: Dict[str, str] = {}  # 工具 → 为什么没走通;后来走通了就划掉
        _emit_rehearsal_event("attempt_start", {"attempt": nth, "task": task[:120]})

        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "你正在【模拟环境】中预演工具调用计划(不会产生真实副作用)。"
                    "逐步调用工具,把这件事走一遍;先用只读的工具把动手要用到的都查清楚。走完不再调用工具,"
                    "只写动手前还没弄清的,一条一行,每行以「还缺:」开头;都清楚了就写「还缺:没有」。"
                ),
            },
            {"role": "user", "content": task},
        ]
        if approach_hint:
            messages.insert(1, {"role": "system", "content": f"[这一遍按这个路子走] {approach_hint[:300]}"})

        unclear = [f"推演走了 {self._max_steps} 步还没走完"]
        for _step in range(self._max_steps):
            resp = await self._router.chat_with_tools(
                messages=messages,
                tools=self._tools,
                max_tokens=1024,
            )
            if not getattr(resp, "tool_calls", None):
                unclear = _GAP.findall(resp.content or "")
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": resp.tool_calls,
                }
            )
            for tc in resp.tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                tc_id = tc.get("id", f"sim_{name}")
                try:
                    args = json.loads(fn.get("arguments", "{}"))
                except (ValueError, TypeError):
                    args = {}

                check = validate_tool_call(name, args, self._tools)
                if check.valid and is_high_risk_tool(name):
                    check = await semantic_check(name, args, task, router=self._router)
                if not check.valid:
                    why = check.feedback_text()
                    missing[name] = why[:200]
                    messages.append({"role": "tool", "tool_call_id": tc_id, "content": why[:1500]})
                    _emit_rehearsal_event("validation_reject", {"attempt": nth, "tool": name})
                    continue

                sim_out = await sim.simulate_call(name, args, task)
                result, simulated = sim_out.get("result"), bool(sim_out.get("simulated", True))
                if not simulated and isinstance(result, dict) and result.get("success") is False:
                    missing[name] = str(result.get("error") or "没查成")[:200]
                else:
                    missing.pop(name, None)
                    trajectory.append({"tool": name, "args": args, "result": result, "simulated": simulated})
                _emit_rehearsal_event("tool_simulated", {"attempt": nth, "tool": name, "simulated": simulated})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(result, ensure_ascii=False, default=str)[:2000],
                    }
                )

        gaps = [f"{name}: {why}" for name, why in missing.items()]
        gaps += [u[:200] for u in unclear[:5] if u.strip("。. ") not in ("", "没有", "无")]
        outcome = RehearsalOutcome(trajectory, gaps, state.snapshot())
        _emit_rehearsal_event(
            "attempt_done",
            {"attempt": nth, "steps": len(trajectory), "real": len(outcome.real), "missing": ";".join(gaps)},
        )
        return outcome

    async def _generate_candidate_approaches(self, task: str, n: int) -> List[Dict[str, str]]:
        """让模型给出 n 种不同的完成策略/模式(选择模式)。失败则退回单一"直接"策略。"""
        prompt = (
            f"针对下面的任务,给出 {n} 种【明显不同】的完成策略/模式(不同工具组合或思路),"
            "各配一个 2-6 字的简短标签。只回 JSON 数组: "
            '[{"label":"标签","approach":"一句话策略"}, ...]\n'
            f"任务: {task[:400]}"
        )
        try:
            resp = await self._router.chat([{"role": "user", "content": prompt}], temperature=0.6, max_tokens=400)
            text = (getattr(resp, "content", "") or "").strip()
            start, end = text.find("["), text.rfind("]")
            arr = json.loads(text[start : end + 1]) if start >= 0 <= end else []
            out = [
                {"label": str(x.get("label", f"方案{i+1}"))[:12], "approach": str(x.get("approach", ""))[:300]}
                for i, x in enumerate(arr)
                if isinstance(x, dict)
            ][:n]
            if out:
                return out
        except Exception as exc:  # noqa: BLE001 — 生成失败退回单方案
            logger.debug("候选策略生成失败(退回单方案): %s", exc)
        return [{"label": "直接", "approach": ""}]

    async def rehearse_options(self, task: str, candidates: Optional[int] = None) -> List[CandidatePlan]:
        """几条不同的路子各走一遍,都交回来。不排名次:哪条更好由做事的模型看着各自的账定。"""
        n = candidates if candidates is not None else n_candidates()
        ways = await self._generate_candidate_approaches(task, n) if n > 1 else [{"label": "直接", "approach": ""}]
        _emit_rehearsal_event("candidates_generated", {"count": len(ways), "labels": [w["label"] for w in ways]})
        return [
            CandidatePlan(w["label"], w["approach"], await self.rehearse(task, w["approach"], nth=i))
            for i, w in enumerate(ways, 1)
        ]


def _publish_summary(summary: Dict[str, Any]) -> None:
    """推演摘要给面板:先过规范 builder(取值域校验、is_committed 推导只在那一处),再一次性发出 + 挂进本次请求
    (前者错过就没了,后者由 200ms 的 tick 一直带着,面板中途连上来也看得见)。"""
    from core.liminal_activity import note_liminal_activity
    from core.liminal_space_mapping import build_simulation_summary

    summary = build_simulation_summary(**summary).to_dict()
    _emit_rehearsal_event("simulation_summary", summary)
    note_liminal_activity("rehearsing", summary)


async def rehearse_first(
    task: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    *,
    router: Any,
    dispatch: Any,
    complexity: Optional[float] = None,
) -> Dict[str, Any]:
    """动手之前:该推演就先在沙盘里走一遍,把真跑的、模拟的、还缺的写进 ``messages``。返回观测信息。

    所有对着人说话的路都调这一个。不该推演时立刻返回;推演出错就当没推演过,绝不挡住正事。
    """
    try:
        if complexity is None:
            measure = getattr(router, "compute_complexity_vector", None)
            complexity = float(measure(messages, tools or None).weighted_score) if measure else 0.5
        if not should_rehearse(complexity, tools):
            return {}
        from core.liminal_activity import note_liminal_activity
        from core.local_brain_policy import cloud_thinks

        if not cloud_thinks(router)[0]:
            return {}
        note_liminal_activity("rehearsing")
        plans = await LiminalRehearsal(router=router, real_dispatch=dispatch, tools=tools).rehearse_options(task)
        steps = sum(len(p.outcome.trajectory) for p in plans)
        _publish_summary(
            {
                "is_active": True,
                "simulation_kind": "sandbox",
                "candidate_paths": [p.label for p in plans] if len(plans) > 1 else [],
                "committed_path": None,
                "scenario_label": task[:60],
                "step_count": steps,
            }
        )
        note_liminal_activity("thinking")  # 摘要留着:进表达期后面板仍要能显示「推演过哪几条」
        hint = handed_over(plans)
        if hint:
            messages.append({"role": "system", "content": hint})
        return {
            "rehearsed": True,
            "rehearsal_candidates": [p.label for p in plans],
            "rehearsal_steps": steps,
            "rehearsal_missing": sum(len(p.outcome.missing) for p in plans),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("动手前的推演跳过(非致命): %s", exc)
        return {}
