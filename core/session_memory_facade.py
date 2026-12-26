from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from core.conversation_mainline import conversation_owner
from core.session_manager import get_session_manager

logger = logging.getLogger("Galaxy.SessionMemoryFacade")


def _is_adjacent_duplicate(
    conversation_session_id: str,
    *,
    role: str,
    content: str,
    device_id: str = "",
) -> bool:
    # 融合(域3):轮次唯一属主是 SessionManager,只需查它(此前还要交叉查
    # WorkingMemory 的副本——副本已不存在,WM 对话读也透传 SM)。
    try:
        history = get_session_manager().get_full_history(conversation_session_id)
        if history:
            last = history[-1]
            if (
                last.get("role") == role
                and last.get("content") == content
                and (not device_id or last.get("device_id", "") == device_id)
            ):
                return True
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)
    return False


#: 一条轮次带进来的模态,用**感知契约那套名字**(screen / camera / microphone /
#: system_audio)加上两个多模态请求特有的(image / video)。
#:
#: 名字必须与 core/phase_contract.py 的 PerceptionModality 对得上:岛上四条通路
#: 用那套名字,记忆卡片上那一栏也用那套名字。各写一套的话,同一件事在两处叫不同
#: 的名字,而没人会去对。
_MODALITY_IMAGE = "image"
_MODALITY_AUDIO = "microphone"
_MODALITY_SCREEN = "screen"
_MODALITY_VIDEO = "video"


def modalities_of(multimodal_context: Any) -> List[str]:
    """这一轮带进来了哪些模态。**判断只在这里做一次。**

    记忆卡片上那一栏靠它才有内容 —— 不写的话那一栏永远是空的,一个看着接好了、
    其实没有任何生产者的字段。而「那三天是看着屏幕聊的还是纯打字」恰恰是回头找
    那几天时最好用的线索。

    **拿不准就不写。** 猜一个「文字」出来,卡面上就出现了一个谁也没说过的事实;
    空列表在渲染那侧是「没记录」,与「确实只有文字」不必分开(两者对人是一样的)。
    """
    if multimodal_context is None:
        return []
    out: List[str] = []
    if getattr(multimodal_context, "images", None):
        out.append(_MODALITY_IMAGE)
    if getattr(multimodal_context, "audio", None):
        out.append(_MODALITY_AUDIO)
    if getattr(multimodal_context, "video", None):
        out.append(_MODALITY_VIDEO)
    # screen 是个自由字典(分辨率、窗口标题、抓取时刻);**空字典不算**,
    # 那是「带了这个字段但里面什么都没有」,不是「看了屏幕」。
    if getattr(multimodal_context, "screen", None):
        out.append(_MODALITY_SCREEN)
    return out


def sent_pictures(multimodal_context: Any) -> List[Any]:
    """用户自己发来的图,缩到模型真正会看的大小。自动附上的屏幕、摄像头画面不算:那是「此刻」,过了就过了。"""
    from core.agent.multimodal_messages import MAX_IMAGES, fit_for_model

    out = []
    for im in getattr(multimodal_context, "images", None) or []:
        if im.data and not str(im.source or "").startswith("desktop_"):
            data, mime = fit_for_model(im.data, im.mime)
            out.append(im.model_copy(update={"data": data, "mime": mime}))
    return out[:MAX_IMAGES]


def with_earlier_pictures(session_id: str, multimodal_context: Any, *, room: int = 0) -> Any:
    """把一件事交给别人做时用:这次发来的图,前面补上这段对话里还留着的,一共不超过 ``room`` 张。

    前几句的文字本来就一起交过去(core/agent/task_context.py),「刚才那张图」不能只剩一句话。
    """
    from core.agent.multimodal_messages import EARLIER_SOURCE, MAX_IMAGES
    from core.agent.task_context import MAX_TURNS
    from core.schemas.multimodal import MultiModalContext

    now = list(getattr(multimodal_context, "images", None) or [])
    spare = (room or MAX_IMAGES) - len(now)
    if spare <= 0:
        return multimodal_context
    here = {p.data for p in sent_pictures(multimodal_context)}
    kept = [p for t in get_session_context(session_id, max_turns=MAX_TURNS) for p in t.get("pictures") or []]
    earlier = [p.model_copy(update={"source": EARLIER_SOURCE}) for p in kept if p.data not in here][-spare:]
    if not earlier:
        return multimodal_context
    return (multimodal_context or MultiModalContext()).model_copy(update={"images": [*earlier, *now]})


#: 没人开口、智能体看到什么自己去做的那一轮,对话里以这个开头。
SELF_STARTED = "(没人吩咐,我自己看到后去做的)"


async def record_session_turn(
    *,
    conversation_session_id: str,
    role: str,
    content: str,
    user_id: str = "",
    device_id: str = "",
    trace_id: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    pictures: Optional[List[Any]] = None,
) -> None:
    """``pictures``:随这句话发来的图(:func:`sent_pictures`),留在内存里给后面几句用。"""
    if not conversation_session_id:
        return
    if role == "user":
        from core.presence_line import background_turn

        if background_turn():
            # 注意力循环 / 主动感知派给自己的活走的也是请求正门。不是人说的:不当他的原话进记忆,也不算他在做的事
            role, content = "system", f"{SELF_STARTED}{content}"

    if _is_adjacent_duplicate(
        conversation_session_id,
        role=role,
        content=content,
        device_id=device_id,
    ):
        logger.debug(
            "record_session_turn: skipped adjacent duplicate turn session=%s role=%s",
            conversation_session_id,
            role,
        )
        return

    merged_metadata = dict(metadata or {})
    if trace_id:
        merged_metadata.setdefault("trace_id", trace_id)
    if device_id:
        merged_metadata.setdefault("device_id", device_id)
    if role == "assistant" and content:
        # 边说边核(core/live_check.py):核出来不对的句子不当事实留在会话与记忆里 —— 写进去的是改过的文字,
        # 修订本身记在 metadata 里(面板重开时照样画得出「划掉、跟一句更正」)
        from core.live_check import corrected_text, settle_current

        revisions = await settle_current(content)
        if revisions:
            merged_metadata["revisions"] = [r.to_dict() for r in revisions]
            content = corrected_text(content, revisions)

    # 融合(域3):轮次【单写】唯一属主 SessionManager。此前同一轮要四写
    # (SM + WorkingMemory + ConversationMemory + UnifiedMemory)——WM/CM 的轮次
    # 副本已删,它们的读全部透传 SM;CM 只保留独有的偏好学习(learn 钩子);
    # UnifiedMemory 是语义向量【索引】(不同的数据形态),仍经本门写入。
    sm = get_session_manager()
    await sm.ensure_session(
        conversation_session_id,
        user_id=conversation_owner(user_id),
        device_id=device_id,
    )
    await sm.add_message(
        conversation_session_id,
        role,
        content,
        device_id=device_id,
        metadata=merged_metadata,
        pictures=pictures,
    )

    # 偏好学习钩子(ConversationMemory 的独有能力;不再让它另存一份轮次)。
    try:
        from core.ai_intent import get_conversation_memory

        get_conversation_memory().learn(conversation_session_id, role, content)
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)

    # 统一记忆层（core/memory：向量 + 可选 Omni-SimpleMem 跨模态）—— 写入用户/助手轮次。
    # best-effort；offload 到线程避免嵌入/向量写入阻塞事件循环；任何异常都吞掉。
    if content and role in ("user", "assistant"):
        try:
            import asyncio as _aio

            from core.memory import get_unified_memory

            # 第一次要时会加载向量模型(几秒到几十秒):放在线程里,别把整个后端的事件循环卡住
            _um = await _aio.to_thread(get_unified_memory)
            if _um.enabled:
                await _aio.to_thread(
                    _um.remember,
                    content,
                    modality="text",
                    tags=[role],
                    origin="user" if role == "user" else None,  # 他自己说的话;回答里可能转述了外部内容,按上下文下界记
                    metadata={"session_id": conversation_session_id, **merged_metadata},
                )
        except Exception as exc:  # noqa: BLE001 — 记忆写入失败不影响主流程
            logger.debug("unified memory remember skipped: %s", exc)

    # 跨模态记忆：用户开口的那一刻，把当前桌面摄像头/麦克风快照也写进记忆，
    # 让"看到/听到的"与对话绑定（跨模态终身记忆的核心用法）。默认关闭
    # （GALAXY_MEMORY_MEDIA=1 开启；媒体摄入较重，尤其 Omni-SimpleMem）。失败即跳过。
    if role == "user":
        try:
            from core.memory.media_store import enabled as _media_enabled

            if _media_enabled():
                import asyncio as _aio_mm

                from core.memory import get_unified_memory as _gum

                _um2 = _gum()
                if _um2.enabled:
                    from core.perception.desktop_perception_store import get_desktop_perception_store

                    _snap = get_desktop_perception_store().snapshot_media()
                    _md = {"session_id": conversation_session_id, "linked_turn": content[:120]}
                    if _snap.get("image_b64"):
                        await _aio_mm.to_thread(
                            _um2.remember_media,
                            _snap["image_b64"],
                            modality="image",
                            mime=_snap.get("image_mime", ""),
                            tags=["perception"],
                            metadata=dict(_md),
                            caption=f"[camera @ user turn] {content[:80]}",
                        )
                    if _snap.get("audio_b64"):
                        await _aio_mm.to_thread(
                            _um2.remember_media,
                            _snap["audio_b64"],
                            modality="audio",
                            mime=_snap.get("audio_mime", ""),
                            tags=["perception"],
                            metadata=dict(_md),
                            caption=f"[mic @ user turn] {content[:80]}",
                        )
                    # 视频:屏幕上"这几秒发生了什么"。一张静止图说的是屏幕上有什么,
                    # 带时间偏移的有序帧说的是发生了什么 —— 后者才是"上次卡在哪一步"
                    # 这类回忆需要的东西。
                    #
                    # 走 remember_video() 而不是 remember_media(modality="video"):
                    # 本仓一路都用帧序列(没有 ffmpeg,视觉模型也不吃容器),那个方法
                    # 才认帧;传容器字节进去只会被如实记成一行"没能解出画面"。
                    _ctx = get_desktop_perception_store().build_multimodal_context()
                    _videos = list(getattr(_ctx, "video", None) or []) if _ctx else []
                    if _videos:
                        await _aio_mm.to_thread(
                            _um2.remember_video,
                            _videos[0],
                            tags=["perception"],
                            metadata=dict(_md),
                            caption=f"[screen @ user turn] {content[:80]}",
                        )
        except Exception as exc:  # noqa: BLE001 — 跨模态记忆写入失败不影响主流程
            logger.debug("cross-modal memory write skipped: %s", exc)

    # ── 预判式上下文注入(ACI):告知轮次已落库,并在助手轮次后安排预取 ──
    #
    # 放在这里而不是 handle_request 里,是因为轮次写入是**唯一**的收敛点:文字对话、
    # 实时双工、跨设备回流全都经过它。挂在请求路径上就会漏掉双工(它根本不走
    # handle_request)。
    #
    # 两件事:
    #   1. note_turn_recorded —— 让 ACI 把该会话的既有预判作废(上下文含最近轮次,
    #      轮次一变旧的就少一轮),同时给"请求在飞"计数收尾。
    #   2. role == "assistant" 时安排下一轮的预取 —— 助手轮次落库 = 这一轮真的结束了,
    #      从此刻到用户下一句之间就是那段空档。
    # 全程 best-effort,永不影响对话。
    # ── 焦点栈:用户发言驱动"当前在做什么 / 被搁下的还有哪些" ──
    # 与 ACI 挂在同一处、同样的理由:轮次写入是唯一收敛点(文字、双工、跨设备回流
    # 全经过它)。只看用户轮次 —— 助手的回复不改变"在做哪件事"。
    if role == "user":
        try:
            from core.focus_stack import get_focus_stack

            get_focus_stack(conversation_session_id).observe(content)
        except Exception as exc:  # noqa: BLE001
            logger.debug("焦点栈更新跳过(非致命): %s", exc)

    try:
        from core.anticipatory_context import get_anticipatory_context

        _aci = get_anticipatory_context()
        _aci.note_turn_recorded(conversation_session_id, role)
        if role == "assistant":
            _last_user = ""
            for _turn in reversed(get_session_context(conversation_session_id, max_turns=6)):
                if _turn.get("role") == "user":
                    _last_user = str(_turn.get("content") or "")
                    break
            _aci.schedule_after_turn(
                conversation_session_id,
                last_user_query=_last_user,
                last_assistant_text=content,
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("ACI 轮次钩子跳过(非致命): %s", exc)


def get_session_context(
    conversation_session_id: str,
    *,
    max_turns: int = 10,
) -> List[Dict[str, Any]]:
    # 融合(域3):直读唯一属主 SessionManager(此前先读 WorkingMemory 副本、
    # 再退 SM——两处可能不一致;现在只有一处)。
    if not conversation_session_id:
        return []
    try:
        history = get_session_manager().get_history(
            conversation_session_id,
            max_turns=max_turns,
        )
        if history:
            return history
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)
    return []


# ── Unified memory query (single entry point for ALL memory) ──


def get_unified_context(
    session_id: str,
    query: str = "",
    max_turns: int = 0,
) -> List[Dict[str, Any]]:
    """THE single entry point for all memory queries.

    按这个顺序给出:

    1. ``system`` —— 长期笔记(整份;没有就没有这一条);
    2. 这段对话最近说过的话;
    3. ``system`` —— 跟这句话有关、又不在眼前的:搁着的事、以前聊过的相关几条(没有就没有这一条)。

    会变的都在最后一条里,前面的逐字不变(前缀缓存)。``max_turns`` 给了就只带最近这么多条。

    预判式上下文注入(ACI)
    ----------------------
    本函数是**同步**的,却要串行跑完 BM25 检索 + 会话历史 + 任务史 + 事件链 +
    向量召回 —— 整段压在请求路径上。ACI 会在上一轮结束后的空档里把它预先算好;
    这里先问一次缓存,命中就直接返回,那段耗时从请求路径上消失。

    命中判定在 :mod:`core.anticipatory_context` 里,四道闸(同会话/轮次未变/
    词法足够接近/一次性)。任何一道不过都是 miss,走下面的原路现算 —— 也就是说
    ACI 关掉或猜错时,本函数的行为与它存在之前**逐字节相同**。
    """
    try:
        from core.anticipatory_context import get_anticipatory_context

        aci = get_anticipatory_context()
        aci.note_context_requested(session_id)
        prefetched = aci.take(session_id, query)
        if prefetched is not None:
            return prefetched
    except Exception as exc:  # noqa: BLE001 — ACI 失灵绝不能让记忆读不出来
        logger.debug("ACI 取用跳过(非致命): %s", exc)

    return build_unified_context_uncached(session_id, query, max_turns)


def build_unified_context_uncached(
    session_id: str,
    query: str = "",
    max_turns: int = 0,
) -> List[Dict[str, Any]]:
    """真正的组装体 —— 不查 ACI 缓存,永远现算。

    从 :func:`get_unified_context` 里拆出来,是因为 ACI 的预取协程需要一个
    **不会递归进缓存**的入口:它调用的若还是带缓存的那个,预取自己就会去消费
    自己上一次的预取结果,缓存永远填不满、命中率永远是零。
    """
    messages: List[Dict[str, Any]] = []
    try:
        from core.cognitive.long_term_memory import get_long_term_memory

        notes = get_long_term_memory().as_prompt()
        if notes:
            messages.append({"role": "system", "content": f"{NOTES_HEADING}\n{notes}"})
    except Exception as exc:  # noqa: BLE001 — 记忆读不出来也要能对话
        logger.warning("长期笔记读不出来: %s", exc)

    try:
        turns = (
            get_session_context(session_id, max_turns=max_turns)
            if max_turns
            else get_session_manager().get_window(session_id)
        )
        in_view = [_clip(t["content"]) for t in turns]
        lost = lost_pictures_note(turns)
        turns = [_with_pictures(t, text) for t, text in zip(turns, in_view)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("会话历史读不出来: %s", exc)
        turns, in_view, lost = [], [], ""
    messages.extend(turns)

    tail: List[str] = []
    # 焦点栈:被搁下的是哪几件、由近及远。说「行了,继续」时才用得上,或者那件事已经滚出眼前的历史了;
    # 其余时候眼前的历史里都有,再列一遍是噪声。
    try:
        from core.anticipatory_context import is_continuation
        from core.focus_stack import get_focus_stack

        stack = get_focus_stack(session_id)
        text_in_view = "\n".join(in_view)
        gone = any(f.topic not in text_in_view for f in stack.suspended)
        focus = stack.as_context_message() if gone or is_continuation(query) else None
        if focus:
            tail.append(focus["content"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("焦点栈上下文跳过(非致命): %s", exc)
    related = _related(query, set(in_view))
    if related:
        tail.append("以前聊过的相关几条(仅供参考,可能已过时):\n" + "\n".join(f"- {r}" for r in related))
    if lost:
        tail.append(lost)
    if tail:
        messages.append({"role": "system", "content": "\n\n".join(tail)})
    return messages


#: 长期笔记那一条的开头。拼消息的地方靠它认出「不常变、放系统提示里」的那一条(core/agent/turn.py)
NOTES_HEADING = "# 你记着的事"
#: 历史里一条最多带多少字。截法只看这条自己,所以每轮截出来都一样。
_TURN_CHARS = 4000
#: 自动带上的旧记录至少命中问句里几成的词 —— 低于它多半是碰巧同一个字,模型要用可以自己查。
_RELATED_MIN_SCORE = 0.34


def _clip(text: str) -> str:
    from core.context_trim import clip_tool_result

    return clip_tool_result(text, _TURN_CHARS)


def pictures_lost(turn: Dict[str, Any]) -> int:
    """这句话当时附的图,有几张已经不在了。"""
    return max(0, int(turn.get("pictures_sent") or 0) - len(turn.get("pictures") or []))


def lost_pictures_note(turns: List[Dict[str, Any]]) -> str:
    """有图没了,就在这次问的旁边点名再说一遍;都在就是空的。

    只写在历史里那句话上不够:拿真模型试过,它会编一个端口、把另一张图的内容当答案、拿此刻的时间顶上;
    点出是哪句话的图,比笼统说一声管用(docs/eval/team_handover.md)。
    """
    which = []
    for turn in turns:
        lost, said = pictures_lost(turn), " ".join(turn["content"].split())[:30] or "没写字的那句"
        if lost:
            which.append(f"「{said}」" + (f"(其中 {lost} 张)" if turn.get("pictures") else ""))
    if not which:
        return ""
    return (
        f"这几句附的图已经不在了,你现在看不到:{'、'.join(which[-4:])}。问到这些图里的内容,就说看不到了、请对方重发;"
        "不要猜,也不要拿别处的数字和时间顶上。其余的图照常看得到。"
    )


def _with_pictures(turn: Dict[str, Any], text: str) -> Dict[str, Any]:
    """历史里的一条。图还留着就跟着这条一起给;没留着的照实说,别让模型当成自己看得到。"""
    pictures = turn.get("pictures") or []
    lost = pictures_lost(turn)
    if lost:
        text = f"{text}\n[这句话附的图有 {lost} 张已经不在了]"
    return {"role": turn["role"], "content": text, **({"pictures": pictures} if pictures else {})}


def _related(query: str, in_view: set, *, limit: int = 3) -> List[str]:
    """跟这句话有关的旧记录:眼前已经有的、跟问句一字不差的都不算。"""
    if not query:
        return []
    try:
        from core.memory import get_unified_memory
        from core.memory_provenance import without_attribution

        um = get_unified_memory()
        hits = um.recall(query, top_k=limit + 5) if um.enabled else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("旧记录检索失败: %s", exc)
        return []
    seen = {t.strip() for t in in_view} | {query.strip()}
    out = []
    for h in hits:
        text = (h.content or "").strip()
        words = without_attribution(text).strip()
        if words and h.score >= _RELATED_MIN_SCORE and words not in seen:
            seen.add(words)
            out.append(text[:300])
    return out[:limit]


# ════════════════════════ 显式 recall → run → commit 生命周期 ════════════════════════
# 把「跑前召回相关记忆、跑后提交本轮」从隐式约定升格为显式 API。recall() 聚合全部记忆源
# （短期/任务/长期 + BM25 词法 + 向量），commit_turn() 落库（会话历史/工作记忆/统一记忆 +
# 证据链）。MemoryScope 把两步包成一个上下文管理器，调用方一目了然、不易漏掉 commit。


def recall(
    session_id: str,
    query: str = "",
    *,
    max_turns: int = 0,
) -> List[Dict[str, Any]]:
    """【run 前】召回与本轮相关的记忆，返回可直接喂给 LLM 的 messages。

    它是 :func:`get_unified_context` 的语义化别名（统一入口），并在会话证据链上留一条
    recall 记录，便于事后回放「这次参考了哪些记忆」。best-effort。
    """
    msgs = get_unified_context(session_id, query=query, max_turns=max_turns)
    try:
        from core.session_manager import EvidenceKind, record_evidence

        record_evidence(
            session_id,
            EvidenceKind.NOTE,
            actor="memory.recall",
            payload={"event": "recall", "query": query[:200], "recalled_blocks": len(msgs)},
        )
    except Exception:  # noqa: BLE001
        pass
    return msgs


async def commit_turn(
    *,
    conversation_session_id: str,
    role: str,
    content: str,
    user_id: str = "",
    device_id: str = "",
    trace_id: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """【run 后】提交本轮到所有记忆源。:func:`record_session_turn` 的生命周期语义别名。"""
    await record_session_turn(
        conversation_session_id=conversation_session_id,
        role=role,
        content=content,
        user_id=user_id,
        device_id=device_id,
        trace_id=trace_id,
        metadata=metadata,
    )


class MemoryScope:
    """recall → run → commit 的异步上下文管理器。

    用法::

        async with MemoryScope(session_id, query=user_text,
                               user_id=uid, device_id=did) as mem:
            messages = mem.context            # 已召回的记忆，喂给 LLM
            await mem.commit("user", user_text)
            reply = await llm(messages + [...])
            await mem.commit("assistant", reply)

    进入作用域即完成 recall（结果在 ``mem.context``）；``commit`` 可多次调用提交各轮。
    退出作用域不强制 commit（由调用方按需提交），但会在证据链上标记一次 scope 结束。
    """

    def __init__(
        self,
        session_id: str,
        query: str = "",
        *,
        user_id: str = "",
        device_id: str = "",
        trace_id: str = "",
        max_turns: int = 0,
    ) -> None:
        self.session_id = session_id
        self.query = query
        self.user_id = user_id
        self.device_id = device_id
        self.trace_id = trace_id
        self._max_turns = max_turns
        self.context: List[Dict[str, Any]] = []

    async def __aenter__(self) -> "MemoryScope":
        # 先确保会话存在，recall 的证据 note 才能落进该会话（首轮时会话尚未建立）。
        try:
            await get_session_manager().ensure_session(
                self.session_id,
                user_id=conversation_owner(self.user_id),
                device_id=self.device_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("MemoryScope ensure_session 跳过: %s", exc)
        # recall() 内部经统一记忆层做语义召回,对 Chroma 后端要先把 query 编码成
        # 向量(SentenceTransformer.encode，CPU 密集)。同步函数;在 async __aenter__
        # 里直接调用会占住共享事件循环——offload 到线程,避免每次进入 MemoryScope
        # 都让其它并发请求集体卡顿。
        import asyncio as _aio

        self.context = await _aio.to_thread(
            recall,
            self.session_id,
            self.query,
            max_turns=self._max_turns,
        )
        return self

    async def commit(
        self,
        role: str,
        content: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        await commit_turn(
            conversation_session_id=self.session_id,
            role=role,
            content=content,
            user_id=self.user_id,
            device_id=self.device_id,
            trace_id=self.trace_id,
            metadata=metadata,
        )

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        # 不吞异常（返回 False）；仅在证据链上标记 scope 结束，便于回放。
        try:
            from core.session_manager import EvidenceKind, record_evidence

            record_evidence(
                self.session_id,
                EvidenceKind.NOTE,
                actor="memory.scope",
                payload={"event": "scope_exit", "errored": exc_type is not None},
            )
        except Exception:  # noqa: BLE001
            pass
        return False
