"""读窗口里有哪些控件、按控件点。用的是 Windows 自己的 UI Automation。

点哪儿、填哪儿只在**最前面那个窗口**(和它弹出来的菜单)里找:整个桌面上叫「保存」的不止一个,
点到后面那个窗口去就是做错了事。我们自己的窗口(面板、覆盖层)不算最前面。
"""

import functools
import logging
import os
from collections import deque
from pathlib import Path
from typing import List, Dict, Any, Deque, Optional, Tuple
from dataclasses import dataclass
import comtypes.client
from comtypes import COMError

# 启动引导：在首次使用 comtypes.gen.UIAutomationClient 之前，
# 将缓存目录重定向到 ASCII 安全路径，并在缓存缺失/损坏时自动修复。
try:
    from . import comtypes_bootstrap as _comtypes_bootstrap
    _comtypes_bootstrap.ensure_uia_client()
except Exception as _bootstrap_exc:
    logging.getLogger(__name__).warning(
        "comtypes 引导失败（非严重，将在首次使用时重试）: %s", _bootstrap_exc
    )

logger = logging.getLogger(__name__)

_ROOT = str(Path(__file__).resolve().parents[2]).lower()
#: 一次调用最多等对方程序多久(毫秒):它卡住了,不能把读控件的这条线程一起带住。
_ANSWER_MS = 3000
#: 对方没在时限内答(按下「删除」弹出确认框时就是这样:框关掉它才返回)
_TIMED_OUT = -2146233083  # 0x80131505 UIA_E_TIMEOUT
#: 清单里只列能动手的。其余的(标题、图片、分组)截图上看得到,列出来只会把有用的淹掉。
_ACTIONABLE = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "edit",
    50005: "link",
    50007: "listitem",
    50011: "menuitem",
    50013: "radio",
    50015: "slider",
    50016: "spinner",
    50019: "tab",
    50024: "treeitem",
    50029: "dataitem",
    50030: "document",
    50031: "button",
}
#: 能写字的。没有名字也列出来:输入框常常没有名字
EDITABLE = frozenset({"edit", "document", "combobox"})
#: 按下去就是点一下的;别的(列表项、格子)按「执行」等于双击,得真的用鼠标点
_PRESSABLE = frozenset({50000, 50005, 50011, 50031})


@dataclass(frozen=True)
class Control:
    """清单上的一项。``ref`` 是它的凭证:点的时候拿着它就是这一个,不用再按名字找。"""

    ref: str
    role: str
    name: str
    box: Tuple[int, int, int, int]  # 左、上、宽、高(屏幕像素)
    automation_id: str = ""
    focused: bool = False


@dataclass
class UIElement:
    """UI 元素数据类"""
    automation_id: str
    name: str
    class_name: str
    control_type: str
    bounding_rect: Dict[str, int]
    is_enabled: bool
    is_offscreen: bool
    value: Optional[str] = None
    children: List['UIElement'] = None
    
    def __post_init__(self):
        if self.children is None:
            self.children = []
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            'automation_id': self.automation_id,
            'name': self.name,
            'class_name': self.class_name,
            'control_type': self.control_type,
            'bounding_rect': self.bounding_rect,
            'is_enabled': self.is_enabled,
            'is_offscreen': self.is_offscreen,
            'value': self.value,
            'children': [child.to_dict() for child in self.children]
        }


class UIAutomationWrapper:
    """Windows UI Automation 包装类"""
    
    def __init__(self):
        """初始化 UI Automation"""
        try:
            self.uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=comtypes.gen.UIAutomationClient.IUIAutomation
            )
            self.root = self.uia.GetRootElement()
            logger.info("UI Automation 初始化成功")
        except (ImportError, AttributeError, OSError) as e:
            # UIAutomationClient 缓存缺失或路径含非 ASCII 字符；尝试自动修复后重试。
            logger.warning("UI Automation 初始化失败（%s），尝试修复 comtypes 缓存...", e)
            try:
                from . import comtypes_bootstrap as _bs
                if _bs.ensure_uia_client():
                    self.uia = comtypes.client.CreateObject(
                        "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                        interface=comtypes.gen.UIAutomationClient.IUIAutomation
                    )
                    self.root = self.uia.GetRootElement()
                    logger.info("UI Automation 初始化成功（修复后重试）")
                else:
                    logger.error("comtypes 缓存修复失败，UI Automation 不可用")
                    raise RuntimeError(
                        "UIAutomationClient 不可用。请以管理员身份运行，或检查 comtypes 安装。"
                    ) from e
            except Exception as retry_exc:
                logger.error("UI Automation 初始化重试失败: %s", retry_exc)
                raise
        except Exception as e:
            logger.error(f"UI Automation 初始化失败: {e}")
            raise
        self._limit_waiting()
        #: 最近几次清单上的那些控件(凭证 → 控件)
        self._held: Deque[Dict[str, Any]] = deque(maxlen=4)
        self._reads = 0

    def _limit_waiting(self) -> None:
        """对方不答最多等 :data:`_ANSWER_MS`。Windows 8 起才有这一项;没有就用系统默认的。"""
        gen = comtypes.gen.UIAutomationClient
        try:
            newer = comtypes.client.CreateObject(gen.CUIAutomation8, interface=gen.IUIAutomation2)
            newer.ConnectionTimeout = newer.TransactionTimeout = _ANSWER_MS
        except Exception as e:  # noqa: BLE001
            logger.debug("设不了等待上限: %s", e)
            return
        self.uia, self.root = newer, newer.GetRootElement()

    # ── 最前面是哪个窗口 ──────────────────────────────────────────────────

    def front_windows(self) -> List[int]:
        """最前面那个窗口,后面跟着它弹出来的(菜单、下拉框:同一个程序、叠在它上面)。没有就是空。"""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        stacked: List[int] = []  # 从上到下

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def keep(hwnd: int, _: int) -> bool:
            if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd) and not _cloaked(hwnd):
                stacked.append(hwnd)
            return True

        user32.EnumWindows(keep, 0)
        front = user32.GetForegroundWindow()
        if not front or _process(front)[1]:
            titled = (h for h in stacked if user32.GetWindowTextLengthW(h) and not _process(h)[1])
            front = next(titled, 0)
        if not front:
            return []
        above = stacked[: stacked.index(front)] if front in stacked else []
        pid = _process(front)[0]
        return [front, *(h for h in above if _process(h)[0] == pid)]

    def _front_elements(self) -> List[Any]:
        found = []
        for hwnd in self.front_windows():
            try:
                found.append(self.uia.ElementFromHandle(hwnd))
            except (COMError, OSError) as e:
                logger.debug("窗口 %s 读不了: %s", hwnd, e)
        return found

    # ── 清单 ──────────────────────────────────────────────────────────────

    def read_controls(self, most: int = 150) -> Dict[str, Any]:
        """最前面那个窗口里能动手的控件。一次调用全拿回来,不一个一个问。

        返回 ``{"window": 标题, "box": 左上宽高, "controls": [Control], "more": 没列出来的有几个}``。
        """
        gen = comtypes.gen.UIAutomationClient
        want = self.uia.CreateCacheRequest()
        for prop in (
            gen.UIA_NamePropertyId,
            gen.UIA_ControlTypePropertyId,
            gen.UIA_BoundingRectanglePropertyId,
            gen.UIA_AutomationIdPropertyId,
            gen.UIA_HasKeyboardFocusPropertyId,
        ):
            want.AddProperty(prop)
        kinds = [self.uia.CreatePropertyCondition(gen.UIA_ControlTypePropertyId, kind) for kind in _ACTIONABLE]
        usable = functools.reduce(
            self.uia.CreateAndCondition,
            [
                self.uia.CreatePropertyCondition(gen.UIA_IsOffscreenPropertyId, False),
                self.uia.CreatePropertyCondition(gen.UIA_IsEnabledPropertyId, True),
                functools.reduce(self.uia.CreateOrCondition, kinds),
            ],
        )
        self._reads += 1
        held: Dict[str, Any] = {}
        controls: List[Control] = []
        windows = self._front_elements()
        front = windows[0].CurrentBoundingRectangle if windows else None
        box = (front.left, front.top, front.right - front.left, front.bottom - front.top) if front else (0, 0, 0, 0)
        more, title = 0, self._get_element_name(windows[0]) if windows else ""
        for window in windows:
            found = window.FindAllBuildCache(gen.TreeScope_Descendants, usable, want)
            for i in range(found.Length):
                element = found.GetElement(i)
                rect, name = element.CachedBoundingRectangle, (element.CachedName or "").strip()
                role = _ACTIONABLE.get(element.CachedControlType, "")
                width, height = rect.right - rect.left, rect.bottom - rect.top
                if width <= 0 or height <= 0 or not (name or role in EDITABLE):
                    continue
                if len(controls) >= most:
                    more += 1
                    continue
                ref = f"{self._reads}.{len(controls)}"
                held[ref] = element
                controls.append(
                    Control(
                        ref=ref,
                        role=role,
                        name=name,
                        box=(rect.left, rect.top, width, height),
                        automation_id=element.CachedAutomationId or "",
                        focused=bool(element.CachedHasKeyboardFocus),
                    )
                )
        self._held.append(held)
        return {"window": title, "box": box, "controls": controls, "more": more}

    def find(self, *, ref: str = "", name: str = "", automation_id: str = "") -> Optional[Any]:
        """要动手的是哪一个。给了 ``ref`` 就只认它:它不在了、换了名字,就是没有,不去找一个像的。"""
        if ref:
            element = next((held[ref] for held in self._held if ref in held), None)
            try:
                same = element is not None and (not name or (element.CurrentName or "").strip() == name)
            except (COMError, OSError):  # 那个窗口已经关了
                return None
            return element if same else None
        for window in self._front_elements():
            look = self.find_element_by_name if name else self.find_element_by_automation_id
            element = look(name or automation_id, window)
            if element:
                return element
        return None
    
    def get_desktop_tree(self, max_depth: int = 3) -> UIElement:
        """
        获取桌面 UI 树
        
        Args:
            max_depth: 最大遍历深度
            
        Returns:
            UIElement: 桌面 UI 树根节点
        """
        try:
            return self._build_element_tree(self.root, max_depth)
        except Exception as e:
            logger.error(f"获取桌面 UI 树失败: {e}")
            raise
    
    def get_foreground_window_tree(self, max_depth: int = 5) -> Optional[UIElement]:
        """
        获取前台窗口的 UI 树
        
        Args:
            max_depth: 最大遍历深度
            
        Returns:
            UIElement: 前台窗口 UI 树，如果没有前台窗口则返回 None
        """
        try:
            windows = self._front_elements()
            if not windows:
                logger.warning("没有找到前台窗口")
                return None
            window = windows[0]
            return self._build_element_tree(window, max_depth)
        except Exception as e:
            logger.error(f"获取前台窗口 UI 树失败: {e}")
            return None
    
    def find_element_by_name(self, name: str, root: Any = None) -> Optional[Any]:
        """
        根据名称查找元素
        
        Args:
            name: 元素名称
            root: 搜索根节点，默认为桌面
            
        Returns:
            找到的元素，如果没找到则返回 None
        """
        try:
            if root is None:
                root = self.root
            
            condition = self.uia.CreatePropertyCondition(
                comtypes.gen.UIAutomationClient.UIA_NamePropertyId,
                name
            )
            element = root.FindFirst(
                comtypes.gen.UIAutomationClient.TreeScope_Descendants,
                condition
            )
            return element
        except Exception as e:
            logger.error(f"查找元素失败: {e}")
            return None
    
    def find_element_by_automation_id(self, automation_id: str, root: Any = None) -> Optional[Any]:
        """
        根据 Automation ID 查找元素
        
        Args:
            automation_id: Automation ID
            root: 搜索根节点，默认为桌面
            
        Returns:
            找到的元素，如果没找到则返回 None
        """
        try:
            if root is None:
                root = self.root
            
            condition = self.uia.CreatePropertyCondition(
                comtypes.gen.UIAutomationClient.UIA_AutomationIdPropertyId,
                automation_id
            )
            element = root.FindFirst(
                comtypes.gen.UIAutomationClient.TreeScope_Descendants,
                condition
            )
            return element
        except Exception as e:
            logger.error(f"查找元素失败: {e}")
            return None
    
    def _able(self, element: Any, pattern: str) -> Optional[Any]:
        """控件会的某一样本事(``Invoke`` 按下、``Value`` 写值、``ScrollItem`` 滚进来);不会是 ``None``。

        系统给回来的是没说明类型的接口,要换成具体的那一种才调得动。
        """
        gen = comtypes.gen.UIAutomationClient
        found = element.GetCurrentPattern(getattr(gen, f"UIA_{pattern}PatternId"))
        return found.QueryInterface(getattr(gen, f"IUIAutomation{pattern}Pattern")) if found else None

    def point_of(self, element: Any) -> Optional[Tuple[int, int]]:
        """点它该点哪儿。滚出去了的先滚进来;不在屏幕上、那一点被别的窗口盖着,就是 ``None``。"""
        if element.CurrentIsOffscreen and (into_view := self._able(element, "ScrollItem")):
            into_view.ScrollIntoView()
        rect = element.CurrentBoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        return (x, y) if _window_at(x, y) in self.front_windows() else None

    def press(self, element: Any) -> bool:
        """不用鼠标按下去(按钮、链接、菜单项会)。它不会就返回 False。

        能用鼠标点到的不走这里:按下去弹出一个框的按钮,要等框关了那一下才算完,这期间那个程序别的控件一个也读不了。
        """
        able = self._able(element, "Invoke") if element.CurrentControlType in _PRESSABLE else None
        if able is None:
            return False
        try:
            able.Invoke()
        except COMError as e:
            if e.hresult != _TIMED_OUT:
                raise
        return True

    def get_value(self, element: Any) -> Optional[str]:
        """
        获取元素的值
        
        Args:
            element: UI 元素
            
        Returns:
            str: 元素的值，如果获取失败则返回 None
        """
        try:
            value_pattern = self._able(element, "Value")
            if value_pattern:
                return value_pattern.CurrentValue
            return None
        except Exception as e:
            logger.error(f"获取元素值失败: {e}")
            return None
    
    def _build_element_tree(self, element: Any, max_depth: int, current_depth: int = 0) -> UIElement:
        """
        递归构建元素树
        
        Args:
            element: UI 元素
            max_depth: 最大深度
            current_depth: 当前深度
            
        Returns:
            UIElement: 元素树节点
        """
        try:
            # 获取元素属性
            automation_id = self._get_property(element, comtypes.gen.UIAutomationClient.UIA_AutomationIdPropertyId, "")
            name = self._get_element_name(element)
            class_name = self._get_property(element, comtypes.gen.UIAutomationClient.UIA_ClassNamePropertyId, "")
            control_type = self._get_control_type_name(element)
            
            rect = element.CurrentBoundingRectangle
            bounding_rect = {
                'left': rect.left,
                'top': rect.top,
                'right': rect.right,
                'bottom': rect.bottom,
                'width': rect.right - rect.left,
                'height': rect.bottom - rect.top
            }
            
            is_enabled = element.CurrentIsEnabled
            is_offscreen = element.CurrentIsOffscreen
            
            # 尝试获取值
            value = self.get_value(element)
            
            # 创建 UI 元素
            ui_element = UIElement(
                automation_id=automation_id,
                name=name,
                class_name=class_name,
                control_type=control_type,
                bounding_rect=bounding_rect,
                is_enabled=is_enabled,
                is_offscreen=is_offscreen,
                value=value,
                children=[]
            )
            
            # 如果还没有达到最大深度，递归获取子元素
            if current_depth < max_depth:
                try:
                    walker = self.uia.ControlViewWalker
                    child = walker.GetFirstChildElement(element)
                    while child:
                        try:
                            child_element = self._build_element_tree(child, max_depth, current_depth + 1)
                            ui_element.children.append(child_element)
                        except (COMError, OSError, Exception):
                            pass
                        try:
                            child = walker.GetNextSiblingElement(child)
                        except (COMError, OSError):
                            break
                except (COMError, OSError):
                    pass
            
            return ui_element
        except Exception as e:
            logger.error(f"构建元素树失败: {e}")
            raise
    
    def _get_element_name(self, element: Any) -> str:
        """获取元素名称"""
        try:
            return element.CurrentName or ""
        except (COMError, OSError):
            return ""
    
    def _get_property(self, element: Any, property_id: int, default: Any = None) -> Any:
        """获取元素属性"""
        try:
            return element.GetCurrentPropertyValue(property_id)
        except (COMError, OSError):
            return default
    
    def _get_control_type_name(self, element: Any) -> str:
        """获取控件类型名称"""
        try:
            control_type_id = element.CurrentControlType
            control_type_names = {
                50000: "Button",
                50001: "Calendar",
                50002: "CheckBox",
                50003: "ComboBox",
                50004: "Edit",
                50005: "Hyperlink",
                50006: "Image",
                50007: "ListItem",
                50008: "List",
                50009: "Menu",
                50010: "MenuBar",
                50011: "MenuItem",
                50012: "ProgressBar",
                50013: "RadioButton",
                50014: "ScrollBar",
                50015: "Slider",
                50016: "Spinner",
                50017: "StatusBar",
                50018: "Tab",
                50019: "TabItem",
                50020: "Text",
                50021: "ToolBar",
                50022: "ToolTip",
                50023: "Tree",
                50024: "TreeItem",
                50025: "Custom",
                50026: "Group",
                50027: "Thumb",
                50028: "DataGrid",
                50029: "DataItem",
                50030: "Document",
                50031: "SplitButton",
                50032: "Window",
                50033: "Pane",
                50034: "Header",
                50035: "HeaderItem",
                50036: "Table",
                50037: "TitleBar",
                50038: "Separator"
            }
            return control_type_names.get(control_type_id, f"Unknown({control_type_id})")
        except (COMError, OSError):
            return "Unknown"
    
    def _get_parent(self, element: Any) -> Optional[Any]:
        """获取父元素"""
        try:
            walker = self.uia.ControlViewWalker
            return walker.GetParentElement(element)
        except (COMError, OSError):
            return None


def _cloaked(hwnd: int) -> bool:
    """系统藏起来的窗口(别的虚拟桌面上的、挂起的商店应用):算可见,其实看不见。"""
    import ctypes

    hidden = ctypes.c_int(0)
    ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(hidden), ctypes.sizeof(hidden))
    return bool(hidden.value)


def _window_at(x: int, y: int) -> int:
    """屏幕这一点上是哪个窗口(最外面那层)。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
    user32.GetAncestor.argtypes, user32.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    return int(user32.GetAncestor(hwnd, 2) or 0) if hwnd else 0


def _process(hwnd: int) -> Tuple[int, bool]:
    """窗口是哪个进程的、是不是我们自己的(程序文件就在这个仓库里:桌面外壳、启动画面)。"""
    import ctypes
    from ctypes import wintypes

    import psutil

    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return pid.value, True
    try:
        return pid.value, psutil.Process(pid.value).exe().lower().startswith(_ROOT + os.sep)
    except (psutil.Error, OSError):
        return pid.value, False
