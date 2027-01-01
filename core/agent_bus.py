"""内部的消息总线:一起干活的几个 Agent 之间怎么说话。

「内部」是同一个进程里、中心自己派出来的 Agent(:mod:`core.agent_team` 的分头干、:mod:`core.agent_factory` 的分裂);
派到手机、别的电脑上的 Agent 走对外的 A2A(:mod:`core.a2a_link`),要过网络、认证、断线补发 —— 两回事,不合并。

* :class:`AgentMessageBus` —— 每个 Agent 一个信箱,放得进、取得出;
* :class:`Crew` —— 同时干一件事的一组。每人经 :class:`Desk` 拿到两个工具:

  - ``crew__send``:告诉同事一件事,或者问他;
  - ``crew__wait``:等消息。

  能加人的小组(:attr:`Crew.hire`)还有 ``crew__call_in``:活比想的大,再叫一个人来。

  来信不用自己去查:下一次调模型之前自动放进对话(``run_react_tool_loop`` 的 ``inbox``)。谁做完了,结论自动送到
  还在干的人手里;给已经做完的人发消息,当场拿到他的结论。

不会互相等死:所有还在干的人都在等、又没有信在路上时,最后开口等的那个当场放行。

「各自独立回答、最后综合」的几种队形(parallel / swarm / moa)不用它:它们要的就是互不影响。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from core.agent_handover import SPEAK
from core.agent_specialists import SPECIALIST_ROLE_NAMES

logger = logging.getLogger("Galaxy.AgentBus")

SEND_TOOL = "crew__send"
WAIT_TOOL = "crew__wait"
CALL_TOOL = "crew__call_in"

#: 一条消息最长多少字;做完时送给同事的结论也按这个截。
MAX_TEXT = 2000
#: 等一次最多多久(秒)。
MAX_WAIT_S = 60.0


@dataclass
class AgentMessage:
    """Agent 间通信消息"""

    id: str
    sender_id: str
    receiver_id: str
    msg_type: str  # note(同事说的话)、task_result(做完了,这是结论)、joined(刚叫来的)
    payload: Dict = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class AgentMessageBus:
    """每个 Agent 一个内存信箱:点对点发、广播、带超时地收。"""

    MAX_QUEUE_SIZE = 1000  # 每个信箱最多攒多少条

    def __init__(self):
        self._queues: Dict[str, asyncio.Queue] = {}

    def register(self, agent_id: str):
        if agent_id not in self._queues:
            self._queues[agent_id] = asyncio.Queue(maxsize=self.MAX_QUEUE_SIZE)

    def unregister(self, agent_id: str):
        self._queues.pop(agent_id, None)

    async def send(self, msg: AgentMessage) -> bool:
        """放进对方信箱。满了丢最旧的一条:发的人不能因为没人收信就卡住。"""
        q = self._queues.get(msg.receiver_id)
        if q is None:
            logger.warning("目标 Agent %s 不存在", msg.receiver_id)
            return False
        if q.full():
            q.get_nowait()
        q.put_nowait(msg)
        return True

    async def receive(self, agent_id: str, timeout: float = 5.0) -> Optional[AgentMessage]:
        """取一条;等到超时还没有就返回 None。"""
        q = self._queues.get(agent_id)
        if q is None:
            return None
        try:
            return await asyncio.wait_for(q.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def drain(self, agent_id: str) -> List[AgentMessage]:
        """信箱里现有的全取出来,不等。"""
        q = self._queues.get(agent_id)
        out: List[AgentMessage] = []
        while q is not None and not q.empty():
            out.append(q.get_nowait())
        return out

    def pending(self, agent_id: str) -> int:
        q = self._queues.get(agent_id)
        return q.qsize() if q is not None else 0

    async def broadcast(self, sender_id: str, msg_type: str, payload: Dict):
        """发给信箱开着的每一个(除了自己)。"""
        for agent_id in list(self._queues):
            if agent_id != sender_id:
                await self.send(_message(sender_id, agent_id, msg_type, payload))


def _message(sender: str, receiver: str, msg_type: str, payload: Dict) -> AgentMessage:
    return AgentMessage(f"msg_{uuid.uuid4().hex[:12]}", sender, receiver, msg_type, payload)


_message_bus: Optional[AgentMessageBus] = None


def get_message_bus() -> AgentMessageBus:
    global _message_bus
    if _message_bus is None:
        _message_bus = AgentMessageBus()
    return _message_bus


def _clip(text: str) -> str:
    text = str(text or "").strip()
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…(后面略)"


class Crew:
    """同时干一件事的一组 Agent。先 :meth:`join` 齐人再开工,每个人才说得出同事都有谁。"""

    def __init__(self, bus: Optional[AgentMessageBus] = None):
        self.bus = bus or get_message_bus()
        self.desks: Dict[str, Desk] = {}
        self.log: List[Dict[str, Any]] = []  # 谁对谁说了什么,跟着结果交回去
        #: 再叫一个人来接一份活;由派活的一方给,没给就是不能加人
        self.hire: Optional[Callable[[Dict[str, str]], Dict[str, Any]]] = None

    def join(self, name: str, agent_id: str, doing: str) -> "Desk":
        self.bus.register(agent_id)
        self.desks[name] = Desk(self, name, agent_id, " ".join(str(doing).split())[:120])
        return self.desks[name]

    def working(self, but: str) -> List["Desk"]:
        return [d for d in self.desks.values() if d.outcome is None and d.name != but]

    async def post(self, sender: "Desk", to: "Desk", msg_type: str, text: str) -> None:
        await self.bus.send(_message(sender.agent_id, to.agent_id, msg_type, {"from": sender.name, "text": text}))

    def close(self) -> None:
        for desk in self.desks.values():
            self.bus.unregister(desk.agent_id)


class Desk:
    """小组里一个人的位置:他的工具、他的信箱。"""

    def __init__(self, crew: Crew, name: str, agent_id: str, doing: str):
        self.crew, self.name, self.agent_id, self.doing = crew, name, agent_id, doing
        self.outcome: Optional[str] = None  # 做完时留下的结论
        self.waiting = False
        self._mail: List[AgentMessage] = []

    # ── 告诉模型的 ──────────────────────────────────────────────

    def intro(self) -> str:
        """接在系统提示词后面:同事是谁、各自在做什么。一个人干时为空。"""
        others = [d for d in self.crew.desks.values() if d is not self]
        if not others:
            return ""
        who = "\n".join(f"- {d.name}:{d.doing}" for d in others)
        return (
            f"\n\n【和你同时在做的同事】你是「{self.name}」。\n{who}\n"
            f"查到对他们有用的、或发现和他们的部分对不上,用 {SEND_TOOL} 告诉他们;非要对方的结果才能往下做时先问,再用 "
            f"{WAIT_TOOL} 等。来信会自动出现在对话里,同事问你的要用 {SEND_TOOL} 回。自己能定的不用问,客套话不用发。{SPEAK}"
        )

    @property
    def tools(self) -> List[Dict[str, Any]]:
        others = [d.name for d in self.crew.desks.values() if d is not self]
        call_in = [_CALL_IN] if self.crew.hire is not None else []
        if not others:
            return call_in
        return [
            _tool(
                SEND_TOOL,
                "给一起干活的同事发一条消息:告诉他你查到的,或者问他。对方已经做完时,当场返回他的结论。",
                {
                    "to": {"type": "string", "enum": [*others, "all"], "description": "发给谁;all 是所有还在做的"},
                    "text": {"type": "string", "description": "要说的话。对方看不到你的对话,把必要的内容写全"},
                },
                ["to", "text"],
            ),
            _tool(
                WAIT_TOOL,
                "停下来等同事的消息或他们做完。没有它就没法往下做时才用。",
                {"for_what": {"type": "string", "description": "在等谁的什么"}},
                ["for_what"],
            ),
            *call_in,
        ]

    # ── 用工具 ──────────────────────────────────────────────────

    def handles(self, tool: str) -> bool:
        return tool in (SEND_TOOL, WAIT_TOOL, CALL_TOOL)

    async def dispatch(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if tool == WAIT_TOOL:
            return await self._wait()
        if tool == CALL_TOOL:
            return await self._call_in(args)
        return await self._send(str(args.get("to") or ""), _clip(args.get("text")))

    async def _send(self, to: str, text: str) -> Dict[str, Any]:
        if not text:
            return {"success": False, "error": "text 不能为空"}
        others = {n: d for n, d in self.crew.desks.items() if d is not self}
        if to != "all" and to not in others:
            return {"success": False, "error": f"没有叫「{to}」的同事;有:{'、'.join(others)},或 all"}
        self.crew.log.append({"from": self.name, "to": to, "text": text})
        if to != "all" and others[to].outcome is not None:
            return {"success": True, "result": f"「{to}」已经做完、不会再回话了。他的结论:\n{others[to].outcome}"}
        targets = self.crew.working(but=self.name) if to == "all" else [others[to]]
        for desk in targets:
            await self.crew.post(self, desk, "note", text)
        if not targets:
            return {"success": True, "result": "没有人还在做,没有发出去"}
        return {"success": True, "result": f"已送到:{'、'.join(d.name for d in targets)}。他们下一步动手前会看到"}

    async def _call_in(self, args: Dict[str, Any]) -> Dict[str, Any]:
        part = {k: str(args.get(k) or "").strip() for k in ("title", "description", "role")}
        if self.crew.hire is None:
            return {"success": False, "error": "这个小组不能加人,把自己这一份做完"}
        if not (part["title"] and part["description"]):
            return {"success": False, "error": "title 和 description 都要写"}
        there = set(self.crew.desks)
        out = self.crew.hire(part)
        for name in set(self.crew.desks) - there:
            for desk in self.crew.working(but=self.name):
                if desk.name != name:
                    await self.crew.post(self.crew.desks[name], desk, "joined", self.crew.desks[name].doing)
        return out

    async def _wait(self) -> Dict[str, Any]:
        if not (self._mail or self.crew.bus.pending(self.agent_id)):
            others = self.crew.working(but=self.name)
            if not others:
                return {"success": True, "result": "其他人都做完了,不会再有新消息。用手上有的往下做"}
            if all(d.waiting and not self.crew.bus.pending(d.agent_id) for d in others):
                return {
                    "success": True,
                    "result": "其他人也都在等消息,没有人会先开口。用手上有的往下做,或先把你有的告诉他们",
                }
            self.waiting = True
            try:
                msg = await self.crew.bus.receive(self.agent_id, timeout=MAX_WAIT_S)
            finally:
                self.waiting = False
            if msg is None:
                return {"success": True, "result": f"等了 {MAX_WAIT_S:.0f} 秒没有消息。用手上有的往下做"}
            self._mail.append(msg)
        return {"success": True, "result": "来消息了,在下面"}

    # ── 收信、收工 ──────────────────────────────────────────────

    def inbox(self, closing: bool = False) -> str:
        """现有来信拼成一段给模型看的话,没有就是空串。

        ``closing``:正要交卷。这时只有别人专门对他说的话才值得再想一轮,同事做完的通知不算。
        """
        self._mail += self.crew.bus.drain(self.agent_id)
        if closing and not any(m.msg_type == "note" for m in self._mail):
            return ""
        says = {"task_result": "做完了,他的结论", "joined": "刚被叫来帮忙,他做的是"}
        lines = [f"「{m.payload.get('from')}」{says.get(m.msg_type, '说')}:{m.payload.get('text')}" for m in self._mail]
        self._mail = []
        if not lines:
            return ""
        tail = "\n\n看完这些再决定:该回的用 crew__send 回,结论要改就改,然后给出你的完整结论。" if closing else ""
        return "[同事来信]\n" + "\n\n".join(lines) + tail

    async def leave(self, outcome: str, ok: bool = True) -> None:
        """这个人做完了:结论留在桌上,也送到还在干的人手里。"""
        if self.outcome is not None:
            return
        self.outcome = _clip(outcome) if ok and outcome else f"没做成:{_clip(outcome) or '没有结论'}"
        for desk in self.crew.working(but=self.name):
            await self.crew.post(self, desk, "task_result", self.outcome)


def _tool(name: str, about: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": required}
    return {"type": "function", "function": {"name": name, "description": about, "parameters": schema}}


_CALL_IN = _tool(
    CALL_TOOL,
    "再叫一个人来接一份活,他和你同时做,做完结论自动送到你那里。你这一份比想的大、里面有一块能单独交出去时用;"
    "自己几步就能做完的、要一步扣一步跟着你做的,不要叫。",
    {
        "title": {"type": "string"},
        "description": {
            "type": "string",
            "description": "这一份要做什么、交出什么。他看不到你的对话,你已经查到的也写上。" + SPEAK,
        },
        "role": {"type": "string", "enum": list(SPECIALIST_ROLE_NAMES)},
    },
    ["title", "description"],
)

__all__ = ["CALL_TOOL", "AgentMessage", "AgentMessageBus", "Crew", "Desk", "SEND_TOOL", "WAIT_TOOL", "get_message_bus"]
