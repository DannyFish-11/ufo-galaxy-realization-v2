"""core/outside_agents.py —— 外面的智能体(Cursor、Claude Code、别人的 A2A 智能体)来找它做事。

外面的智能体能做的只有三件:把话交给它、看它做到哪了、让它停下。不给对方工具清单 —— 怎么做由它自己定
(和手机端对外的那扇门同一个做法)。危险动作照旧来问你。两种协议(MCP / A2A)在 :mod:`core.routes.outside`,
共用这里的一张桌子(:class:`Desk`)。

* 各说各的:每个外面的智能体有自己的对话(``outside:<名字>:<号>``),不混进你和它的对话主线;记忆是同一份。
* 凭据:每个智能体一把自己的令牌,随时能单独收回(:func:`revoke`)。令牌只在这台电脑的网页上给人看,不经过模型。

和 :mod:`core.a2a_link` 分工:那条是派到手机、别的电脑上的 Agent 和中心之间的通话;这里是不属于这套系统的外人。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("Galaxy.OutsideAgents")

SOURCE = "outside_agent"
SCOPE = "outside:talk"
SESSION_PREFIX = "outside:"
#: 对方的配置文件里存着它、没法自己续,所以比设备的 7 天长;不用了随时收回
TOKEN_TTL_S = 90 * 24 * 3600.0
#: 一次调用最多攥多久。多数客户端 60 秒就放弃
HOLD_S = 45.0
_MAX_CONVERSATIONS = 200
_MAX_WAITING = 5


class Refused(Exception):
    """这句话没有接。话是写给对方看的。"""


# ── 谁能来 ────────────────────────────────────────────────────────────────────


def _store() -> str:
    from core.data_paths import data_path

    return data_path("outside_agents.json")


def granted() -> Dict[str, float]:
    """名字 → 令牌到期的时刻。"""
    try:
        with open(_store(), encoding="utf-8") as f:
            return {str(k): float(v) for k, v in json.load(f).items()}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("外面智能体的名单读不出来: %s", exc)
        return {}


def _save(names: Dict[str, float]) -> None:
    from core.atomic_json import atomic_write_json

    os.makedirs(os.path.dirname(_store()) or ".", exist_ok=True)
    atomic_write_json(_store(), names)


def clean_name(name: str) -> str:
    return re.sub(r"[^\w-]+", "-", str(name or "").strip().lower()).strip("-")[:40]


def grant(name: str) -> str:
    """给这个名字签一把令牌;以前签给它的随之作废。"""
    from core.capability_token import issue_token, revoke_subject

    now = time.time()
    revoke_subject(f"agent:{name}", now=now - 0.001)
    token = issue_token(f"agent:{name}", [SCOPE], ttl_s=TOKEN_TTL_S, now=now)
    _save({**granted(), name: now + TOKEN_TTL_S})
    return token


def revoke(name: str) -> bool:
    from core.capability_token import revoke_subject

    names = granted()
    if names.pop(name, None) is None:
        return False
    revoke_subject(f"agent:{name}")
    _save(names)
    return True


def caller_of(authorization: str) -> str:
    """来的是谁;令牌不对是空串。这扇门不看「鉴权开没开」:外人一律要令牌。"""
    from core.auth import get_active_tokens, verify_api_token
    from core.capability_token import verify_token

    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token:
        return ""
    verdict = verify_token(token, required_scope=SCOPE)
    if verdict.valid and verdict.subject.startswith("agent:"):
        return verdict.subject.removeprefix("agent:")
    return "@owner" if get_active_tokens() and verify_api_token(token) else ""


# ── 桌子 ──────────────────────────────────────────────────────────────────────


@dataclass
class _Talk:
    replies: List[str] = field(default_factory=list)  # 从对方上一次开口起,它回的话
    running: Set["asyncio.Task[None]"] = field(default_factory=set)
    stopped: bool = False


class Desk:
    """外面的智能体说的话在这里交给主循环,回话在这里等。"""

    def __init__(self) -> None:
        self._talks: "OrderedDict[str, _Talk]" = OrderedDict()

    async def say(self, caller: str, text: str, conversation: str = "", hold_s: float = HOLD_S) -> Dict[str, Any]:
        """把一句话交进去,等到它回完、或攥到 ``hold_s``。不写 ``conversation`` 接最近的那段,没有就新开。"""
        if not text.strip():
            raise Refused("text is empty")
        key = self._key(caller, conversation) if conversation else self._latest(caller)
        key = key or self._key(caller, uuid.uuid4().hex[:8])
        talk = self._talks.setdefault(key, _Talk())
        if len(talk.running) >= _MAX_WAITING:
            raise Refused("Several messages in this conversation are still being worked on; read or stop it first")
        if not talk.running:
            talk.replies, talk.stopped = [], False
        self._talks.move_to_end(key)
        self._trim()
        task = asyncio.get_running_loop().create_task(self._run(key, caller, text, talk))
        talk.running.add(task)
        task.add_done_callback(talk.running.discard)
        return await self.look(caller, self._short(key), hold_s)

    async def look(self, caller: str, conversation: str, hold_s: float = HOLD_S) -> Dict[str, Any]:
        """对方上一次开口之后它回了什么。还在做就等一会儿;重看多少次都是全的,对方中途断过也不丢。"""
        key, talk = self._find(caller, conversation)
        if talk.running and hold_s > 0:
            await asyncio.wait(set(talk.running), timeout=hold_s)
        return {
            "conversation": self._short(key),
            "working": bool(talk.running),
            "stopped": talk.stopped,
            "text": "\n\n".join(talk.replies),
        }

    async def stop(self, caller: str, conversation: str) -> Dict[str, Any]:
        """让它停下这段对话里在做的事(别的对话、你自己的事不受影响)。"""
        _key, talk = self._find(caller, conversation)
        running = set(talk.running)
        talk.stopped = bool(running)
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running, timeout=10)
        return await self.look(caller, conversation, 0)

    async def _run(self, key: str, caller: str, text: str, talk: _Talk) -> None:
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        try:
            # 说清是谁转来的:「我」在这里是那个智能体背后的人,而它也可能自作主张
            out = await get_desktop_presence_runtime().handle_request(
                f"[外面的智能体「{caller}」转来]\n{text}", source=SOURCE, session_id=key
            )
            said = str(out.get("response") or "").strip()
            talk.replies.append(said or f"没做成:{out.get('error') or '原因不明'}")
        except asyncio.CancelledError:
            talk.replies.append("已停下(停的那一刻正在做的那一步可能已经做了)")
        except Exception as exc:  # noqa: BLE001 — 对方要收到一句话,不能无声无息
            logger.warning("外面的智能体 %s 交来的事没做成: %s", caller, exc, exc_info=True)
            talk.replies.append(f"没做成:{exc}")

    def _key(self, caller: str, conversation: str) -> str:
        return f"{SESSION_PREFIX}{caller}:{re.sub(r'[^0-9A-Za-z_.-]', '-', conversation)[:80]}"

    @staticmethod
    def _short(key: str) -> str:
        return key.rsplit(":", 1)[1]

    def _latest(self, caller: str) -> str:
        return next((k for k in reversed(self._talks) if k.startswith(f"{SESSION_PREFIX}{caller}:")), "")

    def _find(self, caller: str, conversation: str) -> "tuple[str, _Talk]":
        key = self._key(caller, conversation) if conversation else self._latest(caller)
        if key not in self._talks:
            raise Refused("No such conversation")
        return key, self._talks[key]

    def _trim(self) -> None:
        idle = [k for k, t in self._talks.items() if not t.running]
        for key in idle[: max(0, len(self._talks) - _MAX_CONVERSATIONS)]:
            del self._talks[key]


_desk: Optional[Desk] = None


def get_desk() -> Desk:
    global _desk
    if _desk is None:
        _desk = Desk()
    return _desk
