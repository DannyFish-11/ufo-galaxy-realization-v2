"""
core/agent/react_loop.py
========================
统一的 ReAct 工具调用循环（native function-calling 风格）。

背景：此前 ReAct 循环在三处各写了一遍且参数不一致——
  - ``core/agent_factory.py``        单 Agent，max 8
  - ``core/agent_team.py``           团队成员，max 6
  - ``core/local_agent_runtime.py``  Manifest 本地，max 10（不同 schema/范式）

前两处是同构的 OpenAI 风格 tool-calling 循环，本模块把它们的循环主体抽成
``run_react_tool_loop()``：调用方通过回调提供「如何调 LLM」「如何派发工具」
「如何记录工具结果」「（可选）如何反思」，循环负责迭代、消息装配、环路检测、
反思回灌与终止。``local_agent_runtime`` 因 schema 不同（injected 回调 + 逐步
状态上报）不并入本函数，但与三处共享 :class:`ReactConfig` 与环路检测。

所有上限/预算/反思/环路检测均集中在 :class:`ReactConfig`，可经环境变量覆盖。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from core import change_of_mind, side_talk
from core.human_wait import time_left
from core.liminal_activity import commit_to_manifest

logger = logging.getLogger("Galaxy.Agent.ReactLoop")

#: 离这一趟的时限还剩这么久(秒;时限短的按它的 15% 算)就不再起新的一步,把话交代清楚
WRAP_UP_BEFORE_S = 45.0


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except (ValueError, TypeError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class ReactConfig:
    """ReAct 循环的集中配置（单一可调来源，环境变量可覆盖）。"""

    # 各上下文的迭代上限。操作屏幕的事每步都要「看一眼、动一下」,原先的 8 / 6 轮只够点四下
    single_agent_max_iterations: int = 20
    team_member_max_iterations: int = 12
    manifest_max_turns: int = 10

    # 答完再请模型审一遍自己。默认关:没有外部证据时模型审不出自己的错(arXiv 2310.01798),每次还要多等一整轮;
    # 有证据的核对由边说边核做(core/live_check.py,拿工具结果对)。
    reflection_enabled: bool = False
    max_reflection_rounds: int = 1

    # 环路检测：连续重复相同 tool-call 签名达到该次数即提前终止
    # （0 表示关闭）。避免模型在同一工具/参数上空转耗尽预算。连做两次一样的很常见(返回两下、再看一眼屏幕),三次才算空转
    loop_detection_window: int = 3

    @classmethod
    def from_env(cls) -> "ReactConfig":
        return cls(
            single_agent_max_iterations=_env_int("GALAXY_AGENT_MAX_ITERATIONS", 20),
            team_member_max_iterations=_env_int("GALAXY_TEAM_MAX_ITERATIONS", 12),
            manifest_max_turns=_env_int("GALAXY_MANIFEST_MAX_TURNS", 10),
            reflection_enabled=_env_bool("GALAXY_AGENT_REFLECTION", False),
            max_reflection_rounds=_env_int("GALAXY_AGENT_MAX_REFLECTION", 1),
            loop_detection_window=_env_int("GALAXY_AGENT_LOOP_WINDOW", 3),
        )


def tool_call_signature(tool_calls: List[Dict[str, Any]]) -> str:
    """为一轮 tool_calls 生成稳定签名，用于环路检测。

    采用工具名 + 原始参数串（OpenAI 风格 ``function.name`` / ``function.arguments``）。
    """
    parts: List[str] = []
    for tc in tool_calls or []:
        func = tc.get("function", {}) if isinstance(tc, dict) else {}
        parts.append(f"{func.get('name', '')}:{func.get('arguments', '')}")
    return "|".join(parts)


def is_repeating(history: List[str], window: int) -> bool:
    """最近 ``window`` 次 tool-call 签名是否全部相同（且非空）。"""
    if window <= 0 or len(history) < window:
        return False
    recent = history[-window:]
    return all(s and s == recent[0] for s in recent)


@dataclass
class ToolLoopResult:
    final_response: Any  # 最后一次 LLM 响应对象（调用方据此取 content/provider）
    iterations: int  # 实际 LLM 调用轮数
    reflection_rounds: int  # 反思触发轮数
    stop_reason: str  # "final" | "max_iterations" | "loop_detected"


async def _closing_words(messages: List[Dict[str, Any]], llm_call: Callable[..., Awaitable[Any]], why: str) -> Any:
    """没自然说完就停了:请模型凭已有的工具结果说一句做成了什么、还差什么。说不出来返回 None。"""
    from core.react_wrap_up import ask_to_wrap_up

    try:
        ask_to_wrap_up(messages, why)
        resp = await llm_call(messages)
    except Exception as exc:  # noqa: BLE001 — 收尾说不出来由调用方照实列步骤
        logger.warning("子循环收尾的那一次生成没成: %s", exc)
        return None
    said = str(getattr(resp, "content", "") or "").strip()
    return resp if said and not getattr(resp, "tool_calls", None) else None


async def run_react_tool_loop(
    *,
    messages: List[Dict[str, Any]],
    llm_call: Callable[[List[Dict[str, Any]]], Awaitable[Any]],
    dispatch_tool: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]],
    max_iterations: int,
    on_tool_result: Optional[Callable[[str, Dict[str, Any], Dict[str, Any], int], None]] = None,
    reflect: Optional[Callable[[str], Awaitable[Optional[Dict[str, Any]]]]] = None,
    max_reflection_rounds: int = 0,
    loop_detection_window: int = 2,
    tools: Optional[List[Dict[str, Any]]] = None,
    sink: Any = None,
    inbox: Optional[Callable[[bool], str]] = None,
    hears: bool = False,
) -> ToolLoopResult:
    """统一的 native function-calling ReAct 循环（供同构的两处复用）。

    Args:
        messages: 对话消息列表（原地追加 assistant/tool 轮次）。
        llm_call: ``async (messages) -> resp``；调用方在闭包内处理 tools/provider/
            model/熔断器/token 计数等差异。resp 需有 ``.tool_calls`` 与 ``.content``。
        dispatch_tool: ``async (name, args) -> dict``；调用方在闭包内处理单工具
            超时等差异；约定返回 ``{"success","result"/"error",...}``。
        on_tool_result: 可选副作用回调（记录 ToolCallRecord / 累计 token 等）。
        reflect: 可选反思回调 ``async (final_content) -> {"sufficient","critique"} | None``；
            返回 None 即放行（反思绝不阻断交付）。
        max_reflection_rounds: 反思最多触发轮数（消耗同一 max_iterations 预算）。
        loop_detection_window: 连续相同 tool-call 签名达此次数即终止（0 关闭）。
        tools: 这一轮提供给模型的工具表。给了就在派发前做规则校验(``core.tool_call_validator``:工具在不在表里、
            参数合不合 schema),不合格不派发、把原因回喂 —— 与主循环同一道校验。
        sink: 调用方把回答边生成边流给人时用的令牌流(``core.llm_stream.TokenStream``):过场话在动手前作废,
            核对线中途驳倒一句时带着更正接着说 —— 与主循环同一套。
        inbox: 一起干活的同事发来的话(``core.agent_bus.Desk.inbox``),每次调模型之前取一次放进对话;参数为真时是
            「正要交卷」,有专门对他说的话就再想一轮。
        hears: 对着人说话的那一个:做到一半他改口了当场听(``core.change_of_mind``);步数用完还没做完的,接着做
            下一趟(``core.side_talk``)。与主循环同一套。
    """
    resp: Any = None
    iteration = 0
    reflection_rounds = 0
    sig_history: List[str] = []

    why, wrap_up = "步数", min(WRAP_UP_BEFORE_S, time_left() * 0.15)
    while iteration < max_iterations:
        if hears and iteration and time_left() < wrap_up:  # 在两步之间收住,别等到点把正在做的那一步切断
            why = "时间"
            break
        note = inbox(False) if inbox is not None else ""
        if note:
            messages.append({"role": "user", "content": note})
            sig_history.append("")  # 来了新消息,同样的调用不再是空转
        if hears and change_of_mind.take_in(messages):  # 上一轮动手时他改口了
            sig_history.append("")
        resp = await llm_call(messages)
        iteration += 1
        if hears and getattr(resp, "provider", "") == "none":
            side_talk.not_finished(side_talk.MODEL_GONE)
        if hears and change_of_mind.take_in(messages):  # 它想的时候他改口了:想出来的作废,带着新的话重想
            if sink is not None and getattr(sink, "chars", 0):
                sink.reset()
            sig_history.append("")
            continue

        tool_calls = getattr(resp, "tool_calls", None)
        if not tool_calls:
            from core.live_check import full_answer, take_correction

            fix = take_correction(sink, getattr(resp, "content", "") or "")
            if fix is not None and iteration < max_iterations:
                messages.extend(fix)
                continue
            # 候选最终答案 —— 反思自检（有界；任何 None/异常都放行）
            if reflect is not None and reflection_rounds < max_reflection_rounds and iteration < max_iterations:
                content = full_answer(sink, getattr(resp, "content", "") or "")
                try:
                    verdict = await reflect(content)
                except Exception as exc:  # noqa: BLE001 — 反思失败必须放行
                    logger.debug("reflect callback failed (released): %s", exc)
                    verdict = None
                if verdict and not verdict.get("sufficient", True):
                    reflection_rounds += 1
                    if sink is not None:
                        sink.reset()  # 已经流出去的那份不作数了,重新说
                    critique = verdict.get("critique", "") or "结果可能不完整，请补全并复核后再给出最终答案。"
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"[自检] 上述回答存在不足：{critique}\n请据此修正或补全，然后给出最终结果。",
                        }
                    )
                    continue
            note = inbox(True) if inbox is not None and iteration < max_iterations else ""
            if note:
                messages.append({"role": "assistant", "content": getattr(resp, "content", "") or ""})
                messages.append({"role": "user", "content": note})
                continue
            return ToolLoopResult(resp, iteration, reflection_rounds, "final")

        if sink is not None and getattr(sink, "chars", 0):
            sink.reset()  # 动手之前的过场话(「我来查一下…」)不和最终回答拼在一起

        # 环路检测：模型在相同工具+参数上空转 → 提前终止，避免耗尽预算
        sig_history.append(tool_call_signature(tool_calls))
        if is_repeating(sig_history, loop_detection_window):
            logger.info(
                "ReAct loop-detection triggered (window=%d) — stopping early at iter=%d",
                loop_detection_window,
                iteration,
            )
            resp = await _closing_words(messages, llm_call, "一直在重复同一步") or resp
            return ToolLoopResult(resp, iteration, reflection_rounds, "loop_detected")

        # 装配 assistant(tool_calls) 轮
        assistant_msg: Dict[str, Any] = {"role": "assistant", "content": resp.content or ""}
        assistant_msg["tool_calls"] = tool_calls
        messages.append(assistant_msg)

        # 逐个执行工具
        results: List[Any] = []
        for tc in tool_calls:
            tc_func = tc.get("function", {})
            tc_name = tc_func.get("name", "")
            tc_id = tc.get("id", f"call_{tc_name}")
            import json as _json

            try:
                tc_args = _json.loads(tc_func.get("arguments", "{}"))
            except (ValueError, TypeError):
                tc_args = {}

            from core.tool_call_validator import validate_tool_call

            check = validate_tool_call(tc_name, tc_args, tools) if tools else None
            if hears and change_of_mind.changed():
                result = {"success": False, "error": "他刚改口了,这一个没有做"}
            elif check is not None and not check.valid:
                result = {"success": False, "error": check.feedback_text()}  # 不派发:错误在校验里死,不在真实世界死
            else:
                commit_to_manifest(tc_name)  # 想完了,开始动手(重复调用无害;不在一次请求里时什么都不做)
                result = await dispatch_tool(tc_name, tc_args)
            results.append(result)
            # 这一轮真实做了什么(边说边核拿它核「做好了」,core/live_check.py)—— 与主循环同一本账
            from core.live_check import note_tool_outcome

            ok = isinstance(result, dict) and result.get("success", True) is not False
            note_tool_outcome(tc_name, ok, str(result.get("error") or "") if isinstance(result, dict) else "")
            if on_tool_result is not None:
                try:
                    on_tool_result(tc_name, tc_args, result, iteration - 1)
                except Exception as exc:  # noqa: BLE001 — 记录副作用不应中断循环
                    logger.debug("on_tool_result hook failed: %s", exc)

            from core.context_trim import clip_tool_result
            from core.tool_result_text import tool_result_text

            result_str = tool_result_text(result)  # 与主循环同一个说法:结果不在 result 键里的也交得过去
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    # 技能说明是给模型照着做的,截掉半份等于没给;其余头尾各留一截(结论常在末尾)
                    "content": clip_tool_result(result_str, 24000 if tc_name.startswith("skill__") else 0),
                }
            )
        from core.tool_result_text import media_message

        messages.extend(media_message(results))

    if iteration:
        resp = (
            await _closing_words(
                messages, llm_call, "这一轮的时间快用完了" if why == "时间" else "这一轮能走的步数用完了"
            )
            or resp
        )
        if hears:
            side_talk.not_finished(f"这一趟的{why}用完了")
    return ToolLoopResult(resp, iteration, reflection_rounds, "max_iterations")
