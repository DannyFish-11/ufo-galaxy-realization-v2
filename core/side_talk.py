"""一边做事、一边说话;一趟做不完,自己接着做下一趟。

同一段对话原来严格一件一件来:你交代了一件要做十分钟的事,再说一句「在吗」也得等它做完;面板那头等满 90 秒还会把
正在做的事掐掉。这里只管两件事,别的都用现成的:

**再说一句。** 前面那件已经动手了(调过工具),新来的这句就不排它后面:

* 是对那件事改口 / 叫停 —— 当场转过去(:mod:`core.change_of_mind`;怎么判与实时语音同一处);
* 其余的在旁边另起一趟马上回答,并且知道后台在做什么、做到哪了。本机有两个模型时,闲聊归说话的那台。

还只是在想、没动手的不算,照旧排队:两句闲聊连着发,不必多问一次模型。

**一趟做不完。** 轮数或时间用完而事情没完,带着进度接着做下一趟,直到做完、你叫停,或者卡住(一整趟没有一步是新的)。
断电了也接得上,步骤记在 :mod:`core.carry_on` 的同一笔里。前台没法一直等的(手表、手机上问的),先把这一趟说给他,
剩下的转后台,做完告诉他。

**模型断了。** 配了云端而云端此刻全断(或者开着「只用本地模型」而本地的还没起来):当场照实说,他说的留着,通了自动接着办。
隔一会儿试一次;设置里换了 key、扳了总闸,马上就试(:func:`model_may_be_back`)。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, List, Optional, Set

from core import carry_on, change_of_mind, presence_stop
from core.anticipatory_context import strip_appended_annotations
from core.routing_tail import talking_aside

logger = logging.getLogger("Galaxy.SideTalk")

#: 一件事自己最多连着做这么多趟(每趟最多 20 轮);到了先停下来问你
MAX_STRETCHES = 40
#: 改口以后这么久(秒)还没听进去(正卡在一个长步骤里),就停掉、带着改口重新做
HEAR_WITHIN_S = 10.0
#: 模型连不上(断网、厂商抖一下、本地模型重启):隔这么久(秒)再接着试,他交代的事按最后那个间隔一直等下去;
#: 一个模型都没配、或到点自己来做的事,连着这么多次都不行就算了
OUTAGE_WAITS_S = (5.0, 30.0, 120.0, 300.0, 600.0)
MODEL_GONE = "模型连不上"
#: 前台等够了但回答正在往外流:最近这么久(秒)内还出过字就让它说完
FLOWING_S = 15.0
#: 在实时语音里交代的事,自己有一条会话;在面板上问起、叫停也认得
_BY_VOICE = frozenset({"voice", "voice_wake", "voice_duplex", "device_call"})
#: 整句就这么说的才算,不必问模型
_STOP_WORDS = frozenset({"停", "停下", "停下来", "停止", "先停下", "别做了", "不用做了", "不要做了", "取消", "stop"})
_STOPPED = (
    "你同时在后台做着的事:\n{doing}\n他这句是叫停,已经替他停下了"
    "(停的那一刻正在做的那一步可能已经做了)。告诉他停了就行,别接着做。"
)

_KEPT = "(你说的我留着,通了就接着办,办完告诉你。)"

_turn: "contextvars.ContextVar[Optional[Turn]]" = contextvars.ContextVar("galaxy_side_talk_turn", default=None)
_front: "contextvars.ContextVar[Optional[Front]]" = contextvars.ContextVar("galaxy_side_talk_front", default=None)
#: 转到后台的那一趟从这里接:(上一趟, 上一趟交代的话)
_goes_on: "contextvars.ContextVar[Optional[tuple]]" = contextvars.ContextVar("galaxy_side_talk_goes_on", default=None)
#: 设备上这一句的编号(:func:`from_message`):进度带着它回去,那台设备要停也凭它
_message: "contextvars.ContextVar[str]" = contextvars.ContextVar("galaxy_side_talk_message", default="")
_turns: List["Turn"] = []
_background: Set["asyncio.Future[Any]"] = set()


def _spawn(coro: Awaitable[Any]) -> None:
    """另起一件事:不带着这一趟的上下文(那是上一件的)。"""
    task = contextvars.Context().run(asyncio.ensure_future, coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


class Turn:
    """人交代的一件事,从排队到做完。"""

    def __init__(self, entry: Dict[str, Any]) -> None:
        from core.presence_line import AGENT_AUTONOMOUS_SOURCES, SPOKEN_SOURCES

        self.entry = entry
        self.session_id: str = entry["session_id"]
        self.lane = self.session_id
        self.said = strip_appended_annotations(str(entry["message"])).strip()  # 他说的,不带机器附的画面说明
        self.words = " ".join(self.said.split())[:200]
        self.spoken = entry["source"] in SPOKEN_SOURCES
        self.by_itself = entry["source"] in AGENT_AUTONOMOUS_SOURCES
        outer = change_of_mind.current()
        self.managed = outer is not None  # 实时语音交来的:改口、回报都由那边管
        self.his = self.spoken or entry["source"] == carry_on.SOURCE  # 他交代的,不是到点自己来做的
        self.course = outer or change_of_mind.Course()
        self.front = _front.get()
        self.handle = presence_stop.current_request()
        self.started = float(entry["at"])
        self.over = False
        self.changed = asyncio.Event()  # 动手了,或者做完了
        self.loop = asyncio.get_running_loop()
        before, told = _goes_on.get() or (None, "")
        self.stretch: int = before.stretch if before else 1
        self.message: str = before.message if before else _message.get()
        self.pause: float = before.pause if before else 0.0  # 下一趟开始前先等多久
        self.outages: int = before.outages if before else 0  # 模型连着断了几次
        self.waiting: bool = before.waiting if before else False  # 正等模型通
        self._back = asyncio.Event()
        self.only_stop = self.words.strip("。.!！~ ,，").lower() in _STOP_WORDS
        self.acting = bool(before)
        self.notes: List[str] = [told] if told else []
        self._seen: Set[str] = before._seen if before else set()
        if before:
            carry_on.get_unfinished().follow(entry["id"], before.entry, before.seen)
        self.seen = carry_on.seen_now()
        self.why = ""  # 这一趟没做完就停下的原因
        self.given = False  # 让给设备自己做了:说过的话由让的那边记
        self._new = 0

    # ── 做的时候 ─────────────────────────────────────────────────────

    def acts(self) -> None:
        if not self.acting:
            self.acting = True
            self.changed.set()

    def did(self, name: str, args: Any, result: Any) -> None:
        key = f"{name}|{args!r}|{result!r}"
        if isinstance(result, dict) and result.get("success") and key not in self._seen:
            self._seen.add(key)
            self._new += 1

    def progress(self) -> str:
        steps = self.entry["steps"]
        minutes = int((time.time() - self.started) // 60)
        how = f"最近几步:{'、'.join(s['name'] + ' ' + s['how'] for s in steps[-3:])}" if steps else "刚开始"
        how += f";此刻正在{self.course.now}" if self.course.now and not self.waiting else ""
        how += f";{MODEL_GONE},正等它通,通了自己接着做" if self.waiting else ""
        return f"「{self.words}」(交代了 {minutes} 分钟,已经走了 {len(steps)} 步;{how})"

    @property
    def done_for(self) -> bool:
        """做完了,或者已经被叫停、正在收场。"""
        return self.over or bool(self.handle is not None and self.handle.stopped)

    def stop(self, why: str = "asked_to_stop") -> None:
        if self.handle is not None:
            presence_stop.stop_request(self.handle, why)

    # ── 一趟接一趟 ───────────────────────────────────────────────────

    @property
    def goes_on(self) -> bool:
        """这一趟没做完,还会接着做。"""
        if self.why == MODEL_GONE and self.his and not self.only_stop and _worth_waiting():
            return True
        if not self.why or self.stretch >= MAX_STRETCHES or not (self.spoken or self.by_itself):
            return False
        if self.why == MODEL_GONE:
            return self.acting and (self._new > 0 or self.outages < len(OUTAGE_WAITS_S))
        return self._new > 0

    def through(self, dispatch: Callable[..., Awaitable[Dict[str, Any]]]) -> Callable[..., Awaitable[Dict[str, Any]]]:
        """把一次派发变成「做到完」。"""

        async def until_done(**request: Any) -> Dict[str, Any]:
            while True:
                await self._wait()
                if self.waiting:  # 等的时候他可能又说了
                    self.notes = [self._so_far()]
                self.why, self._new, self.pause, self.waiting = "", 0, 0.0, False
                heard = self.course.told
                result = await dispatch(**request)
                if self.why == MODEL_GONE and not self.managed:  # 这一趟里听进去的话没有模型照着做:留给下一趟
                    for said in self.course.words[heard:]:
                        self.also(said)
                    self.course.heard = self.course.told = len(self.course.words)
                more = self._next(result) if isinstance(result, dict) and not result.get("stopped") else ""
                if not more:
                    return result
                self.stretch += 1
                not_begun = self.waiting and not self.entry["steps"] and not self.by_itself
                if not_begun or not (self.front or self.managed or self.by_itself):  # 那头等不了那么久:先说给他
                    said = str(result.get("response") or "") if result.get("success") else ""  # 掐断时那句报错不必给他
                    kept = [t for t in _alive() if t is not self and t.waiting and self._knows(t)]
                    if not_begun and kept:  # 前面已经有一件在等了:跟它一起等,别攒成一串
                        kept[-1].also(self.said)
                    else:
                        self._move_to_background(more)
                    goes_on = _KEPT if not_begun else "(还没做完,我接着在后台做,做完告诉你。)"
                    result["response"] = f"{said}\n\n{goes_on}".strip()
                    result["success"] = True
                    return result
                self.notes = [more]
                logger.info("「%s」接着做第 %d 趟", self.words[:40], self.stretch)

        return until_done

    async def _wait(self) -> None:
        """下一趟开始前等一会儿;在等模型的,一说可能通了就不等了。"""
        if not self.pause:
            return
        self._back.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._back.wait(), self.pause)

    def also(self, said: str) -> None:
        """等模型的时候他又说的:跟这件一起留着。"""
        carry_on.get_unfinished().also(self.entry["id"], said)

    def _so_far(self) -> str:
        if self.waiting and not self.entry["steps"]:
            return carry_on.not_begun(self.entry, MODEL_GONE)
        return carry_on.so_far(self.entry, f"这件事一趟做不完,你已经连着做了 {self.stretch} 趟,现在接着做")

    def _next(self, result: Dict[str, Any]) -> str:
        """这一趟之后还要不要接着做;要的话,交代给下一趟的话。"""
        if not self.managed and self.course.unheard:  # 刚做完他才改口:接着改,别先报一个旧结果
            said = ";".join(self.course.unheard)
            self.course.heard = self.course.told = len(self.course.words)
            return (
                f"这件事你刚做了一趟,结果是:{result.get('response') or '没说'}\n他中途又说:{said}。以这句为准,接着改。"
            )
        if self.why != MODEL_GONE or self._new:
            self.outages = 0
        if self.why == MODEL_GONE and self.only_stop and self.notes:
            result.update(response="停下了。", success=True)  # 已经替他停了,没有模型也说得出这一句
        self.waiting = self.why == MODEL_GONE and self.goes_on
        if self.goes_on:
            if self.waiting:
                self.pause = OUTAGE_WAITS_S[min(self.outages, len(OUTAGE_WAITS_S) - 1)]
                self.outages += 1
            account = str(result.get("response") or "").strip() if result.get("success") else self.why
            carry_on.get_unfinished().note(self.entry["id"], self.entry.get("account", "") if self.waiting else account)
            return self._so_far()
        if self.why and self.acting and (self.spoken or self.by_itself):
            stuck = "这一趟没有一步是新的,像是卡住了" if not self._new else f"已经连着做了 {self.stretch} 趟"
            stuck = "模型一直连不上" if self.why == MODEL_GONE else stuck
            said = f"{result.get('response') or ''}\n\n({stuck},先停在这里。要接着做就跟我说一声。)".strip()
            result.update(response=said, **({} if result.get("success") else {"error": said}))
        return ""

    def _move_to_background(self, told: str) -> None:
        from core.speaking_up import do_and_tell

        async def later() -> None:
            _goes_on.set((self, told))
            await do_and_tell(
                str(self.entry["message"]),
                source=carry_on.SOURCE,
                device_id=self.entry["device_id"],
                session_id=self.session_id,
                about=self.words,
                seen=self.seen,
            )

        _spawn(later())

    # ── 前面有事在做 ─────────────────────────────────────────────────

    def just_stop(self) -> None:
        """他只说了「停下」:当场停,不用先问模型,也不用等那件做到能插话的地方。"""
        if self.managed or not self.only_stop:
            return
        busy = [t for t in _alive() if t is not self and not t.over and self._knows(t)]
        for t in busy:
            t.step_aside()
            t.stop()
        if busy:
            self.notes.append(_STOPPED.format(doing="\n".join(f"- {t.progress()}" for t in busy)))

    def step_aside(self) -> None:
        if self.front is not None:
            self.front.aside = True  # 那一格不用再等:做完会告诉他

    async def find_lane(self) -> None:
        """前面那件动手了就不排它后面,换一条;还没动手的照旧等它。"""
        n = 1
        while not self.managed:
            ahead = [t for t in _alive() if t is not self and t.lane == self.lane and not t.over]
            ahead = ahead if self not in _turns else [t for t in ahead if _turns.index(t) < _turns.index(self)]
            if self not in _turns:
                _turns.append(self)
            if not ahead:
                return
            if any(t.acting for t in ahead):
                n += 1
                self.lane = f"{self.session_id}#{n}"
                continue
            waits = [asyncio.ensure_future(t.changed.wait()) for t in ahead]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waits:
                    w.cancel()

    async def listen(self) -> None:
        """后台有事在做:这句是对它说的就转过去,不是就边做边答。"""
        busy = [t for t in _alive() if t is not self and t.acting and not t.done_for and self._knows(t)]
        if not busy or self.managed or not self.spoken or self.stretch > 1:
            return
        from core.conversation_mainline import recent_lines
        from core.voice_call_agent import _judge

        said = [{"role": str(x.get("role")), "content": str(x.get("text") or "")} for x in recent_lines()]
        verdict = await _judge(self.said, said, [t.words for t in busy])
        busy = [t for t in busy if not t.done_for]
        for t in busy:
            t.step_aside()
        if verdict != "do":
            talking_aside.set(True)
        if not busy:
            return
        doing = "\n".join(f"- {t.progress()}" for t in busy)
        if verdict == "stop":
            for t in busy:
                t.stop()
            self.notes.append(_STOPPED.format(doing=doing))
            return
        elif verdict == "change" and busy[-1].waiting:
            busy[-1].also(self.said)
            now = "他这句是对它说的,已经一起记下了,通了会照着办。答应一声就行,别自己去做。"
        elif verdict == "change":
            busy[-1].course.say(self.said)
            _spawn(_or_start_over(busy[-1]))
            now = f"他这句是对「{busy[-1].words}」改口,已经转过去了,那边会照着改。答应一声就行,别自己去做。"
        else:
            now = "只管答他这一句。他问做到哪了就照上面说;没做完别说做完了。"
        self.notes.append(f"你同时在后台做着别的事(另一趟在做,别重复去做):\n{doing}\n{now}")
        logger.info("一边做事一边说话:%s", verdict or "聊")

    def _knows(self, other: "Turn") -> bool:
        return other.session_id == self.session_id or other.entry["source"] in _BY_VOICE

    def finish(self) -> None:
        self.over = True
        self.changed.set()
        if self in _turns:
            _turns.remove(self)


async def _or_start_over(turn: Turn) -> None:
    """正在做的那一步太长,听不进话:停掉,带着改口重新做。"""
    await asyncio.sleep(HEAR_WITHIN_S)
    if turn.managed or turn.over or turn.waiting or not turn.course.unheard:
        return
    said = ";".join(turn.course.unheard)
    turn.stop(presence_stop.START_OVER)
    turn.stretch += 1
    turn._move_to_background(carry_on.so_far(turn.entry, f"这件事做到一半他又说:{said}。以这句为准,重新来过"))


def _worth_waiting() -> bool:
    """等得来吗:配了云端(此刻断着),或者开着「只用本地模型」(本地的还没起来)。一个模型都没配的不等。"""
    from core.local_brain_policy import has_cloud, local_only
    from core.multi_llm_router import get_llm_router

    return local_only() or has_cloud(get_llm_router().providers)


def model_may_be_back() -> None:
    """路由重新认了一遍模型(换了 key、扳了总闸、本地模型起来了):等着的马上再试。"""
    for t in _alive():
        t._back.set()


def under_way() -> List[str]:
    """他交代了、还在做的事,一件一行。给注意力循环看:开口之前先知道手头已经在忙什么。"""
    try:
        return [f"后台在做 {t.progress()}" for t in _alive() if t.acting and not t.done_for]
    except RuntimeError:  # 不在事件循环里
        return []


def _alive() -> List[Turn]:
    loop = asyncio.get_running_loop()
    return [t for t in _turns if t.loop is loop]


@contextlib.asynccontextmanager
async def turn(lanes: Any, session_id: str, *, control_session_id: str, source: str = "") -> AsyncIterator[tuple]:
    """排进这段对话的车道,轮到了给出 ``(车道, 怎么派发)``。

    没人交代、它自己要做的事走旁边一条:同一段上下文,但你开口时不用排在它后面等它做完。
    """
    from core.presence_line import BACKGROUND_SOURCES

    entry = carry_on.now()
    if source in BACKGROUND_SOURCES:
        session_id = f"{session_id}#own"
    if entry is None or _turn.get() is not None:
        async with lanes.acquire(session_id, control_session_id=control_session_id) as lane:
            yield lane, lambda dispatch: dispatch
        return
    me = Turn(entry)
    me.session_id = me.lane = session_id
    token = _turn.set(me)
    if me.front is not None:
        me.front.turn = me
    try:
        if me.spoken:
            me.just_stop()
            await me.find_lane()
        elif me not in _turns:
            _turns.append(me)
        async with lanes.acquire(me.lane, control_session_id=control_session_id) as lane:
            await me.listen()
            with contextlib.nullcontext() if me.managed else change_of_mind.on_course(me.course):
                yield lane, me.through
    finally:
        me.finish()
        _turn.reset(token)


# ── 别处来问的 ───────────────────────────────────────────────────────────


def notes_now() -> List[str]:
    """这一轮要附给模型的话(后台在做什么、上一趟做到哪),由 :mod:`core.agent.turn` 放进「此刻」。"""
    me = _turn.get()
    return list(me.notes) if me is not None else []


@contextlib.contextmanager
def from_message(message: str) -> Iterator[None]:
    """里面做的是设备上编号为 *message* 的那一句。"""
    token = _message.set(message)
    try:
        yield
    finally:
        _message.reset(token)


def message_now() -> str:
    me = _turn.get()
    return me.message if me is not None else _message.get()


def call_off(message: str) -> bool:
    """设备上按了停止:停掉它编号为 *message* 的那一句,转到后台的也停。返回找到没有。"""
    mine = [t for t in _alive() if t.message == message and not t.done_for]
    for t in mine:
        t.step_aside()
        t.stop(presence_stop.CALLED_OFF)
    return bool(mine)


def let_go(message: str) -> Optional[bool]:
    """设备想自己做编号为 *message* 的那一句:还没动手就让给它,动了手的不让。还没开始的返回 ``None``。"""
    mine = [t for t in _alive() if t.message == message]
    if any(t.acting or t.done_for for t in mine):
        return False
    for t in mine:
        t.given = True
    return call_off(message) or None


def busy_acting(lane: str) -> bool:
    """这条车道上那件已经动手了:再说的话不排它后面。"""
    return any(t.lane == lane and t.acting and not t.over for t in _alive())


def acts() -> None:
    me = _turn.get()
    if me is not None:
        me.acts()


def did(name: str, args: Any, result: Any) -> None:
    me = _turn.get()
    if me is not None:
        me.did(name, args, result)


def not_finished(why: str) -> None:
    """对着人说话的那条循环:没自然说完就停了(轮数用完 / 时间到)。"""
    me = _turn.get()
    if me is not None:
        me.why = why


def keeps(role: str) -> bool:
    """这一趟的话要不要记进对话:让给设备做的已经记了;接着做的那几趟,他的原话记过一次,中间的交代也不必每趟都留。"""
    me = _turn.get()
    if me is None:
        return True
    if me.given:
        return False
    return me.stretch == 1 or role == "assistant" and not me.goes_on


# ── 前台等着的那一格 ─────────────────────────────────────────────────────


class Front:
    """面板上正等着这一轮的那一格:等到什么时候、等不住了怎么办。"""

    def __init__(self, wait_s: float) -> None:
        self.wait_s = wait_s
        self._until = time.monotonic() + wait_s
        self._spoke_at = float("-inf")
        self.turn: Optional[Turn] = None
        self.aside = False  # 他已经说起别的了
        self.left = False

    @contextlib.contextmanager
    def waiting(self) -> Iterator[None]:
        token = _front.set(self)
        try:
            yield
        finally:
            _front.reset(token)

    def passing(self, put: Callable[[Any], None]) -> Callable[[Any], None]:
        def put_on(frame: Any) -> None:
            self._spoke_at = time.monotonic()
            put(frame)

        return put_on

    def done_waiting(self) -> bool:
        now = time.monotonic()
        return self.aside or (now >= self._until and now - self._spoke_at > FLOWING_S)

    def leave(self, task: "asyncio.Future[Any]", *, aloud: bool) -> List[Dict[str, Any]]:
        """不等了,给面板收尾的帧。那一趟转到后台、完了告诉他;连排都没排进去的,照旧停掉报错。"""
        if self.turn is None:
            task.cancel()
            logger.error("chat_stream 超时(%.0fs)——终止本轮并收流", self.wait_s)
            why = "请在「模型」tab 配置可用的 API Key 或本地 Ollama 后重试。"
            return [{"type": "error", "error": f"响应超时（{int(self.wait_s)}s 未返回）。{why}"}]
        self.left = True
        _spawn(self._tell(task, self.turn, aloud))
        said = "这件事我在后台接着做,你可以继续跟我说别的;做完告诉你,要停就说「停下」。"
        if not self.turn.acting:
            said = "我还没想好(模型有点慢),想好了告诉你;你可以先说别的。"
        sid = self.turn.session_id
        return [
            {"type": "meta", "session_id": sid, "model": "", "runtime_session_id": ""},
            {
                "type": "done",
                "success": True,
                "response": said,
                "intent": "chat",
                "session_id": sid,
                "background": True,
            },
        ]

    async def _tell(self, task: "asyncio.Future[Any]", turn: Turn, aloud: bool) -> None:
        from core.speaking_up import tell_outcome

        try:
            out = await task
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 — 没做成也要说
            out = {"success": False, "error": str(exc)}
        await tell_outcome(out, source=str(turn.entry["source"]), about=turn.words, aloud=aloud)


__all__ = [
    "Front",
    "MODEL_GONE",
    "acts",
    "busy_acting",
    "call_off",
    "did",
    "from_message",
    "keeps",
    "let_go",
    "message_now",
    "model_may_be_back",
    "not_finished",
    "notes_now",
    "turn",
]
