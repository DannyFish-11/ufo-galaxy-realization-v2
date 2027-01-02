"""鼠标和键盘:用 Windows 的 SendInput 真的按下去。

``SendInput`` 收下几个就返回几。结构体的样子差一点它就一个都不收,也不报错 —— 所以每次都对一下数,
没收下的照实说没做成(:meth:`InputSimulator._send` 抛 ``OSError``),不能让上面以为做了。
"""

from __future__ import annotations

import ctypes
import logging
import time
from ctypes import Structure, Union, c_long, c_size_t, c_ulong, c_ushort, sizeof
from typing import Any, Dict, FrozenSet, List, Optional

logger = logging.getLogger(__name__)


class MOUSEINPUT(Structure):
    _fields_ = [
        ("dx", c_long),
        ("dy", c_long),
        ("mouseData", c_ulong),
        ("dwFlags", c_ulong),
        ("time", c_ulong),
        ("dwExtraInfo", c_size_t),
    ]


class KEYBDINPUT(Structure):
    _fields_ = [
        ("wVk", c_ushort),
        ("wScan", c_ushort),
        ("dwFlags", c_ulong),
        ("time", c_ulong),
        ("dwExtraInfo", c_size_t),
    ]


class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class _Either(Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(Structure):
    _fields_ = [("type", c_ulong), ("union", _Either)]


INPUT_MOUSE, INPUT_KEYBOARD = 0, 1

KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 0x0001, 0x0002, 0x0004, 0x0008

MOUSEEVENTF_MOVE, MOUSEEVENTF_WHEEL = 0x0001, 0x0800
#: 坐标按所有显示器拼起来的那一整块算
MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x8000, 0x4000
#: 哪个键 → (按下, 松开)
_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}

#: 滚轮滚一格,Windows 记多少
WHEEL_NOTCH = 120

#: 按键的名字(不分大小写,去掉空格、下划线、连字符)→ 虚拟键码。同一个键有几种叫法的都认。
_KEYS: Dict[str, int] = {
    **dict.fromkeys(("backspace", "back"), 0x08),
    "tab": 0x09,
    **dict.fromkeys(("enter", "return"), 0x0D),
    "shift": 0x10,
    **dict.fromkeys(("ctrl", "control"), 0x11),
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    **dict.fromkeys(("esc", "escape"), 0x1B),
    **dict.fromkeys(("space", "spacebar"), 0x20),
    **dict.fromkeys(("pageup", "pgup", "prior"), 0x21),
    **dict.fromkeys(("pagedown", "pgdn", "pgdown", "next"), 0x22),
    "end": 0x23,
    "home": 0x24,
    **dict.fromkeys(("left", "arrowleft", "leftarrow"), 0x25),
    **dict.fromkeys(("up", "arrowup", "uparrow"), 0x26),
    **dict.fromkeys(("right", "arrowright", "rightarrow"), 0x27),
    **dict.fromkeys(("down", "arrowdown", "downarrow"), 0x28),
    **dict.fromkeys(("printscreen", "prtsc"), 0x2C),
    **dict.fromkeys(("insert", "ins"), 0x2D),
    **dict.fromkeys(("delete", "del"), 0x2E),
    **dict.fromkeys(("win", "windows", "super", "meta", "cmd"), 0x5B),
    **dict.fromkeys(("menu", "apps", "contextmenu"), 0x5D),
    **{f"f{n}": 0x6F + n for n in range(1, 25)},
}
#: 键盘上「扩展」的那几个:不说明白,数字锁定开着时会被当成小键盘上的
_EXTENDED: FrozenSet[int] = frozenset({*range(0x21, 0x29), 0x2C, 0x2D, 0x2E, 0x5B, 0x5D})
_SHIFT = 0x10


class InputSimulator:
    """一双手。做成了返回 ``True``;系统没收下、按键认不出返回 ``False``。"""

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        for name in ("GetForegroundWindow", "WindowFromPoint", "GetAncestor"):  # 窗口号说全了,不截成 32 位
            getattr(self.user32, name).restype = c_size_t
        self.user32.WindowFromPoint.argtypes = [POINT]
        self.user32.GetAncestor.argtypes = [c_size_t, c_ulong]

    # ── 往系统里送 ────────────────────────────────────────────────────────

    def _send(self, *events: INPUT) -> None:
        batch = (INPUT * len(events))(*events)
        taken = self.user32.SendInput(len(events), batch, sizeof(INPUT))
        if taken != len(events):
            raise OSError(f"系统只收下 {taken}/{len(events)} 个,错误码 {ctypes.get_last_error()}")  # type: ignore[attr-defined]

    def _try(self, what: str, do: Any) -> bool:
        try:
            do()
            return True
        except (OSError, ValueError) as exc:
            logger.warning("%s没做成: %s", what, exc)
            return False

    @staticmethod
    def _mouse(flags: int, data: int = 0, dx: int = 0, dy: int = 0) -> INPUT:
        event = INPUT(type=INPUT_MOUSE)
        event.union.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
        return event

    @staticmethod
    def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
        event = INPUT(type=INPUT_KEYBOARD)
        event.union.ki = KEYBDINPUT(vk, scan, flags | (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED else 0), 0, 0)
        return event

    # ── 鼠标 ──────────────────────────────────────────────────────────────

    def point_at(self, x: int, y: int) -> None:
        left, top, width, height = (self.user32.GetSystemMetrics(n) for n in (76, 77, 78, 79))
        dx, dy = (round((v - v0) * 65535 / max(1, size - 1)) for v, v0, size in ((x, left, width), (y, top, height)))
        self._send(self._mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, dx=dx, dy=dy))

    def _go_to(self, x: int, y: int) -> None:
        self.point_at(x, y)
        time.sleep(0.05)

    def move_mouse(self, x: int, y: int) -> bool:
        return self._try("移动鼠标", lambda: self._go_to(x, y))

    def click(
        self, x: Optional[int] = None, y: Optional[int] = None, button: str = "left", double: bool = False
    ) -> bool:
        """不给坐标就在鼠标现在的地方点。"""

        def do() -> None:
            if button not in _BUTTONS:
                raise ValueError(f"鼠标没有这个键:{button}")
            if x is not None and y is not None:
                self._go_to(x, y)
            down, up = _BUTTONS[button]
            for _ in range(2 if double else 1):
                self._send(self._mouse(down))
                time.sleep(0.05)
                self._send(self._mouse(up))
                time.sleep(0.05)

        return self._try("点击", do)

    def scroll(self, amount: int, x: Optional[int] = None, y: Optional[int] = None) -> bool:
        """滚轮。``amount`` 正数往上、负数往下,一格是 :data:`WHEEL_NOTCH`;给了坐标就先移过去(滚的是鼠标底下那块)。"""

        def do() -> None:
            if x is not None and y is not None:
                self._go_to(x, y)
            self._send(self._mouse(MOUSEEVENTF_WHEEL, amount))

        return self._try("翻页", do)

    # ── 键盘 ──────────────────────────────────────────────────────────────

    def codes(self, key: str) -> List[int]:
        """一个键要按下哪几个键码(大写字母、上排符号带着 Shift)。"""
        name = str(key)
        if len(name) != 1:
            name = name.lower().translate({ord(c): None for c in " _-"})
            if name not in _KEYS:
                raise ValueError(f"认不出的按键:{key}")
            return [_KEYS[name]]
        if name == " ":
            return [_KEYS["space"]]
        found = self.user32.VkKeyScanW(ord(name)) & 0xFFFF
        if found == 0xFFFF:
            raise ValueError(f"这个键盘布局上没有这个键:{key}")
        return ([_SHIFT] if found & 0x100 else []) + [found & 0xFF]

    def press_keys(self, keys: List[str]) -> bool:
        """一起按住,再倒着松开,例如 ``["ctrl", "c"]``。"""

        def do() -> None:
            codes = list(dict.fromkeys(code for key in keys for code in self.codes(key)))
            held: List[int] = []
            try:
                for code in codes:
                    self._send(self._key(code))
                    held.append(code)
                    time.sleep(0.02)
            finally:  # 按到一半出了错,也不能把 Ctrl 一直按着
                for code in reversed(held):
                    self._send(self._key(code, flags=KEYEVENTF_KEYUP))

        return self._try("按键", do)

    def press_key(self, key: str) -> bool:
        return self.press_keys([key])

    def type_text(self, text: str, interval: float = 0.01) -> bool:
        """一个字一个字打进去,什么文字都行;换行和制表符按成真的回车、Tab 键。"""

        def do() -> None:
            for char in text.replace("\r\n", "\n"):
                if char in "\n\t":
                    vk = _KEYS["enter" if char == "\n" else "tab"]
                    self._send(self._key(vk), self._key(vk, flags=KEYEVENTF_KEYUP))
                else:
                    raw = char.encode("utf-16-le")  # 表情这类字占两个,要一起送
                    units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
                    self._send(*(self._key(scan=u, flags=KEYEVENTF_UNICODE) for u in units))
                    self._send(*(self._key(scan=u, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP) for u in units))
                time.sleep(interval)

        return self._try("打字", do)

    # ── 一下一下的(``core.desktop_timed`` 按时间表用)。没收下抛 ``OSError`` ───────────────

    def edge(self, what: str, one: Any, down: bool) -> None:
        """一个键(:meth:`codes` 给的键码)或鼠标的一个键:按下,或者松开。"""
        if what == "button":
            self._send(self._mouse(_BUTTONS[one][0 if down else 1]))
            return
        up = 0 if down else KEYEVENTF_KEYUP
        # 说的是键盘上的位置:不少游戏只认这个,不认虚拟键码
        place = self.user32.MapVirtualKeyW(one, 0)
        if place:
            extended = KEYEVENTF_EXTENDEDKEY if one in _EXTENDED else 0
            self._send(self._key(scan=place, flags=KEYEVENTF_SCANCODE | extended | up))
        else:
            self._send(self._key(one, flags=up))

    def nudge(self, dx: int, dy: int) -> None:
        """从现在的地方挪一点(游戏里转视角)。"""
        self._send(self._mouse(MOUSEEVENTF_MOVE, dx=dx, dy=dy))

    def wheel(self, notches: int) -> None:
        self._send(self._mouse(MOUSEEVENTF_WHEEL, notches * WHEEL_NOTCH))

    def front(self) -> int:
        """最前面的窗口;正在切换的那一瞬间没有,是 0。"""
        return self.user32.GetForegroundWindow() or 0

    def under_pointer(self) -> int:
        """鼠标底下的窗口(整个窗口,不是里面的按钮)。"""
        at = POINT()
        self.user32.GetCursorPos(ctypes.byref(at))
        return self.user32.GetAncestor(self.user32.WindowFromPoint(at), 2) or 0
