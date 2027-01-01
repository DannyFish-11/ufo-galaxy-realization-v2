"""
windows_service.tray_icon — Galaxy 系统托盘 / Galaxy System Tray
================================================================

**这一版是重写的,不是在旧托盘上做删减。**

旧托盘的右键菜单有九项(显示面板 / 唤醒覆盖层 / 隐藏覆盖层 / 配置面板 /
崩溃日志 / 查看日志 / 远程桌面接管 / 重启服务 / 退出)。按所有者要求全部移除,
菜单**留空**,后续要放什么再放什么。

于是这个模块现在只做两件事:

1. **在托盘上显示这台机器的状态** —— 图标是**桌宠**(``windows_service/pet_icon.py``),
   与面板、覆盖层灵动岛上那两只同一个样子、读同一份帧:相位、睁闭眼、在不在收、
   上一拍的反应都跟着变(``on_render``);非 running 时右下角再叠一颗状态色圆点。
2. **点它打开面板** —— 左键 / 双击。这是唯一保留的功能。

菜单为空但仍要能点开面板,靠的是一个 ``visible=False`` 的默认项:pystray 用
「默认项」承接单击,而不可见项不进右键菜单。**这不是取巧** —— 没有默认项的话
单击不会触发任何回调,托盘就成了一张纯图片。

.. warning::

   菜单里**没有退出项**。这是所有者明确要求的「暂时先不要放任何东西」。
   要停掉托盘:结束 ``python main.py`` 那个进程(控制台 Ctrl+C),或由调用方拿
   ``GalaxyTray.stop()``。要把退出加回来,见 ``_build_menu`` 的注释。

对用户可见的文字一律**中英双写**(tooltip、通知),因为托盘是系统级表层,
读它的人不一定和跑它的人是同一个。

依赖 / Requires: pystray, Pillow(requirements.txt 里有,启动时自动装)

用法 / Usage::

    python -m windows_service.tray_icon               # 独立启动 / standalone
    from windows_service.tray_icon import start_tray_in_thread
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List

# 日志有哪些、在哪、什么时候该看 —— 一处登记,托盘只负责把它摆出来。
# 放在这里(而不是函数里就近 import):托盘菜单在建的时候就要它。
from core.log_locations import LogLocation, existing_logs, logs_root

logger = logging.getLogger("Galaxy.Tray")


# ---------------------------------------------------------------------------
# 可选依赖 / Optional dependencies —— pystray 与 Pillow
# ---------------------------------------------------------------------------

_HAVE_TRAY = False

#: 托盘用不了时**具体是哪一种**。空串 = 能用。
#:
#: 以前这里只 ``except ImportError``,于是两件完全不同的事被混成一件:
#:
#: 1. 真的没装 pystray / Pillow          → ImportError
#: 2. 装了,但这台机器没有桌面           → ``pystray`` 在 **import 期**就去连
#:    X11,抛的是 ``Xlib.error.DisplayNameError``,**不是** ImportError
#:
#: 第 2 种会直接穿透出去,把 import 本模块的调用方一起带倒;而更早的文案还会
#: 把它说成"未安装"—— 装着呢。pyautogui 也是这个脾气。
TRAY_UNAVAILABLE_REASON = ""

try:
    import pystray
    from PIL import Image

    _HAVE_TRAY = True
except ImportError as _exc:
    TRAY_UNAVAILABLE_REASON = f"缺 pystray / Pillow({_exc})"
    logger.warning("未安装 pystray / Pillow,系统托盘不可用 / pystray or Pillow not installed: %s", _exc)
except Exception as _exc:  # noqa: BLE001 —— 装了但这台机器上起不来,照实说是哪一种
    TRAY_UNAVAILABLE_REASON = f"装了 pystray,但这台机器上起不来({type(_exc).__name__}: {_exc})"
    logger.warning("系统托盘不可用(不是没装,是这台机器起不来): %s", _exc)


# ---------------------------------------------------------------------------
# 图标生成 / Icon rendering
# ---------------------------------------------------------------------------

#: 托盘认的几种进程状态。running 之外的几种在桌宠右下角叠一颗状态点(画法在 pet_icon)。
_STATUS_COLORS = {
    "running": (0, 200, 100),  # 正常运行 —— 不叠点
    "warning": (255, 200, 0),  # 琥珀黄 — 警告/降级
    "error": (255, 60, 60),  # 红色 — 错误/停止
    "offline": (128, 128, 128),  # 灰色 — 离线
}


# 应用图标(scripts/render_app_icons.py 由桌宠画出来的那几张)。托盘平时现画桌宠
# (见 windows_service/pet_icon.py);这几张只在现画失败时兜底 —— 托盘区宁可是一张静止的桌宠,也不能是空的。
_REPO_ROOT = Path(__file__).resolve().parent.parent
_BRAND_ICON_CANDIDATES = (
    _REPO_ROOT / "electron" / "assets" / "icon-256.png",  # 高分辨率，缩放质量最好
    _REPO_ROOT / "electron" / "assets" / "tray-64.png",  # 托盘专用尺寸兜底
    _REPO_ROOT / "electron" / "assets" / "icon.png",
)


def _load_brand_icon() -> "Image.Image | None":
    """加载应用图标（RGBA，同一只桌宠的静止图）。全部候选都不可用时返回 None。"""
    for path in _BRAND_ICON_CANDIDATES:
        try:
            if path.exists():
                return Image.open(path).convert("RGBA")
        except Exception as exc:  # 损坏/不可读 —— 记一笔再试下一候选
            logger.warning("品牌图标加载失败 %s: %s", path.name, exc)
    return None


def create_icon_image(
    status: str = "running",
    width: int = 64,
    height: int = 64,
    *,
    pet: "dict | None" = None,
    react: "str | None" = None,
) -> Image.Image | None:
    """托盘图标 = **桌宠**,与面板、覆盖层那两只同一个样子、读同一份帧。

    ``pet`` 是 :func:`windows_service.pet_icon.derive` 推出来的那一档;省略 = 还没收到过帧(眼睛虚着)。
    ``react`` 是此刻正在演的一次性反应(lean / tuck / aside)。``status`` 非 running 时右下角叠一颗状态点。

    桌宠画不出来(理论上不会:它只用 Pillow)时退回应用图标(同一只桌宠的静止图),并记一条警告 —— 不静默。
    """
    if not _HAVE_TRAY:
        return None
    size = max(width, height)
    try:
        from windows_service.pet_icon import derive, render_pet

        return render_pet(pet if pet is not None else derive(None), size, react=react, status=status)
    except Exception as exc:  # noqa: BLE001
        logger.warning("托盘桌宠画不出来，退回品牌图: %s", exc)
    brand = _load_brand_icon()
    if brand is None:
        return None
    return brand.resize((width, height), Image.LANCZOS)


# ---------------------------------------------------------------------------
# 状态提示 / Status tooltips —— 中英双写
# ---------------------------------------------------------------------------

# 托盘 tooltip 是系统级表层,读它的人不一定懂中文,也不一定懂英文,所以两种都给。
_STATUS_TOOLTIPS = {
    "running": "Galaxy V2 · 运行中 / Running",
    "warning": "Galaxy V2 · 降级 / Degraded",
    "error": "Galaxy V2 · 错误 / Error",
    "offline": "Galaxy V2 · 离线 / Offline",
}

#: 单击托盘时那个不可见默认项的名字。不进菜单,但辅助技术会读到它。
_ACTIVATE_LABEL = "显示面板 / Show panel"
_LOGS_LABEL = "日志 / Logs"
_MEASURE_LABEL = "本机模型实测 / Model measurements"


# ---------------------------------------------------------------------------
# 托盘控制器 / Tray controller
# ---------------------------------------------------------------------------


class GalaxyTray:
    """Galaxy V2 系统托盘控制器 / system tray controller.

    只管两件事:图标状态,和「点开面板」。菜单是空的。
    """

    def __init__(
        self,
        galaxy_process: subprocess.Popen[str] | None = None,
        on_status_change: Callable[[str], None] | None = None,
    ) -> None:
        self.galaxy_process = galaxy_process
        self.on_status_change = on_status_change
        self._icon: pystray.Icon | None = None
        self._current_status = "offline"
        self._status_lock = threading.Lock()
        # 「本机模型实测」子菜单的缓存：None=还没算过，False=算失败，list=算好的行。
        self._measure_rows: "list | bool | None" = None
        self._measure_at = 0.0
        self._measure_busy = False
        self._icon_ready = False
        # 桌宠此刻的样子(与面板、覆盖层同一份推导)。还没收到帧 = 眼睛虚着。
        from windows_service.pet_icon import derive

        self._pet: dict = derive(None)
        self._react: "str | None" = None
        self._react_timer: "threading.Timer | None" = None
        self._last_act = ""
        self._drawn_key: "tuple | None" = None
        self._pet_lock = threading.Lock()
        self._painter = None  # 事件循环里来的重画交给它(一根线程,按顺序画)
        self._paint_lock = threading.Lock()  # 两条路(就地 / 画图线程)同一时刻只有一个在画

    # ── 属性 / Properties ──

    @property
    def icon(self) -> pystray.Icon | None:
        return self._icon

    # ── 状态 / Status ──

    def set_status(self, status: str) -> None:
        """更新托盘图标状态(线程安全)/ Update tray status (thread-safe)."""
        if status not in _STATUS_COLORS:
            status = "offline"

        with self._status_lock:
            if self._current_status == status:
                return
            self._current_status = status

        self._redraw()

        if self.on_status_change:
            self.on_status_change(status)

    # ── 桌宠 / The pet ──

    def on_render(self, render: dict) -> None:
        """在场桥每次广播都调一次(``core.lumiv_websocket_bridge.add_render_listener``,事件循环线程)。

        与面板、覆盖层那两只读**同一份** ``payload.render``,推导也是同一套(pet_icon.derive)。
        反应只在「上一拍的决策」**变了**时演一遍、演 1.6 秒就撤 —— 同一个决策会跟着之后每一帧
        一遍遍发回来,照帧演就成了一直抽。只比几位、变了才重画:托盘图标重画在 Windows 上会闪。
        """
        from windows_service.pet_icon import REACT_MS, derive, reaction_for

        state = derive(render)
        with self._pet_lock:
            self._pet = state
            key = state["act"] or ""
            if key != self._last_act:
                self._last_act = key
                if self._react_timer is not None:
                    self._react_timer.cancel()
                    self._react_timer = None
                self._react = reaction_for(state["act"])
                if self._react:
                    timer = threading.Timer(REACT_MS / 1000.0, self._end_react)
                    timer.daemon = True
                    self._react_timer = timer
                    timer.start()
        self._redraw()

    def follow_presence(self) -> None:
        """订阅在场桥广播出去的同一份帧(托盘与后端同进程,直接收)。

        单独跑托盘(``python -m windows_service.tray_icon``)时进程里没有桥:订阅照样成立,只是永远收不到,
        桌宠就停在「不知道」那一档(眼睛虚着)—— 那正是此刻的实情。
        """
        try:
            from core.presence_fanout import add_render_listener

            add_render_listener(self.on_render)
        except Exception as exc:  # noqa: BLE001
            logger.warning("托盘桌宠没接上在场状态(它会一直是「不知道」的样子): %s", exc)

    def _end_react(self) -> None:
        with self._pet_lock:
            self._react = None
            self._react_timer = None
        self._redraw()

    def _tooltip(self, status: str, pet: dict) -> str:
        """悬停那一句:进程状态 + 桌宠此刻在干嘛(与它的样子说同一件事)。"""
        said = _STATUS_TOOLTIPS.get(status, "Galaxy V2")
        if pet.get("eyes") == "shut":
            said += " · 感知已暂停 / Perception paused"
        elif pet.get("sensing") == "true":
            said += " · 正在感知 / Sensing"
        if pystray.Icon.__module__.endswith("_xorg"):  # Linux 的老式托盘只收西文,给中文就整个起不来
            said = re.sub(r"[^\x00-\xff]+ / ", "", said)
        return said

    def _redraw(self) -> None:
        """按此刻的桌宠 + 进程状态重画图标;跟上一次画的一样就不动。

        ``on_render`` 是在事件循环线程里被调的。画一张桌宠 + 改托盘图标(Windows 上是一次
        ``Shell_NotifyIcon``)在真机上卡过循环 1.3 秒(所有者日志:「卡在 tray_icon.py _redraw ←
        on_render ← presence_fanout _call」)。所以循环里只比一下变没变,真画交给一根专门的线程。
        """
        if self._icon is None or not _HAVE_TRAY:
            return
        from windows_service.pet_icon import state_key

        with self._pet_lock:
            pet, react, status = self._pet, self._react, self._current_status
            key = state_key(pet, react, status)
            if key == self._drawn_key:
                return
            self._drawn_key = key
        try:
            import asyncio

            asyncio.get_running_loop()
        except RuntimeError:
            self._paint()  # 不在事件循环里(托盘自己的线程、计时器、测试):就地画
            return
        if self._painter is None:
            from concurrent.futures import ThreadPoolExecutor

            self._painter = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TrayPaint")
        self._painter.submit(self._paint)

    def _paint(self) -> None:
        """画**此刻**的样子(不是排队时的):两条路先后到,最后画的那一次一定是最新的。"""
        icon = self._icon
        if icon is None:
            return  # 托盘已经停了
        with self._paint_lock:
            with self._pet_lock:
                pet, react, status = self._pet, self._react, self._current_status
            try:
                image = create_icon_image(status, pet=pet, react=react)
                if image is not None:
                    icon.icon = image
                    icon.title = self._tooltip(status, pet)
            except Exception as exc:  # noqa: BLE001 — 重画失败不该拖垮托盘
                logger.debug("托盘重画失败 / tray redraw failed: %s", exc)
                with self._pet_lock:
                    self._drawn_key = None

    # ── 唯一保留的动作:打开面板 / The one action that stays ──

    @staticmethod
    def _post_ipc(path: str, timeout: float = 1.0) -> bool:
        """向 Electron 主进程的 IPC 端点 POST / POST to Electron's IPC endpoint.

        端口与 main.js、core.lumiv_websocket_bridge 一致:``GALAXY_IPC_PORT``,默认 9231。
        Electron 没在跑(连接被拒)时返回 False —— **不抛异常,也不假装成功**。
        """
        import urllib.request

        port = os.environ.get("GALAXY_IPC_PORT", "9231")
        url = f"http://127.0.0.1:{port}{path}"
        try:
            req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.getcode() == 200
        except Exception:  # noqa: BLE001 — 连不上就是连不上,如实返回 False
            return False

    def open_panel(self, icon: "pystray.Icon | None" = None, item: object = None) -> None:
        """打开 / 切换面板 —— Open or toggle the panel.

        两条路,按可靠性排:

        1. **IPC**(Electron 已在跑)—— 不依赖全局快捷键。快捷键常被输入法、
           远程桌面或别的应用吞掉,IPC 不会。
        2. **拉起桌面壳**(Electron 没在跑)—— 只在依赖完整时才尝试;残缺时
           ``npm start`` 会静默失败(CREATE_NO_WINDOW,没有任何窗口),用户感受
           就是「点了没反应」。

        两条都不通就发一条**说得出下一步**的通知,而不是开一个空白页。
        """
        if self._post_ipc("/ipc/toggle-panel"):
            logger.info("面板已切换(经 IPC)/ panel toggled via IPC")
            return

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        electron_dir = os.path.join(project_root, "electron")

        electron_ready = os.path.isdir(electron_dir)
        if electron_ready:
            try:
                sys.path.insert(0, project_root)
                from core.electron_launch_guard import electron_package_intact

                electron_ready = electron_package_intact(electron_dir)
            except Exception:  # noqa: BLE001
                electron_ready = os.path.isdir(os.path.join(electron_dir, "node_modules"))

        if electron_ready:
            try:
                # Windows 上 npm 是 npm.cmd(批处理),CreateProcess 不能直接执行它,
                # 所以显式解析出可执行文件,而不是把整串丢给 shell 解释。
                npm = shutil.which("npm.cmd") or shutil.which("npm") if sys.platform == "win32" else shutil.which("npm")
                if not npm:
                    raise FileNotFoundError("未在 PATH 中找到 npm / npm not found in PATH")
                if sys.platform == "win32":
                    subprocess.Popen([npm, "start"], cwd=electron_dir, creationflags=subprocess.CREATE_NO_WINDOW)
                else:
                    subprocess.Popen([npm, "start"], cwd=electron_dir)
                logger.info("已拉起桌面壳 / desktop shell launched from %s", electron_dir)
                return
            except Exception as exc:  # noqa: BLE001
                logger.error("拉起桌面壳失败 / failed to launch shell: %s", exc)

        self._show_notification(
            "Galaxy",
            "桌面壳未就绪,面板打不开。\n"
            "Desktop shell not ready — the panel cannot open.\n"
            "在 electron/ 执行 npm install,"
            "并在 electron/renderer/panel/ 执行 npm install && npm run build。",
        )
        logger.error("桌面壳不可用 / desktop shell unavailable")

    def _show_notification(self, title: str, message: str) -> None:
        """发一条系统通知(不支持就静默跳过)/ Show a system notification."""
        if self._icon is not None and _HAVE_TRAY:
            try:
                self._icon.notify(message, title)
            except Exception:  # noqa: BLE001 — 平台不支持通知时不该炸
                pass

    # ── 菜单 / Menu ──

    @staticmethod
    def _open_in_os(target: "Path") -> bool:
        """交给系统默认程序打开一个文件或目录。打不开返回 False,**不抛**。

        三个平台三条路,没有一条是通用的:Windows 用 ``os.startfile``,
        macOS 用 ``open``,Linux 用 ``xdg-open``。
        """
        try:
            if sys.platform == "win32":
                os.startfile(str(target))  # noqa: S606 — 交给系统关联程序,不过 shell
                return True
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen(  # noqa: S603 — 固定命令名,参数是本机路径
                [opener, str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("打不开 %s / could not open: %s", target, exc)
            return False

    def _open_log(self, entry: "LogLocation") -> None:
        """打开某一条日志。文件在打开这一步之间可能已经被清掉,所以再确认一次。"""
        target = entry.path()
        if not entry.exists():
            self._show_notification(
                f"{entry.label} / {entry.label_en}",
                f"这条日志现在不存在 / not present yet:\n{target}",
            )
            return
        if not self._open_in_os(target):
            self._show_notification(
                f"{entry.label} / {entry.label_en}",
                f"系统没能打开它,路径在这 / could not open, path is:\n{target}",
            )

    def _open_logs_folder(self, icon: object = None, item: object = None) -> None:
        root = logs_root()
        if not root.is_dir():
            self._show_notification("日志 / Logs", f"日志目录还没建起来 / logs folder not created yet:\n{root}")
            return
        self._open_in_os(root)

    def _log_opener(self, entry):
        """给一条日志造菜单动作。**参数必须正好两个** ``(icon, item)``。

        原来写成 ``lambda _icon, _item, _e=entry: …``,用默认参数把 entry 绑住 —— 绑
        是对的(不绑的话每一项都会指向循环的最后一条),但 pystray 数参数用的是
        ``__code__.co_argcount``,**带默认值的也算**:三个参数它直接 ``raise ValueError``,
        整个托盘起不来。真机上每次启动都是"系统托盘 ⚠ 降级"。

        这里改成闭包:entry 由外层函数的局部变量绑住,动作本身只收那两个参数。
        """

        def _open(_icon, _item):
            self._open_log(entry)

        return _open

    def _build_logs_menu(self) -> "list":
        """「日志」子菜单 —— 按 :mod:`core.log_locations` 那张登记表出。

        **只列此刻真的存在的那些**。列一个点开是空的条目比不列更让人困惑:
        人会以为"日志是空的",而实际是这条链路压根没跑过。

        每一项的 tooltip 不是"这是什么",而是**什么时候该来看它** ——
        对着托盘找问题的人需要的是后者。
        """
        items = []
        for entry in existing_logs():
            items.append(pystray.MenuItem(f"{entry.label} / {entry.label_en}", self._log_opener(entry)))
        if items:
            items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("打开日志文件夹 / Open logs folder", self._open_logs_folder))
        return items

    def _build_measurements_menu(self) -> "list":
        """「本机模型实测」子菜单 —— 那几个数散在四个模块里，这儿是唯一并排的地方。

        关于一个型号，仓库里同时存着四种来路不同的数：目录声明的权重、**这台机器上
        那一份**的真实大小（Ollama 托管的问 Ollama，llama.cpp 那条问 ``models/``
        底下的 GGUF）、量过一次写进源码的驻留量、这台机器自己量的 KV 单价。
        排查「模型带不动」时第一个要问的就是它们，而在此之前没有任何一处把它们
        摆在一起过。

        **每一项都带着"这数哪来的"。** 一个没量过的 KV 单价写成 0，和量出来真的是
        0，在屏幕上必须长得不一样 —— 前者是"不知道"，后者是"知道它不要钱"。

        每次展开都重算：模型是跑着跑着才被量到的，菜单建一次就固定的话，启动时
        还没量到的那些永远不会更新。这一条与「日志」那个子菜单同理。

        算数不在这儿。托盘只负责显示 —— 两边各算一遍，迟早给出不同答案。

        **建菜单时也不算。** pystray 的 Windows 后端在「图标就绪」之前就把整棵菜单（含这个
        惰性子菜单）建一遍，而 ``setup`` 回调——我们判「图标真的出现了」、也是在里面才把
        ``icon.visible`` 置真的那一下——要等它建完才被调用。实测账里探硬件画像、问 Ollama、
        第一次 import 路由模块，冷机器上这几样排在一起，图标就迟迟不出现（真机：
        「8 秒内没出现在托盘区」）。所以这里只读缓存；没有或过期就丢给后台线程算，
        算完刷新一次菜单。
        """
        self._refresh_measurements_in_background()
        rows = self._measure_rows
        if rows is None:
            return [pystray.MenuItem("正在读取… / reading…", None, enabled=False)]
        if rows is False:
            return [pystray.MenuItem("读不到实测账 / measurements unavailable", None, enabled=False)]
        items: List = []
        from core.model_measurements_report import UNKNOWN

        for row in rows:
            kv = f"KV {row.kv_per_1k_mb} MB/1K" if row.kv_per_1k_mb > 0 else f"KV {UNKNOWN}"
            fit = f" · {row.fit}" if row.fit else ""
            label = f"{row.tag}  驻留 {row.runtime_mb} MB · {kv}{fit}"
            # 点开这一条 = 把整份账写成文件再打开。菜单里一行放不下全部来路。
            items.append(pystray.MenuItem(label, self._export_measurements))
        if items:
            items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("导出成日志文件 / Export as log", self._export_measurements))
        return items

    _MEASURE_TTL_S = 30.0

    def _refresh_measurements_in_background(self) -> None:
        """缓存没有或过期了，就在后台线程里重算一遍（同一时刻只算一遍）。

        图标就绪之前一律不启动：就绪前建菜单发生在 ``_mark_ready`` 里，那时起线程、
        算完又 ``update_menu`` 会与它同时重建菜单（Windows 后端的 ``_menu_handle`` 会被
        两个线程各销毁一次）。就绪后由 :meth:`_on_icon_ready` 起第一遍。
        """
        if not self._icon_ready or self._measure_busy:
            return
        if self._measure_rows is not None and time.monotonic() - self._measure_at < self._MEASURE_TTL_S:
            return
        self._measure_busy = True
        threading.Thread(target=self._compute_measurements, name="TrayMeasure", daemon=True).start()

    def _compute_measurements(self) -> None:
        try:
            from core.model_measurements_report import measurement_rows

            self._measure_rows = measurement_rows(*self._hardware_budget())
        except Exception as exc:  # noqa: BLE001
            logger.debug("读不到模型实测账: %s", exc)
            self._measure_rows = False
        finally:
            self._measure_at = time.monotonic()
            self._measure_busy = False
        icon = self._icon
        if icon is not None:
            try:
                icon.update_menu()
            except Exception:  # noqa: BLE001 —— 菜单刷新失败不影响托盘本身
                pass

    def _on_icon_ready(self, icon) -> None:
        """pystray 的 ``setup`` 回调：图标已就绪。置可见、标记就绪、起第一遍实测账。"""
        try:
            icon.visible = True
        except Exception:  # noqa: BLE001 —— 有的后端不认这个属性,不影响"已就绪"
            pass
        self._icon_ready = True
        self._refresh_measurements_in_background()

    def _hardware_budget(self) -> tuple:
        """(显存预算, 有没有显卡)。探不到就是 ``(None, None)`` —— **不是 (0, False)**。

        探不到和"探到这台机器没显卡"是两件事。给 0 的话，这份账里每一行都会写着
        「装不下」，而真相是没人问过。
        """
        try:
            from core.hardware_compute_profiler import get_hardware_profiler

            prof = get_hardware_profiler().profile_sync()
            return int(prof.max_model_size_mb), bool(prof.gpus)
        except Exception as exc:  # noqa: BLE001
            logger.debug("托盘探不到硬件画像: %s", exc)
            return None, None

    def _export_measurements(self, icon: object = None, item: object = None) -> None:
        """把整份实测账写进日志目录再打开 —— 所有者说「放成日志或者单独列一栏都可以」，
        这两样都做了：菜单里是一眼能看的摘要，这里是能存下来、能发给别人的那一份。
        """
        try:
            from core.model_measurements_report import (
                measurement_rows,
                render_report,
                report_filename,
            )

            budget, has_gpu = self._hardware_budget()
            text = render_report(measurement_rows(budget, has_gpu), budget)
            root = logs_root()
            root.mkdir(parents=True, exist_ok=True)
            target = root / report_filename()
            target.write_text(text, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("导出模型实测账失败: %s", exc)
            self._show_notification("本机模型实测 / Measurements", f"导出失败 / export failed:\n{exc}")
            return
        self._open_in_os(target)

    def _build_menu(self) -> "pystray.Menu":
        """右键菜单 —— **只放所有者点名要过的东西**。

        这里曾经是空的:所有者当时的要求是「把之前那九项全部删掉,暂时先不放任何
        东西」。后来点名加过两样,各自都有原话:

        * 「日志」—— 「但凡需要日志的统一放进右下角的托盘里」
        * 「本机模型实测」—— 「把以上所有模型跑过的测试数据也一块儿搁进右下角的托盘里」

        那九项一个都没回来。**再加一项之前先去看
        ``tests/test_unified_crash_logs.py`` 里的 ``_ASKED_FOR``** —— 那是这份名单的
        权威处,加了不记账,判据会红。

        另有一个 ``visible=False`` 的默认项。它不出现在右键菜单里,但 pystray 用
        「默认项」承接单击 —— 没有它,点托盘不会触发任何回调,这个图标就只是一张贴纸。

        停掉托盘的办法是结束 ``python main.py`` 那个进程,或由调用方拿 :meth:`stop`。
        """
        return pystray.Menu(
            pystray.MenuItem(
                _ACTIVATE_LABEL,
                self.open_panel,
                default=True,
                visible=False,
            ),
            pystray.MenuItem(
                _LOGS_LABEL,
                # 每次展开都重新出一遍 —— 日志是跑着跑着才出现的,
                # 菜单建一次就固定的话,启动时还没有的那些永远不会出现在里面。
                pystray.Menu(lambda: self._build_logs_menu()),
            ),
            pystray.MenuItem(
                _MEASURE_LABEL,
                # 同理:那几个数是模型被加载过才量到的,展开时才算。
                pystray.Menu(lambda: self._build_measurements_menu()),
            ),
        )

    # ── 生命周期 / Lifecycle ──

    def create(self) -> "pystray.Icon | None":
        """创建(但不启动)托盘图标 / Create the icon without running it."""
        if not _HAVE_TRAY:
            logger.error("系统托盘需要 pystray 与 Pillow / pystray and Pillow are required for the tray")
            return None

        icon_image = create_icon_image(self._current_status, pet=self._pet, react=self._react)
        if icon_image is None:
            return None
        from windows_service.pet_icon import state_key

        self._drawn_key = state_key(self._pet, self._react, self._current_status)

        self._icon = pystray.Icon(
            name="GalaxyV2",
            icon=icon_image,
            title=self._tooltip(self._current_status, self._pet),
            menu=self._build_menu(),
        )

        # 双击也走同一条路 / double-click takes the same path
        if hasattr(self._icon, "double_click"):
            self._icon.double_click = lambda icon: self.open_panel(icon, None)  # type: ignore[method-assign]

        return self._icon

    def run(self) -> None:
        """阻塞运行(必须在主线程)/ Run blocking (main thread only)."""
        if self._icon is None:
            self.create()
        if self._icon:
            logger.info("托盘启动中 / starting system tray ...")
            self._icon.run(setup=self._on_icon_ready)

    def run_detached(self, *, wait_s: float = 8.0) -> str:
        """在后台线程里跑,并**等到图标真的出现**再回来。

        Returns:
            空字符串 = 图标真的起来了;非空 = 起不来的原因(可直接显示给人)。

        为什么不是"起个线程就返回"(真机缺陷,所有者:托盘没出现在右下角)
        ----------------------------------------------------------------
        上一版是 ``thread.start()`` 之后立刻 ``return thread``,调用方只看
        "拿到对象了没"。可 ``icon.run()`` 是在**那个线程里**才开始跑的:它抛
        异常(Windows 上 shell 还没就绪、图标资源建不出来、后端不支持……)时,
        异常留在线程里,主线程什么都不知道 —— 屏幕上照样打
        ``✓ 系统托盘  右下角常驻``。**说的和现实相反**。

        现在用 pystray 自己的 ``setup=`` 回调:它是在**图标已经可见之后**才被
        调用的,所以那一下才是"真的起来了"的证据。线程里的异常也收进来,原样
        当作原因往外报。

        等不到也不拖住启动:到点就返回一句"没等到",托盘线程留着继续尝试 ——
        它后来自己起来了是好事,但在那之前屏幕上不许说它在。
        """
        started = threading.Event()
        failure: List[str] = []

        def _on_ready(icon) -> None:
            self._on_icon_ready(icon)
            started.set()

        def _body() -> None:
            try:
                if self._icon is None:
                    self.create()
                if self._icon is None:
                    failure.append("图标建不出来(见 logs/lumiv.log)")
                    started.set()
                    return
                logger.info("托盘启动中 / starting system tray ...")
                self._icon.run(setup=_on_ready)
            except Exception as exc:  # noqa: BLE001
                # 这一句是这次修复的核心:以前它只会消失在线程里。
                failure.append(f"{type(exc).__name__}: {exc}")
                logger.warning("托盘起不来 / tray failed to start: %s", exc, exc_info=True)
                self._discard_half_started_icon()
                started.set()

        thread = threading.Thread(target=_body, name="GalaxyTray", daemon=True)
        thread.start()
        self._thread = thread
        if not started.wait(wait_s):
            return f"{wait_s:.0f} 秒内没出现在托盘区(后台仍在尝试)"
        if failure:
            return failure[0]
        logger.info("托盘图标已出现 / tray icon is visible")
        return ""

    def _discard_half_started_icon(self) -> None:
        """``icon.run()`` 中途抛了:把半初始化的图标安静地丢掉。

        pystray 的 Windows 后端在 ``_mark_ready()`` 里构造菜单,之后才给 ``_thread``
        赋值;``_mark_ready()`` 一抛,图标就停在"``_running`` 为真、``_thread`` 不存在"。
        进程退出时它的 ``__del__`` 于是再抛一次(真机:``Exception ignored in
        Icon.__del__ … AttributeError: 'Icon' object has no attribute '_thread'``)——
        托盘失败本身已经如实报过,退出时不该再冒一段吓人的回溯。
        """
        icon, self._icon = self._icon, None
        if icon is None:
            return
        try:
            icon._running = False  # __del__ 只在"还在跑"时去碰 _thread
        except Exception:  # noqa: BLE001 —— 各后端属性不一,尽力而为
            pass

    def stop(self) -> None:
        """停掉托盘 / Stop the tray.

        菜单里没有退出项,所以这是**代码侧唯一的**停法。
        """
        if self._icon:
            self._icon.stop()
            self._icon = None
        if self._painter is not None:
            self._painter.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# 便捷函数 / Convenience helpers
# ---------------------------------------------------------------------------


def create_tray(
    galaxy_process: subprocess.Popen[str] | None = None,
    on_status_change: Callable[[str], None] | None = None,
) -> GalaxyTray | None:
    """建好托盘但不启动 / Build the tray without starting it.

    pystray 或 Pillow 缺席时返回 ``None`` —— **不抛异常**:托盘是可选表层,
    它不可用不该让整个启动失败。
    """
    if not _HAVE_TRAY:
        # 说的是**这一次**的真实原因(缺依赖 / 没有桌面 / 别的),不是一句写死的话。
        logger.warning("系统托盘不可用:%s", TRAY_UNAVAILABLE_REASON or "原因不明")
        return None

    tray = GalaxyTray(galaxy_process=galaxy_process, on_status_change=on_status_change)
    tray.create()
    return tray


def start_tray_in_thread(
    galaxy_process: subprocess.Popen[str] | None = None,
    on_status_change: Callable[[str], None] | None = None,
) -> GalaxyTray | None:
    """一步启动 / Create and start in one call.

    返回 ``GalaxyTray``,不可用时返回 ``None``。调用方可用
    ``tray.set_status("running" | "warning" | "error" | "offline")`` 更新状态。
    """
    tray = create_tray(galaxy_process, on_status_change)
    if tray is None:
        return None

    # 以前这里是 run_detached() + sleep(0.5) + 直接 return —— 睡够半秒不等于
    # 图标出现了。现在等的是 pystray 的"已可见"回调,等不到就如实返回原因。
    why = tray.run_detached()
    if why:
        return why
    tray.set_status("running")
    # 桌宠跟着在场状态变 —— 与面板、覆盖层那两只读同一份帧。
    tray.follow_presence()
    return tray


# ---------------------------------------------------------------------------
# 独立入口 / Standalone entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    if not _HAVE_TRAY:
        print("错误:需要 pystray 与 Pillow / ERROR: pystray and Pillow are required.")
        print("安装 / Install:  pip install pystray Pillow")
        sys.exit(1)

    _tray = create_tray()
    if _tray:
        _tray.set_status("running")
        print(
            "Galaxy V2 托盘已启动。点击图标打开面板;右键菜单是空的。\n"
            "Galaxy V2 tray is running. Click the icon to open the panel; "
            "the context menu is intentionally empty.\n"
            "停止 / To stop: Ctrl+C"
        )
        _tray.run()
    else:
        print("托盘创建失败 / failed to create tray icon")
        sys.exit(1)
