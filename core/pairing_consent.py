"""新设备第一次配对,要人在电脑上点一下才算数(所有者的决定)。

配对码 / 链接只证明「有人看到了电脑上那张邀请」,不证明是主人同意的。所以设备来领令牌时先挂着,电脑面板
(和岛)弹出「让「某某」接入」,点了「接入」才登记成 ``trusted``、发令牌;点了「不接入」、或 :data:`ASK_S` 秒没人点,
就不接。信任级别只由这一下决定,设备自己说自己可信不算。

- 设备那边:还没人点时每次请求最多挂 :data:`HOLD_S` 秒就先回「在等电脑上点」,设备拿**同一个码**接着问。
  回包丢了也一样再问一次,拿到的是同一个结果。
- 一张邀请只给一台设备用一次:短码和链接是同一张,用了哪个另一个也作废。
- **同一个 Wi-Fi 里的设备可以不用码**(:meth:`PairingConsent.start_nearby`):它自己带一串随机数来请求,电脑给这次请求
  出一个四位数,两边屏幕上都显示,对得上才点。没有码就没有任何凭据,所以这条路**每次都问**,说自己以前接过也一样。
- 凭码来的、以前点过、现在还可信的设备重新配对不再问;被拉黑的不给接。
- 智能体替你远程装客户端时(core/device_onboarding/join_paths.py)动手之前就问过了,那张邀请不再问第二遍。
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

ASK_S = 300.0
#: 比三个客户端的请求超时(15 秒)短
HOLD_S = 8.0
#: 没带码来请求的,同时最多挂几台:再多就不是主人在接设备,是有人在刷
MAX_NEARBY = 3
#: 有了结果以后再留这么久:设备没收到回包时还能拿同一个码再问到
KEEP_S = 120.0


async def ask_person(name: str, device_type: str, device_id: str, source: str, number: str = "") -> Tuple[bool, str]:
    """在电脑上问。返回(点了接入没有,为什么)。*number*:那台设备屏幕上此刻显示的数字。"""
    from core.approval_gate import ask_on_desktop

    check = f"。它屏幕上显示的是 {number} 才点" if number else ""
    outcome = await ask_on_desktop(
        f"让「{name}」接入(以后能和这台电脑互相派活、共享对话){check}",
        verb="接入",
        key=f"pair:{device_id}",
        target=" · ".join(x for x in (device_type, device_id, f"来自 {source}" if source else "") if x),
        wait_s=ASK_S,
    )
    return outcome.approved, outcome.reason


class Ask:
    """一台设备的一次配对:问人的那一下,和问完以后给它的那份回答。"""

    def __init__(
        self, card: Any, question: Optional[Awaitable[Tuple[bool, str]]], *, number: str = "", source: str = ""
    ) -> None:
        self.card = card
        #: 两边核对的数字与来源地址;只有不带码来的才有
        self.number = number
        self.shown = False
        self.source = source
        self.ends_at = time.time() + ASK_S + KEEP_S
        self._answer = asyncio.ensure_future(question) if question is not None else None
        self._reply: Optional[Any] = None
        self._replying = asyncio.Lock()

    async def answer(self, hold_s: float) -> Optional[Tuple[bool, str]]:
        """点了没有;这么久还没人点就是 ``None``。"""
        if self._answer is None:
            return True, ""
        done, _ = await asyncio.wait({self._answer}, timeout=hold_s)
        if self._answer.cancelled():
            return False, "这台设备又重新请求了一次,以新的那次为准"
        return self._answer.result() if done else None

    @property
    def waiting(self) -> bool:
        return self._answer is not None and not self._answer.done()

    def drop(self) -> None:
        """不等了:电脑上那一问也一起收掉。"""
        if self._answer is not None:
            self._answer.cancel()

    async def reply(self, make: Callable[[], Awaitable[Any]]) -> Any:
        """登记、发令牌只做一次;同一台设备再问,给同一份。"""
        async with self._replying:
            if self._reply is None:
                self._reply = await make()
                self.ends_at = time.time() + KEEP_S
            return self._reply


class PairingConsent:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._asks: Dict[Tuple[str, str], Ask] = {}
        self._used: Dict[str, float] = {}
        self._agreed: Dict[str, float] = {}

    def find(self, proof: str, device_id: str) -> Optional[Ask]:
        """这台设备拿这个码 / 链接来问过没有。"""
        now = time.time()
        with self._lock:
            self._asks = {k: a for k, a in self._asks.items() if a.ends_at > now}
            return self._asks.get((proof, device_id))

    def take_invitation(self, card: Any) -> bool:
        """用掉这张邀请;已经用过了返回 False。"""
        now = time.time()
        with self._lock:
            self._used = {n: t for n, t in self._used.items() if t > now}
            if card.nonce in self._used:
                return False
            self._used[card.nonce] = card.expires_at or now + 86400.0
            return True

    def start(self, proof: str, device_id: str, card: Any, *, name: str, device_type: str, source: str) -> Ask:
        """开始问人。不用问的(以前点过、动手前问过)直接就是同意。"""
        from core.peer_trust import TrustLevel, trust_of

        agreed = self._agreed.pop(card.nonce, 0.0) > time.time()
        known = trust_of(device_id) is TrustLevel.TRUSTED
        ask = Ask(card, None if agreed or known else ask_person(name, device_type, device_id, source))
        with self._lock:
            self._asks[(proof, device_id)] = ask
        return ask

    def start_nearby(
        self, secret: str, device_id: str, card: Any, *, name: str, device_type: str, source: str
    ) -> Optional[Ask]:
        """同一个 Wi-Fi 里没带码来的:出一个数字给两边核对,一定问人。挂着的已经太多就返回 ``None``。"""
        with self._lock:
            mine = [a for a in self._asks.values() if a.waiting and a.number and a.source == source]
            others = [a for a in self._asks.values() if a.waiting and a.number and a.source != source]
        for old in mine:  # 同一台设备重新点了一次「连接」:只留最新的一问
            old.drop()
        if len(others) >= MAX_NEARBY:
            return None
        number = f"{secrets.randbelow(9000) + 1000}"
        ask = Ask(card, ask_person(name, device_type, device_id, source, number), number=number, source=source)
        with self._lock:
            self._asks[(secret, device_id)] = ask
        return ask

    def agreed(self, card: Any) -> None:
        """这张邀请人已经点过头了(远程安装动手之前问的那一下)。"""
        self._agreed[card.nonce] = card.expires_at


_consent: Optional[PairingConsent] = None


def get_pairing_consent() -> PairingConsent:
    global _consent
    if _consent is None:
        _consent = PairingConsent()
    return _consent


def reset_pairing_consent() -> None:
    """测试用。"""
    global _consent
    _consent = None


__all__ = ["HOLD_S", "ask_person", "get_pairing_consent", "reset_pairing_consent"]
