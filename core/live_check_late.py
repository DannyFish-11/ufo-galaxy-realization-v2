"""core/live_check_late.py —— 边说边核的慢的一级：对着这一轮查到的原文、再不行联网搜到的原文核；核完给那条回答挂晚到的勘误。

设计见 ``docs/GROUNDED_AGENT_DESIGN.md`` §3.3（「这一轮已经结束」那一行）、§4（猜想）、§8（不设裁判）。
快的两级（这一轮做没做成、设备在不在线）在 :mod:`core.live_check`，赶在说出口之前；这里的要秒级，只能事后改。

**时机**：一轮已经结束（回答交出去了、写进会话了）之后，在后台做 —— 不挡这一轮，也不进这一轮的上下文
（后台任务用一个空的上下文起：核的字不会流进人的对话，也不记进这一轮的账）。

**核什么**（规则，不调模型；每轮最多 :data:`MAX_LATE_CHECKS` 句）：

* 标了「猜」的句子（我猜 / 可能 / 也许 / 估计 / 大概……）：核完补一句跟进，并记进猜想账本（:mod:`core.conjecture_ledger`）；
* 说「现在 / 最新 / 今年……」又带着数字的句子：时效性资讯，模型的知识有截止，最容易错在这里。

**拿什么核**：先看这一轮工具返回的原文（查到过的没必要再出门）；里面没有的才联网搜（:mod:`core.web_search`，不用任何钥匙）。
说的是他自己的事（你、我、家里、邮箱、文件路径……）不发到外面去搜。

**怎么核**：不找别的模型来裁决。一次一句，和原文摆在一起，由做事的模型说是哪一条、支持还是冲突
（:func:`core.grounds.against`）；指不出是哪一条、改出来的数在那一条里没有 → 当没核（查不到不等于说错了）。
所以只有一家云端也核得了。没配云端时不核（本地模型只管交互）。

**结论**：对不上 → 会话里那条回答的文字改掉（原句后跟「（更正：…）」）、面板收一帧 WS ``revise`` 原地划掉、
岛上一张「刚才的回答有一处更正」；猜想对上了 → 同样挂上「已核实」；没提到 → 什么都不改（猜想在账上还是「猜」）。

只核人发起的回合（自发注意力、心跳、主动感知不核）。现在能做到哪一级、缺什么：:func:`status`
（``GET /api/v1/agent/live-check``）。语音不补念晚到的勘误（所有者的决定：
口头只当场更正）；别的设备发起的回合，勘误只落会话，那台设备下次拉历史时看到。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import time
from typing import Any, Dict, List, Sequence, Set, Tuple

from core.grounds import Point, against
from core.live_check import REFUTED, SUPPORTED, UNVERIFIED, Revision, corrected_text, split_sentences

logger = logging.getLogger("Galaxy.LiveCheckLate")

#: 一轮最多事后核几句（每句最多一次搜索）
MAX_LATE_CHECKS = 2
SEARCH_TIMEOUT_S = 20.0
COMPARE_TIMEOUT_S = 60.0
#: 每句看几条搜索结果
EVIDENCE_ITEMS = 5
#: 不核的来源（与 core.presence_line.BACKGROUND_SOURCES 同一份意思：不是人在问）
_NOT_A_PERSON = frozenset({"ambient", "active_perception"})

_GUESS = re.compile(r"(我猜|猜测|我估计|估计|可能|也许|或许|大概|应该是|说不定)")
#: 给人的建议（「你可能需要……」）不是对事实的猜
_ADVICE = re.compile(r"(你|您)(可能|也许|或许|大概)?(需要|要|得|可以|想)")
_CURRENT = re.compile(
    r"(最新|现在|目前|当前|如今|今天|今年|本周|这周|本月|最近|刚刚|新发布|发布了|上市|价格|股价|汇率|比分|排名)"
)
_HAS_NUMBER = re.compile(r"\d")
#: 说的是他自己的事:不拿去问外面的搜索引擎
_PRIVATE = re.compile(r"[你您我咱]|家里|@|\d{7,}|[A-Za-z]:\\|(?<![\w:/])/\w+/")

_BACKGROUND: Set["asyncio.Task[Any]"] = set()


def late_kinds(sentence: str) -> Tuple[str, ...]:
    """这句话要不要事后去核、按什么核。空元组 = 不核。"""
    s = sentence.strip()
    if len(s) < 6 or s.endswith(("？", "?")):
        return ()
    if _GUESS.search(s) and not _ADVICE.search(s):
        return ("conjecture",)
    if _CURRENT.search(s) and _HAS_NUMBER.search(s):
        return ("current_fact",)
    return ()


def _router() -> Any:
    from core.multi_llm_router import get_llm_router

    return get_llm_router()


def ready() -> Tuple[bool, str]:
    """现在核得了吗、为什么核不了。"""
    from core.local_brain_policy import cloud_thinks

    try:
        return cloud_thinks(_router())
    except Exception as exc:  # noqa: BLE001
        return False, f"模型路由没起来: {exc}"


def may_search(sentence: str) -> bool:
    """这句话能不能拿去外面搜:说的是他自己的事就不。"""
    return not _PRIVATE.search(_GUESS.sub("", sentence))


async def _search(query: str) -> List[Dict[str, str]]:
    from core.web_search import search

    return await asyncio.wait_for(
        asyncio.to_thread(search, query.strip(" 。！!?？")[:200], EVIDENCE_ITEMS), SEARCH_TIMEOUT_S
    )


async def _ask(system: str, content: str) -> str:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    resp = await asyncio.wait_for(
        _router().chat(messages, temperature=0.0, max_tokens=400, task_type="reasoning"), COMPARE_TIMEOUT_S
    )
    return str(getattr(resp, "content", "") or "")


async def _settle(sentence: str, found: Sequence[Tuple[str, str]]) -> Tuple[Point, str]:
    """(原文怎么说, 出处)。先对这一轮查到的,里面没提到才联网搜。没着落两样都是空的。"""
    words = _GUESS.sub("", sentence).strip(" ，,")
    point, where = await against(_ask, words, [(f"turn:{name}", text) for name, text in found[-8:]])
    if where or not may_search(sentence):
        return point, where
    hits = await _search(words)
    return await against(
        _ask,
        words,
        [
            (f"web:{h['url']}", "\n".join(h[k] for k in ("title", "description", "published") if h.get(k)))
            for h in hits
            if h.get("url")
        ],
    )


def candidates(text: str, already: Sequence[str] = ()) -> List[Tuple[int, str, str]]:
    """(句子编号, 句子, 按什么核):快的两级已经核过的句子不再核;猜想排在前面。"""
    sentences, tail = split_sentences(text)
    done = {a.strip() for a in already}
    out = []
    for seg, s in enumerate(sentences + ([tail] if tail.strip() else [])):
        kinds = late_kinds(s)
        if kinds and s.strip() not in done:
            out.append((seg, s, kinds[0]))
    out.sort(key=lambda c: c[2] != "conjecture")
    return out[:MAX_LATE_CHECKS]


def _paragraph(text: str, sentence: str) -> str:
    return next((p for p in text.split("\n") if sentence.strip() in p), sentence)


async def check_turn(
    text: str, *, session_id: str = "", found: Sequence[Tuple[str, str]] = (), already: Sequence[str] = ()
) -> List[Revision]:
    """核一轮回答里该事后核的句子,返回要挂上去的修订(对上了的猜想、对不上的句子)。永不抛出。"""
    picked = candidates(text, already)
    if not picked:
        return []
    from core import conjecture_ledger

    guesses = {
        seg: await asyncio.to_thread(conjecture_ledger.record, s, session_id=session_id, around=_paragraph(text, s))
        for seg, s, kind in picked
        if kind == "conjecture"
    }
    if not ready()[0]:  # 没真去核的猜想留在账上「没核」,不记成「查不到」
        return []
    out: List[Revision] = []
    for seg, sentence, kind in picked:
        try:
            point, source = await _settle(sentence.strip(), found)
        except Exception as exc:  # noqa: BLE001 — 搜不到、核不了就当没核
            logger.debug("事后核对出错(当没核): %s", exc)
            continue
        verdict = REFUTED if point.fix else SUPPORTED if point.basis else UNVERIFIED
        if seg in guesses:
            await asyncio.to_thread(
                conjecture_ledger.settle, guesses[seg], verdict, note=point.fix, source=source, basis=point.basis
            )
        if verdict == REFUTED or (verdict == SUPPORTED and kind == "conjecture"):
            note = point.fix.rstrip("。") or f"查到的原文:{point.basis[:80]}"
            out.append(Revision(seg, sentence, verdict, note, source))
    return out


async def deliver(session_id: str, revisions: List[Revision]) -> None:
    """把晚到的勘误挂到那条回答上:会话文字、面板(WS ``revise``)、岛上一张卡。永不抛出。"""
    if not revisions:
        return
    rows = [{**r.to_dict(), "late": True} for r in revisions]
    try:
        from core.session_manager import get_session_manager

        await get_session_manager().revise_message(
            session_id, revisions[0].original.strip(), lambda c: corrected_text(c, revisions), rows
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("勘误没写进会话: %s", exc)
    try:
        from core.lumiv_websocket_bridge import GalaxyPresenceBridge

        frame = {"type": "revise", "payload": {"session_id": session_id, "revisions": rows, "late": True}}
        await GalaxyPresenceBridge.get_instance()._ws_broadcast(frame)  # noqa: SLF001 — 与批准清单同一条推法
    except Exception as exc:  # noqa: BLE001
        logger.debug("勘误没推到面板: %s", exc)
    from core.island_cards import post_card

    fixed = sum(1 for r in revisions if r.verdict == REFUTED)
    title = f"刚才的回答有{'一' if fixed == 1 else fixed}处更正" if fixed else "刚才猜的那句核实了"
    post_card(f"late-revise:{session_id}", kind="correction", title=title, subtitle="对着查到的原文核的", ttl_s=20)


async def _run(text: str, session_id: str, found: Sequence[Tuple[str, str]], already: Sequence[str]) -> None:
    try:
        await deliver(session_id, await check_turn(text, session_id=session_id, found=found, already=already))
    except Exception as exc:  # noqa: BLE001
        logger.debug("事后核对没做完: %s", exc)


def after_turn(
    text: str, *, session_id: str, source: str, found: Sequence[Tuple[str, str]] = (), already: Sequence[str] = ()
) -> bool:
    """一轮收尾之后把慢的一级交给后台。返回是否真起了核对(没有该核的句子、不是人问的都不起)。永不抛出。"""
    try:
        if not text or not session_id or source in _NOT_A_PERSON or not candidates(text, already):
            return False
        loop = asyncio.get_running_loop()
        # 空上下文:核的字不流进人的对话(当前令牌流),也不记进这一轮的账
        task = loop.create_task(_run(text, session_id, tuple(found), tuple(already)), context=contextvars.Context())
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("事后核对没起来: %s", exc)
        return False


def status() -> Dict[str, Any]:
    """核对线现在能做到哪一级、缺什么;猜想账本的校准。给人看,不进决策。"""
    from core import conjecture_ledger

    able, why = ready()
    return {
        "fast": {"turn_ledger": True, "presence": True},
        "late": {"available": able, "detail": why},
        "max_late_checks_per_turn": MAX_LATE_CHECKS,
        "conjectures": {**conjecture_ledger.calibration(), "recent": conjecture_ledger.entries(limit=10)},
        "checked_at": time.time(),
    }


__all__ = [
    "MAX_LATE_CHECKS",
    "after_turn",
    "candidates",
    "check_turn",
    "deliver",
    "late_kinds",
    "may_search",
    "ready",
    "status",
]
