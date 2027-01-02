"""core/ambient_decider.py — 注意力头：把一拍观察变成「三选一」决策
=====================================================================

默认决策脑 :class:`LLMRouterDecider`（走系统统一 LLM 路由）与把主脑自由文本解析成严格三选一的
:func:`parse_decision`。从 ``core/ambient_attention_loop.py`` 原样搬出 —— 那个文件已经逼近
1000 行的体量线，而治理层（:mod:`core.ambient_governance`）要接进循环，得先腾出地方。

``core.ambient_attention_loop`` 原样再导出这里的名字，既有的
``from core.ambient_attention_loop import LLMRouterDecider, parse_decision`` 不用改；测试里对
``LLMRouterDecider._vision_usable`` 的类级替换照旧有效（同一个类对象）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

from core.ambient_types import RECENT_MEMORY_N as _RECENT_MEMORY_N
from core.ambient_types import (
    AmbientAction,
    AmbientDecision,
    AmbientObservation,
)
from core.routing_tail import talking_aside

logger = logging.getLogger("Galaxy.Ambient")

#: 答案只有两三行,这是给会先思考的模型留的:200 时光思考就用完了,正文是空的,循环永远判沉默。
_MAX_TOKENS = 2000

#: 模态协商层不可用时只告警一次(循环 2 秒一拍,每拍刷一条就成噪音)。
_VISION_NEGOTIATION_WARNED = False


# 严格三选一输出格式：第一行必须是三个动作词之一，后续行给理由/内容。
_DECISION_FORMAT = (
    "你是一个桌面 AI 的『注意力头』。你持续在场地看着用户的摄像头/屏幕、听着麦克风，"
    "但你的唯一任务不是描述画面，而是判断【此刻该不该主动介入】。\n"
    "严格从以下三选一，且第一行只能是这三个词之一：\n"
    "SPEAK   —— 此刻确实值得你主动开口（如用户明显卡住、出现你被托付留意的事、用户回到座位）。\n"
    "SILENT  —— 看到了但不值得打扰（用户在正常操作、只是光线/无关变化）。这应是绝大多数情况的答案。\n"
    "DELEGATE—— 不该嘴上说，而该派一个后台任务（如反复报错需查日志、需要 OCR 提取屏幕文字）。\n"
    "输出格式（严格）：\n"
    "第一行：SPEAK 或 SILENT 或 DELEGATE\n"
    "第二行起：理由（一句话）。若为 SPEAK，另起一行以『说：』开头写出你要说的话；"
    "若为 DELEGATE，另起一行以『派：』开头写出要委托的任务。\n"
    "克制是美德——拿不准就选 SILENT。"
)


def _in_talk_lines() -> List[str]:
    """正和人实时说着话:把刚说过的给决策脑看,并告诉它这时候接一句是自然的。"""
    try:
        from core.voice_duplex_dialog import live_dialog

        dialog = live_dialog()
        said = dialog.recent()[-6:] if dialog is not None else []
    except Exception as exc:  # noqa: BLE001
        logger.debug("取不到实时对话: %s", exc)
        return []
    if not said:
        return []
    lines = [f"{'用户' if m['role'] == 'user' else '你'}：{m['content'][:120]}" for m in said]
    return [
        "你正和他面对面说着话，刚才说到：",
        *lines,
        "他给你看东西、做了和刚才说的有关的事，可以自然地接一句；说过的不要再说，没有新东西就 SILENT。",
    ]


class LLMRouterDecider:
    """默认决策脑：走系统统一 LLM 路由（与面板/克隆界面选好的主脑一致）。

    多模态:构造 OpenAI 风格的 image_url content part;路由的 Ollama 适配器会
    自动转成 Ollama 的 images 字段(见 multi_llm_router._to_ollama_messages),
    因此对 OpenAI 兼容后端与本地 Ollama 后端都成立——真正模型无关。
    图像发送失败时优雅降级为纯文本(带上屏幕结构化上下文)。
    """

    def __init__(self, router: Optional[Any] = None) -> None:
        self._router = router

    def _get_router(self):
        if self._router is None:
            from core.multi_llm_router import get_llm_router

            self._router = get_llm_router()
        return self._router

    @staticmethod
    def _image_part(image_b64: str, mime: str) -> Dict[str, Any]:
        from core.agent.multimodal_messages import fit_for_model

        image_b64, mime = fit_for_model(image_b64, mime or "image/jpeg")
        url = image_b64 if image_b64.startswith("data:") else f"data:{mime or 'image/jpeg'};base64,{image_b64}"
        return {"type": "image_url", "image_url": {"url": url}}

    def _build_messages(self, obs: AmbientObservation) -> List[Dict[str, Any]]:
        text_lines = [_DECISION_FORMAT, ""]
        if obs.recent_memory:
            text_lines.append("最近你注意到的（供连续性参考）：")
            text_lines.extend(f"- {m}" for m in obs.recent_memory[-_RECENT_MEMORY_N:])
            text_lines.append("")
        if obs.screen_meta:
            title = obs.screen_meta.get("window_title") or obs.screen_meta.get("title")
            if title:
                text_lines.append(f"当前活动窗口：{title}")
        # 听:asr_bridge 已转写出文字 → 直接把用户说的话交给模型判断；
        # 未转写(native 待服务/转写失败)则只提示"有声音"。
        if obs.audio_transcript:
            text_lines.append(f"（麦克风此刻听到：「{obs.audio_transcript}」）")
        elif obs.audio_b64:
            text_lines.append("（麦克风此刻有新的声音输入。）")

        text_lines.extend(_in_talk_lines())

        # 可打扰性:把「克制是美德」从祈使句变成可测量的输入。
        # 没有可用证据时是空串 —— 不写模棱两可的话进提示词。
        if obs.interruptibility_note:
            text_lines.append(obs.interruptibility_note)

        # 和对话的「此刻」是同一份:各设备自己报的状态、后台还在做的事
        from core.device_state import reported
        from core.side_talk import under_way

        known = [*reported(), *under_way()]
        if known:
            text_lines += ["手头的事实（没写的就是不知道）：", *(f"- {k}" for k in known)]

        # 融合看:屏幕 + 摄像头两路都发给模型(此前只发一路)。仅当统一模态协商层
        # 判定当前模型【看得见】(vision 可用)时才附图——换到无视觉模型自动省掉图像,
        # 不给瞎子发图、不白烧 token。协商层不可用时保守按"能看"处理,不回退视觉。
        images: List[tuple] = []
        if self._vision_usable():
            if obs.screen_b64:
                images.append(("屏幕截图", obs.screen_b64, obs.screen_mime))
            if obs.camera_b64:
                images.append(("摄像头画面", obs.camera_b64, obs.camera_mime))
            # 兼容:调用方只塞了 frame_b64(未分路)时,仍发主帧。
            if not images and obs.frame_b64:
                images.append(("画面", obs.frame_b64, obs.frame_mime))

        if len(images) > 1:
            text_lines.append("（以下依次是：" + "、".join(lbl for lbl, _, _ in images) + "）")
        text_lines.append("现在，请判断此刻该 SPEAK / SILENT / DELEGATE。")
        text = "\n".join(text_lines)

        if images:
            content: List[Dict[str, Any]] = [{"type": "text", "text": text}]
            for _lbl, b64, mime in images:
                content.append(self._image_part(b64, mime))
            return [{"role": "user", "content": content}]
        return [{"role": "user", "content": text}]

    @staticmethod
    def _vision_usable() -> bool:
        """当前模型是否看得见(经统一模态协商层)。

        协商层不可用时**仍然返回 True**(继续附图) —— 方向是刻意的:
        反过来(协商一挂就不发图)会在模型明明有视觉时,把这条循环悄悄变成瞎的,
        而且没有任何迹象;多发一次图的代价小得多,``decide()`` 本来就有一条纯文本
        重试兜底接得住后端不认图的情况。

        改掉的是**静默**这一点。降级可以发生,但不许没人知道 —— 循环 2 秒一拍,
        所以只在**第一次**说一句,不刷屏。
        """
        try:
            from core.modality_capability import negotiate

            return negotiate().vision_in.usable
        except Exception as exc:  # noqa: BLE001
            global _VISION_NEGOTIATION_WARNED
            if not _VISION_NEGOTIATION_WARNED:
                _VISION_NEGOTIATION_WARNED = True
                logger.warning(
                    "模态协商层不可用(%s):注意力循环继续按【看得见】处理并附图 —— "
                    "若当前模型其实没有视觉,后端可能拒收,届时会走纯文本重试兜底。"
                    "本条只说一次。",
                    type(exc).__name__,
                )
            return True

    async def decide(self, obs: AmbientObservation) -> AmbientDecision:
        aside = talking_aside.set(True)  # 看一眼要不要开口是交互,不是做事:本地管
        try:
            return await self._decide(obs)
        finally:
            talking_aside.reset(aside)

    async def _decide(self, obs: AmbientObservation) -> AmbientDecision:
        router = self._get_router()
        messages = await asyncio.to_thread(self._build_messages, obs)  # 里面要缩图,别占住事件循环
        try:
            resp = await router.chat(messages, temperature=0.2, max_tokens=_MAX_TOKENS)
            text = (resp.content or "").strip()
        except Exception as exc:  # noqa: BLE001 — 多模态发送失败等
            # 纯文本降级重试一次
            logger.debug("Ambient decider 多模态调用失败,降级纯文本: %s", exc)
            try:
                fallback = [
                    {
                        "role": "user",
                        "content": (
                            messages[0]["content"][0]["text"]
                            if isinstance(messages[0]["content"], list)
                            else messages[0]["content"]
                        ),
                    }
                ]
                resp = await router.chat(fallback, temperature=0.2, max_tokens=_MAX_TOKENS)
                text = (resp.content or "").strip()
            except Exception as exc2:  # noqa: BLE001
                logger.debug("Ambient decider 纯文本降级也失败: %s", exc2)
                return AmbientDecision(action=AmbientAction.SILENT, rationale=f"决策不可用: {exc2}")
        return parse_decision(text)


#: 决定所在的那一行:可以带编号、加粗、「决定:」这类开头,但动作词必须是这一行的主语 ——
#: 正文里提到「没必要 SPEAK」不算决定。
_ACTION_LINE = re.compile(
    r"[\W\d_]*(?:(?:决定|判断|结论|动作|选择|ACTION|DECISION)[\W_]*)?(SPEAK|SILENT|DELEGATE)(?![A-Z])", re.I
)
#: 「说:」「派:」开头的那一行。只认开头这一个冒号,后面的 15:30、https:// 都是内容。
_SAY_LINE = re.compile(r"[\s*#>\-]*(说|派)[*\s]*[：:][*\s]*(.*)")


def parse_decision(text: str) -> AmbientDecision:
    """把主脑的自由文本解析成严格三选一。

    头一行以动作词为主语的话决定 action;一行都没有就是没说清,一律 SILENT(克制优先)。
    """
    if not text:
        return AmbientDecision(action=AmbientAction.SILENT, rationale="空响应")
    # 有的模型把思考过程写在正文里;那不是决定
    text = re.sub(r"<think>.*?(</think>|\Z)", "", text, flags=re.S | re.I)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    at, found = next(((i, m) for i, m in enumerate(map(_ACTION_LINE.match, lines)) if m), (len(lines), None))
    action = AmbientAction(found.group(1).lower()) if found else AmbientAction.SILENT

    rationale = ""
    said: Dict[str, List[str]] = {"说": [], "派": []}
    current: Optional[List[str]] = None
    for ln in lines[at + 1 :] if found else lines[1:]:
        m = _SAY_LINE.match(ln)
        if m:
            current = said[m.group(1)]
            current.append(m.group(2))
        elif current is not None:  # 要说的话 / 要派的活不止一行
            current.append(ln)
        elif not rationale:
            rationale = re.sub(r"^[\s*]*理由[*\s]*[：:][*\s]*", "", ln)
    utterance, task = ("\n".join(x for x in said[k] if x).strip() for k in ("说", "派"))

    # SPEAK 但没给出要说的话 → 用理由兜底；仍为空则降级 SILENT（不空口说白话）
    if action == AmbientAction.SPEAK and not utterance:
        utterance = rationale
        if not utterance:
            return AmbientDecision(action=AmbientAction.SILENT, rationale="SPEAK 无内容,降级沉默")
    # DELEGATE 但没给出任务 → 用理由兜底；仍为空则降级 SILENT
    if action == AmbientAction.DELEGATE and not task:
        task = rationale
        if not task:
            return AmbientDecision(action=AmbientAction.SILENT, rationale="DELEGATE 无任务,降级沉默")

    salient = action in (AmbientAction.SPEAK, AmbientAction.DELEGATE)
    return AmbientDecision(action=action, rationale=rationale, utterance=utterance, task=task, salient=salient)
