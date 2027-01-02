"""core/llm_trouble.py — 模型接口出毛病时怎么办:等一等再问、换下一家,还是告诉人。

四条传输(``core/llm_adapters.py``)和选路(``core/multi_llm_router.py``)都问这里,规矩只有一份:

* **还有别家能顶上**(:func:`backed`):不久等。卡住不回话的早点换,限流超过几秒就换。
* **只有这一家**:耐心一点。对方说多久再来就等多久(有上限),闪断了再连。
* **没说完的、空的不算回答**(:class:`NotWhole` / :class:`Blank`)。
* **等也没用的不重发**:钥匙不对、额度用完;这家先歇着(:func:`rest_for`),别每句话都去撞一次。
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx

logger = logging.getLogger("Galaxy.LLMRouter")

#: 过一会儿再问可能就好的状态码(529 是 Claude 的「现在太忙」)
PASSING = frozenset({408, 429, 500, 502, 503, 504, 529})
#: 限流时最多等多久(秒):有别家 / 只有这一家
WAIT_WITH_BACKUP_S, WAIT_ALONE_S = 3.0, 60.0
#: 有别家时,逐字输出中间最多停多久(秒)就换
SILENT_WITH_BACKUP_S = 30.0
#: 人说完话在等着听:本机的模型这么久(秒)还没出第一个字,有别家就换;这家接下来这么久(秒)说话先不找它
FIRST_WORD_S, TALK_ELSEWHERE_S = 6.0, 600.0
#: 钥匙不对、额度用完的,隔这么久(秒)再试;限流的歇到对方说的时候,最多歇这么久
REST_S, MAX_REST_S = 600.0, 3600.0

QUOTA, KEY, LIMITED, OFFLINE, SLOW = "quota", "key", "limited", "offline", "slow"
BLANK, LATE, OTHER = "blank", "late", "other"
SAY = {
    QUOTA: "额度用完了",
    KEY: "钥匙不对或没有权限",
    LIMITED: "被限流",
    OFFLINE: "连不上",
    SLOW: "太久没有回话",
    BLANK: "回答是空的",
    LATE: "说话时出第一个字太慢",
    OTHER: "出错了",
}
_NO_MONEY = (
    "insufficient_quota",
    "insufficient balance",
    "insufficient_balance",
    "credit balance",
    "exceeded your current quota",
)

#: 这一次问的时候,后面还有没有别家能顶上(选路时设)
backed: ContextVar[bool] = ContextVar("llm_backed", default=False)


class NotWhole(RuntimeError):
    """流断在半路:已经收到的不能当成说完了。"""


class Blank(RuntimeError):
    """正常收尾,但既没有话也没有工具调用。"""


class NoWordYet(RuntimeError):
    """人在等着听,它一直没出第一个字。"""


async def first_word(call: Awaitable[Any], sink: Any) -> Any:
    """等这一次回答,但第一个字要在 :data:`FIRST_WORD_S` 里出来;出来了就不再催。"""
    answering = asyncio.ensure_future(call)
    try:
        until = time.monotonic() + FIRST_WORD_S
        while not sink.chars and time.monotonic() < until:
            if (await asyncio.wait({answering}, timeout=0.1))[0]:
                break
        else:
            if not sink.chars:
                raise NoWordYet(f"{FIRST_WORD_S:.0f} 秒没出第一个字")
        return await answering
    finally:
        answering.cancel()


def _said(resp: Any) -> str:
    try:
        return str(resp.text).lower()
    except Exception:  # noqa: BLE001 —— 流式响应没读过正文
        return ""


def kind_of(exc: BaseException) -> str:
    """哪一类毛病。"""
    if isinstance(exc, Blank):
        return BLANK
    if isinstance(exc, NoWordYet):
        return LATE
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 402 or (code in (400, 403, 429) and any(w in _said(exc.response) for w in _NO_MONEY)):
            return QUOTA
        return {401: KEY, 403: KEY, 429: LIMITED}.get(code, OTHER)
    if isinstance(exc, httpx.ConnectTimeout) or (
        isinstance(exc, httpx.TransportError) and not isinstance(exc, httpx.TimeoutException)
    ):
        return OFFLINE
    return SLOW if isinstance(exc, httpx.TimeoutException) else OTHER


def asked_to_wait(resp: Any) -> Optional[float]:
    """对方说的「过多久再来」(秒);没说返回 ``None``。"""
    raw = str((getattr(resp, "headers", None) or {}).get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(raw).timestamp() - time.time())
        except (TypeError, ValueError):
            return None


def _pause(exc: BaseException, attempt: int, base: float) -> Optional[float]:
    """再问一次之前等多久;``None`` = 再问也没用,或者要等的太久。"""
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code not in PASSING or kind_of(exc) == QUOTA:
            return None
        asked = asked_to_wait(exc.response)
        if asked is not None:
            return asked if asked <= (WAIT_WITH_BACKUP_S if backed.get() else WAIT_ALONE_S) else None
    elif backed.get() and (isinstance(exc, httpx.TimeoutException) or attempt):
        return None  # 卡住的不等第二遍;闪断的再连一次就够
    return base * (2**attempt)


async def insist(
    send: Callable[[], Awaitable[Any]],
    *,
    name: str,
    tries: int,
    base: float,
    once: Callable[[Exception], bool],
    log: Any,
) -> Any:
    """把 *send* 发出去,一时的毛病自己再试;``once(exc)`` 为真的(还在算、还在想)不再发。"""
    for attempt in range(tries + 1):
        try:
            resp = await send()
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            pause = None if attempt == tries or once(exc) else _pause(exc, attempt, base)
            if pause is None:
                raise
            log.warning("%s %s(%s),%.1f 秒后再问(%d/%d)", name, SAY[kind_of(exc)], exc, pause, attempt + 1, tries + 1)
            await asyncio.sleep(pause)


async def before_asking_whole(exc: Exception) -> None:
    """逐字输出没成,改要整段之前:再问也没用的、卡住的照原样抛;限流的先等。"""
    if isinstance(exc, httpx.TimeoutException):
        raise exc
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code != 400:  # 400 多半是不收流式的参数
        pause = _pause(exc, 0, 0.0)
        if pause is None:
            raise exc
        await asyncio.sleep(pause)


def silence_limit(limit: Any) -> dict:
    """逐字输出时的时限参数:还有别家能顶上就早点换。*limit* 是这家平时的时限(秒)。"""
    if not backed.get() or not isinstance(limit, (int, float)) or limit <= SILENT_WITH_BACKUP_S:
        return {}
    return {"timeout": httpx.Timeout(limit, read=SILENT_WITH_BACKUP_S)}


def must_say_something(response: Any) -> Any:
    """空的回答不算数。字数上限太小、全用在想上的除外:那不是这家的毛病,换谁都一样。"""
    if (response.content or "").strip() or response.tool_calls or response.provider == "none":
        return response
    raw = response.raw_response if isinstance(response.raw_response, dict) else {}
    ends = {raw.get("stop_reason"), raw.get("done_reason"), (raw.get("incomplete_details") or {}).get("reason")}
    ends |= {c.get("finish_reason") for c in raw.get("choices") or [] if isinstance(c, dict)}
    if ends & {"length", "max_tokens", "max_output_tokens"}:
        return response
    raise Blank(SAY[BLANK])


def rest_for(exc: BaseException) -> float:
    """这家该歇多久(秒);0 = 不用歇。"""
    kind = kind_of(exc)
    if kind in (QUOTA, KEY):
        return REST_S
    if kind == LIMITED:
        return min(asked_to_wait(exc.response) or 0.0, MAX_REST_S)  # type: ignore[attr-defined]
    return 0.0


def someone_ready(router: Any, candidates: List[str], besides: str) -> bool:
    """后面的候选里,除了 *besides* 还有没有别家此刻能问的。"""
    names = {c.split(":", 1)[0] for c in candidates} - {besides}
    ready = [router.circuit_breakers.get(n) for n in names if n in router.adapters]
    return any(cb is None or (cb.state != "open" and time.time() >= cb.rests_until) for cb in ready)


class ProviderCircuitBreaker:
    """
    提供商级别断路器

    状态：CLOSED → OPEN → HALF_OPEN → CLOSED
    - CLOSED: 正常调用
    - OPEN: 连续失败达到阈值，拒绝调用，等待恢复
    - HALF_OPEN: 恢复期，允许少量试探性调用
    """

    def __init__(
        self, name: str, failure_threshold: int = 5, recovery_timeout: float = 60.0, half_open_max_calls: int = 2
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls

        self._consecutive_failures = 0
        self._state = "closed"  # closed, open, half_open
        self._last_failure_time = 0.0
        self._half_open_calls = 0
        self.rests_until = 0.0  # 限流、额度用完、钥匙不对:歇到这时候,期间有别家就不去撞(core/llm_trouble.py)

    @property
    def state(self) -> str:
        if self._state == "open":
            # 检查是否应该进入半开状态
            if time.time() - self._last_failure_time >= self.recovery_timeout:
                self._state = "half_open"
                self._half_open_calls = 0
                logger.info(f"断路器 [{self.name}] OPEN → HALF_OPEN (尝试恢复)")
        return self._state

    def allow_request(self) -> bool:
        """是否允许请求通过"""
        s = self.state
        if s == "closed":
            return True
        if s == "half_open":
            return self._half_open_calls < self.half_open_max_calls
        return False  # open

    def record_success(self):
        """记录成功调用"""
        self.rests_until = 0.0
        if self._state == "half_open":
            self._consecutive_failures = 0
            self._state = "closed"
            logger.info(f"断路器 [{self.name}] HALF_OPEN → CLOSED (恢复成功)")
        else:
            self._consecutive_failures = 0

    def record_failure(self):
        """记录失败调用"""
        self._consecutive_failures += 1
        self._last_failure_time = time.time()

        if self._state == "half_open":
            self._half_open_calls += 1
            if self._half_open_calls >= self.half_open_max_calls:
                self._state = "open"
                logger.warning(f"断路器 [{self.name}] HALF_OPEN → OPEN (恢复失败)")
        elif self._consecutive_failures >= self.failure_threshold:
            self._state = "open"
            logger.warning(f"断路器 [{self.name}] CLOSED → OPEN " f"(连续 {self._consecutive_failures} 次失败)")

    def to_dict(self) -> Dict:
        return {
            "state": self.state,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self.failure_threshold,
            "recovery_timeout": self.recovery_timeout,
        }


__all__ = [
    "Blank",
    "NoWordYet",
    "NotWhole",
    "ProviderCircuitBreaker",
    "SAY",
    "asked_to_wait",
    "backed",
    "before_asking_whole",
    "first_word",
    "insist",
    "kind_of",
    "must_say_something",
    "rest_for",
    "silence_limit",
    "someone_ready",
]
