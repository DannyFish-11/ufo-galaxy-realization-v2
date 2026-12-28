"""
设备控制服务
============

同一个动作名，按设备的平台交给真正动手的节点：
- Windows: Node_45_DesktopAuto（pyautogui）
- Android: Node_33_ADB（adb，``device_id`` 就是设备序列号）

版本: v2.3.22
"""

import logging
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional

import httpx

from core.node_peer import peer_client

logger = logging.getLogger(__name__)

#: 一"格"滚动折算多少像素 —— computer_use 的 ``clicks`` 与本服务 ``scroll(amount)``
#: 之间的换算，**唯一定义处**。取 100（约 3 行文本，桌面滚轮的常规刻度）。
#: 要调滚动灵敏度就改这里，别在调用点各乘各的。
#:
#: 注：``x``/``y``（在哪儿滚）本层仍然丢弃 —— ``scroll()`` 与下游节点的
#: ``/scroll`` 端点都不接坐标。需要定点滚动的场景走 Node_36 那条路径。
_SCROLL_PIXELS_PER_CLICK = 100

#: 往哪边滚 → 手指从哪滑到哪(落在常见手机屏幕中间,横竖都在屏内)
_SWIPES = {
    "down": (500, 1400, 500, 600),
    "up": (500, 600, 500, 1400),
    "right": (900, 1000, 200, 1000),
    "left": (200, 1000, 900, 1000),
}

_ANDROID_APPS = {
    "微信": "com.tencent.mm",
    "淘宝": "com.taobao.taobao",
    "抖音": "com.ss.android.ugc.aweme",
    "QQ": "com.tencent.mobileqq",
    "支付宝": "com.eg.android.AlipayGphone",
    "浏览器": "com.android.browser",
    "设置": "com.android.settings",
}


class DevicePlatform(Enum):
    """设备平台"""

    WINDOWS = "windows"
    ANDROID = "android"
    MACOS = "macos"
    LINUX = "linux"


@dataclass
class DeviceInfo:
    """设备信息"""

    device_id: str
    platform: DevicePlatform
    name: str
    status: str = "offline"
    capabilities: List[str] = None

    def __post_init__(self):
        if self.capabilities is None:
            self.capabilities = []


class DeviceControlService:
    """设备控制服务"""

    def __init__(self):
        # 节点服务地址
        self.node_urls = {
            "desktop": os.getenv("NODE_45_URL", "http://localhost:8045"),
            "adb": os.getenv("NODE_33_URL", "http://localhost:8033"),
        }

        # 已注册的设备
        self.devices: Dict[str, DeviceInfo] = {}

        # HTTP 客户端
        self._client: Optional[httpx.AsyncClient] = None

    @staticmethod
    def _parse(response) -> Dict[str, Any]:
        """把 HTTP 响应变成本服务的结果形状。

        此前十处都是直接 ``response.json()``,不看状态码 —— 于是对方返回 401
        ``{"detail": "Missing Authorization header"}`` 时,这个字典被原样当成结果
        往上传。调用方查 ``result["success"]`` 会 KeyError,而真正的原因(没带令牌)
        一个字都没提。

        实测确认过:节点面接上鉴权之后,不带令牌的调用拿到的就是那个 detail 字典。
        """
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                detail = body.get("detail") or body.get("error") or str(body)
            except Exception:  # noqa: BLE001 — 对方不一定回 JSON
                detail = (response.text or "")[:200]
            return {
                "success": False,
                "error": f"node returned HTTP {response.status_code}: {detail}",
                "status_code": response.status_code,
            }
        try:
            return response.json()
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"node returned non-JSON body: {exc}"}

    async def _get_client(self) -> httpx.AsyncClient:
        """获取 HTTP 客户端（带内部身份）。

        这个服务直接打节点的 HTTP 端点（Node_45 的 ``/click`` 等）。节点面接上鉴权
        之后，不带令牌的调用会在自己的系统里被 401 —— 安全没加上多少，先把功能
        打断了。令牌取自 ``core.internal_auth``（零配置自签，compose 里各容器共享
        同一份），显式配置优先。

        **装在这一个工厂上**，而不是每个调用点各加一次：漏一处就是一条会 401 的
        路径，而且只在真被调用时才暴露。
        """
        if self._client is None:
            self._client = peer_client(timeout=30.0)
        return self._client

    # =========================================================================
    # 设备管理
    # =========================================================================

    async def register_device(self, device_id: str, platform: str, name: str, capabilities: List[str] = None) -> bool:
        """注册设备"""
        device = DeviceInfo(
            device_id=device_id,
            platform=DevicePlatform(platform.lower()),
            name=name,
            status="online",
            capabilities=capabilities or [],
        )
        self.devices[device_id] = device
        logger.info(f"Device registered: {device_id} ({platform})")
        return True

    def get_device(self, device_id: str) -> Optional[DeviceInfo]:
        """获取设备信息"""
        return self.devices.get(device_id)

    def list_devices(self) -> List[DeviceInfo]:
        """列出所有设备"""
        return list(self.devices.values())

    # =========================================================================
    # 统一控制接口 - 真正执行操作
    # =========================================================================

    async def _send(self, device_id: str, windows: Optional[tuple], android: Optional[tuple]) -> Dict[str, Any]:
        """把动作交给管这台设备的节点。``windows`` / ``android`` 各是 ``(方法, 路径, 参数)``;没有的平台给 None。

        GET 和带查询串的接口(Node_45 的 ``/scroll``、``/press``)参数走地址,其余走 JSON。
        """
        device = self.get_device(device_id)
        if not device:
            return {"success": False, "error": "Device not found"}
        node, call = {
            DevicePlatform.WINDOWS: ("desktop", windows),
            DevicePlatform.ANDROID: ("adb", android),
        }.get(device.platform, ("", None))
        if call is None:
            return {"success": False, "error": f"Unsupported platform: {device.platform}"}
        method, path, args = call
        if node == "adb":
            args = {**args, "device": device_id}  # 不带序列号,它就在「当前那台」上动手
        try:
            client = await self._get_client()
            where = "json" if method == "POST" else "params"
            response = await client.request(
                "GET" if method == "GET" else "POST", f"{self.node_urls[node]}{path}", **{where: args}
            )
            result = self._parse(response)
        except Exception as e:  # noqa: BLE001
            logger.error("%s %s 没做成: %s", device_id, path, e)
            return {"success": False, "error": str(e)}
        logger.info("%s %s -> success=%s", device_id, path, result.get("success"))
        return result

    async def click(self, device_id: str, x: int, y: int, clicks: int = 1) -> Dict[str, Any]:
        """点一下(``clicks`` 次);安卓一次点一下,连点就是点几次。"""
        out: Dict[str, Any] = {"success": False, "error": "clicks 至少是 1"}
        device = self.get_device(device_id)
        times = clicks if device and device.platform == DevicePlatform.ANDROID else min(clicks, 1)
        for _ in range(times):
            out = await self._send(
                device_id, ("POST", "/click", {"x": x, "y": y, "clicks": clicks}), ("POST", "/tap", {"x": x, "y": y})
            )
            if not out.get("success", True):
                break
        return out

    async def input_text(self, device_id: str, text: str) -> Dict[str, Any]:
        """往当前输入框里打字"""
        return await self._send(device_id, ("POST", "/type", {"text": text}), ("POST", "/input", {"text": text}))

    async def scroll(self, device_id: str, direction: str = "down", amount: int = 500) -> Dict[str, Any]:
        """往 ``direction`` 滚。安卓是滑一下手指,滑多远看 ``_SWIPES``;Windows 只能上下滚。"""
        if direction not in _SWIPES:
            return {"success": False, "error": f"不认识的方向 {direction},可以是 {'、'.join(_SWIPES)}"}
        x1, y1, x2, y2 = _SWIPES[direction]
        upward = {"up": abs(amount), "down": -abs(amount)}.get(direction)  # pyautogui 正数往上
        return await self._send(
            device_id,
            None if upward is None else ("QUERY", "/scroll", {"amount": upward}),
            ("POST", "/swipe", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}),
        )

    async def screenshot(self, device_id: str) -> Dict[str, Any]:
        """截图"""
        return await self._send(device_id, ("GET", "/screenshot", {}), ("POST", "/screenshot", {}))

    async def open_app(self, device_id: str, app_name: str) -> Dict[str, Any]:
        """
        打开应用

        Windows path: prefer System API facade (launch_app) before
        falling back to the Node_45_Desktop HTTP API.
        Android path: 用 adb 让系统启动器打开这个包。
        """
        device = self.get_device(device_id)
        if not device:
            return {"success": False, "error": "Device not found"}

        try:
            # ----------------------------------------------------------------
            # Windows fast-path: use System API facade
            # ----------------------------------------------------------------
            if device.platform == DevicePlatform.WINDOWS:
                try:
                    from core.system_api.windows_system_api import (  # type: ignore[import]
                        get_windows_system_api,
                    )

                    facade = get_windows_system_api()
                    if facade.is_available:
                        resp = facade.dispatch(
                            "launch_app",
                            {"target": app_name},
                            device_id=device_id,
                        )
                        if resp.handled:
                            logger.info(
                                "device_control | open_app via system_api | " "device=%s app=%s success=%s",
                                device_id,
                                app_name,
                                resp.success,
                            )
                            return {"success": resp.success, "error": resp.error, **resp.data}
                except Exception as _sapi_err:
                    logger.debug("device_control | system_api open_app fallback | %s", _sapi_err)

                # Fallback: Node_45_Desktop 的 /launch_app
                #
                # 这里原来有两处硬伤,而且是**同一段代码里的两条死路**:
                #
                # 1. 一张写死的"应用名 → 绝对路径"表,只有微信和浏览器两条,而且
                #    路径只对"装在 C 盘默认位置的英文版 Windows"成立 —— 装到 D 盘、
                #    换个语言、用绿色版,全都不认。
                # 2. 更要命的是它 POST 到 ``/open_app`` —— **Node_45 根本没有这个
                #    端点**。也就是说即使 app_name 命中了那张表,请求也只会 404:
                #    这条"兜底"从来就没成功过一次。旁边那句"修复:未配置的 app 之前
                #    返回 success=True 的假象"的注释,修的正是同一处的另一半,
                #    而端点不存在这一半一直没人发现。典型的"看起来接上了,其实没有"。
                #
                # 现在收敛到 Node_45 的 ``/launch_app``:它不维护任何路径表,按平台
                # 走系统自己的启动方式(Windows ``start`` / macOS ``open`` /
                # Linux PATH 查找),把"这台机器上这个名字指向哪个程序"交还给系统 ——
                # 那本来就是系统说了算的事,不该由一张写死的表来猜。
                client = await self._get_client()
                try:
                    response = await client.post(
                        f"{self.node_urls['desktop']}/launch_app",
                        json={"target": app_name},
                    )
                    result = self._parse(response)
                except Exception as _exc:  # noqa: BLE001
                    # 连不上也要如实说,不许静默变成"已打开"。
                    result = {
                        "success": False,
                        "error": f"桌面节点(Node_45)调不通:{_exc}",
                    }
                logger.info("Windows open_app (node fallback): %s -> %s", app_name, result)
                return result

            package = _ANDROID_APPS.get(app_name, app_name)
            if not re.fullmatch(r"[A-Za-z]\w*(\.\w+)+", package, re.ASCII):
                return {"success": False, "error": f"不知道 {app_name} 的安卓包名,给包名(如 com.tencent.mm)就能打开"}
            return await self._send(
                device_id,
                None,
                ("POST", "/shell", {"command": f"monkey -p {package} -c android.intent.category.LAUNCHER 1"}),
            )

        except Exception as e:
            logger.error(f"Open app failed: {e}")
            return {"success": False, "error": str(e)}

    async def press_key(self, device_id: str, key: str) -> Dict[str, Any]:
        """按一个键;安卓的键名是 ``KEYCODE_BACK`` 这种或数字"""
        return await self._send(device_id, ("QUERY", "/press", {"key": key}), ("POST", "/keyevent", {"keycode": key}))

    # =========================================================================
    # 跨设备控制
    # =========================================================================

    async def execute_action(self, device_id: str, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """按动作名派发到具体控制方法 —— 单设备动作的**唯一**分发入口。

        为什么要有这个方法
        ------------------
        ``core/windows_execution_arbiter.py`` 的第 3 级(GUI)默认适配器一直在调
        ``device_control.execute_action(...)``,而这个方法在本仓库**从未存在过**
        (``git log -S`` 可查)。于是那条适配器每次都以 ``AttributeError`` 失败:
        仲裁器四级里唯一被自动接上的那一级,实际上是坏的 —— 而 windows_aip_client
        声称仲裁器是它**唯一**的执行入口。

        跨设备的 ``control_device`` 也委托到这里,不再自己维护第二张 if/elif 分发表:
        两张表并存就是"改一处漏一处",``press_key`` 已经是受害者 —— 方法实现了,
        旧表里却没有它,于是没有任何调用路径能按到键。

        不支持的动作**如实报**(``unsupported=True``),绝不假装成功:仲裁器据此
        继续往下一级降级,谎报成功会让降级链在这里断掉。
        """
        act = (action or "").strip().lower()
        p = params or {}

        def _int(key: str, default: int) -> int:
            try:
                return int(p.get(key, default))
            except (TypeError, ValueError):
                return default

        if act in ("click", "double_click"):
            return await self.click(
                device_id, _int("x", 0), _int("y", 0), _int("clicks", 2 if act == "double_click" else 1)
            )
        if act in ("type", "type_text", "input", "input_text"):
            return await self.input_text(device_id, str(p.get("text", "")))
        if act == "scroll":
            # 两套参数口径，必须显式翻译，不能只读自己认识的那两个键。
            #
            # computer_use 规划器的契约（``_PLANNER_SYSTEM``）是
            #     {"clicks": <int, 负数向下>, "x": <int>, "y": <int>}
            # 而本方法原来只读 ``direction``/``amount``，``clicks``/``x``/``y``
            # 一个都不读、全取默认值。于是「向上滚 3 格」→ ``scroll("down", 500)``
            # → **方向相反、幅度无关**，而且照报 success=True，仲裁器判 SUCCESS，
            # computer_use 不会回落到 Node_36（那条路径认得 ``clicks``，是对的）。
            # 下一轮截图里模型看到页面朝反方向动，很容易撞上"连续 3 次重复动作"
            # 的死循环判定。
            if "clicks" in p:
                clicks = _int("clicks", 0)
                direction = "down" if clicks < 0 else "up"
                amount = abs(clicks) * _SCROLL_PIXELS_PER_CLICK
            else:
                direction = str(p.get("direction", "down"))
                amount = _int("amount", 500)
            return await self.scroll(device_id, direction, amount)
        if act in ("press_key", "key"):
            return await self.press_key(device_id, str(p.get("key", "")))
        if act == "screenshot":
            return await self.screenshot(device_id)
        if act in ("open_app", "launch_app"):
            return await self.open_app(device_id, str(p.get("app_name") or p.get("app") or ""))
        return {"success": False, "error": f"Unsupported action: {action}", "unsupported": True}

    async def control_device(
        self, from_device_id: str, to_device_id: str, action: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        跨设备控制

        从一个设备控制另一个设备：
        - 从 Android 控制 Windows
        - 从 Windows 控制 Android
        - 从任何设备控制任何设备

        动作分发委托给 ``execute_action``(唯一一张表),这里只负责解析目标设备。
        """
        # 获取目标设备
        to_device = self.get_device(to_device_id)
        if not to_device:
            return {"success": False, "error": "Target device not found"}

        return await self.execute_action(to_device_id, action, params)


# 全局实例
device_control = DeviceControlService()
