"""core/computer_use_loop.py — 桌面 computer use 自主闭环
===========================================================

补上此前缺失的最后一环。排查结论(真实现状):
  - 感知(看屏幕):DesktopPerceptionStore 的屏幕帧已注入每次请求 ✅
  - 执行(动手):Node_36/45 的 pyautogui/UIA 动作节点真实可用 ✅
  - 【循环】(截屏 → 决策 → 动作 → 再截屏 → 直到完成):不存在——
    grounded_planner 只规划一步,
    多步执行全靠前端反复调 /api/v1/ui/act。本模块补上这个内部自主循环。

循环形状(每步):
  1. 感知:取 DesktopPerceptionStore 里【新鲜】的屏幕帧(桌面覆盖层持续采集);
  2. 规划:把「任务 + 已执行步骤史 + 当前屏幕截图」交给视觉模型(经
     multi_llm_router,本地 Ollama VLM / 云端多模态均可);它的回答是一点点流出来的,写完整一个动作就先做一个
     (core.computer_use_thought)。每做一步之前,自己比一比要点的地方还是不是模型看到的样子,变了就停下重看;
     它在想的时候本机一直盯着,那一页已经换掉就不等它想完,直接重看;
  3. 安全门:动作必须在白名单内;
  4. 执行:交给桌面自动化整体(core.desktop_automation,经 Windows 执行仲裁器)——按现场挑方式:
     系统接口 → 控件(本仓 UIA)→ 坐标(桌面自动化节点 Node_45、桌面操作节点 Node_36);
     别的节点(如安卓)经 invoke_node 直接派,动作别名复用 core.routes.ui_act 的 _ACTION_ALIAS;
  5. 静置:等画面反应完、静下来,回到 1。等多久按这台电脑平时的反应(core.perception.screen_now.Pace),
     GALAXY_CU_SETTLE_S 填了就最多等那么久。
每一步都告诉说话的那一边正在做什么(core.change_of_mind.Course.doing),嘴上说的跟屏幕上发生的对得上。
人中途开口:手先停住;是改口就当场作废正在想的和没做的,带着新的话重看(core.change_of_mind)。
终止:模型宣布 done/fail、连着几次动手都没有新画面(卡住了)、人叫停,或感知不可用(如实报错,绝不闭眼乱点)。
不数步数:有进展就一直做下去;GALAXY_CU_MAX_STEPS 填了才有上限。

安全边界:
  - GALAXY_COMPUTER_USE=0 可整体关闭(默认开;本循环只能被显式调用——REST 端点
    或模型工具调用,不会自发启动);
  - 动作白名单之外一律拒绝(模型幻觉出的动作不会落到真实键鼠);
  - dry_run=True 只规划第一步不执行,供预览/确认。

依赖注入设计:perceive/plan/act 三个环节都可注入替身,单测不触网、不动真键鼠。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from functools import partial
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from core.change_of_mind import Ear
from core.computer_use_dialects import map_action_to_screen, measure_screenshot
from core.computer_use_island import action_word, island_finished, island_step
from core.computer_use_memory import ComputerUseEpisodicMemory
from core.computer_use_planner import (
    StepRecord,
    _parse_actions,
    _parse_tool_calls,
    _planner_system,
    _sketch,
    by_control,
    controls_text,
    on_control,
    pressed_name,
    pressed_on_the_way,
    script_messages,
    way_of,
    what_it_gets,
)
from core.computer_use_seen import Seen
from core.computer_use_thought import Headway, Thought
from core.desktop_automation import DESKTOP_NODE, NODE_ACTIONS, controls_in_front, foreground_app
from core.desktop_run import run_as_step
from core.desktop_simple import may_press
from core.desktop_timed import wrong_with
from core.llm_stream import TokenStream
from core.perception.screen_now import ScreenNow, news

logger = logging.getLogger("Galaxy.ComputerUse")

# 动作白名单:模型可用的全部动作(与 Node_36/45 真实能力对齐)。
# done/fail/wait 是循环控制动作,不派发到节点。
ALLOWED_ACTIONS = {
    "open",
    "click",
    "double_click",
    "right_click",
    "type",
    "press_key",
    "hotkey",
    "scroll",
    "move",
    "drag",
    "wait",
    "done",
    "fail",
    # 下面这些是对齐厂商动作集补的(2026-09)。此前它们在方言层被登记成"上游有、
    # 本仓执行侧没有",每次都只能跳过这一步 —— 而模型看不出是自己给错了还是
    # 这边不支持,下一轮往往原样再给一次,白白烧掉一步预算。
    "middle_click",
    "triple_click",
    "hold_key",
    "mouse_down",
    "mouse_up",
    "cursor_position",
    "zoom",
    "run",
    "together",
}

# 规范动作 → Node_36_UIAWindows 的动作名:只有一份,在桌面自动化登记表里(其它节点的别名映射
# 复用 core.routes.ui_act._ACTION_ALIAS,不另起一套)。
_N36_ACTION = NODE_ACTIONS

_DEFAULT_NODE = DESKTOP_NODE

#: 模型想的时候画面已经换了:它想的这些不算,重新看一眼。
_LOOK_AGAIN: Dict[str, Any] = {}


def computer_use_enabled() -> bool:
    """computer use 闭环是否启用(默认开;GALAXY_COMPUTER_USE=0 关)。"""
    raw = os.environ.get("GALAXY_COMPUTER_USE")
    if raw is None or raw.strip() == "":
        return True
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _max_steps() -> Optional[int]:
    """人定了步数上限就照着来;没定(或填 0)就没有上限,看有没有进展。"""
    try:
        return max(0, int(os.environ.get("GALAXY_CU_MAX_STEPS") or 0)) or None
    except ValueError:
        return None


def _settle_s() -> Optional[float]:
    """人定了动手后最多等多久就照着来;没定就按这台电脑平时的反应。"""
    try:
        raw = os.environ.get("GALAXY_CU_SETTLE_S", "").strip()
        return max(0.0, min(10.0, float(raw))) if raw else None
    except (TypeError, ValueError):
        return None


#: 连着放大看了这么多次还没动手,就按「没有进展」算。
_LOOKS = 3
#: 开始操作时,最多等覆盖层收光影多久(秒)。
_CLEAR_THE_STAGE_S = 1.5
#: 「等一下」一次最多等这么久(秒):画面一变就提前回来,一直没变就一次比一次等得久。
_LONGEST_WAIT_S = 60.0
#: 模型没答上来(断了一下、写坏了),隔这么久(秒)再问;都不行才停。
_ASK_AGAIN_S = (0.5, 2.0)


def _news(a: Any, b: Any) -> int:
    return (0 if a == b else 2) if isinstance(a, str) or isinstance(b, str) else news(a, b)


#: "还没去问"的哨兵。不能用 None —— None 是"问过了,拿不到",两者的下一步不同:
#: 前者该去问一次,后者不该再问,而且必须让每一步都知道坐标没换算过。
_SCREEN_SIZE_UNRESOLVED = object()

#: 规划粒度:``step`` = 一次一个动作(默认,今天在跑的);``script`` = 一次一小段脚本。
#:
#: 为什么要有 script:"翻到第三节,逐个勾七个开关"这种任务,七步之间根本没有需要
#: 重新判断的东西,逐步走就是七次往返、七张截图。上游(OpenAI 对 GPT-6 Astra)
#: 现在也推荐让模型写脚本、由调用方执行。
#:
#: 为什么默认还是 step:脚本一次改动界面上好几处,错了要回溯的范围也大。
#: 让人显式选,不替他决定。
_STRATEGY_ENV = "GALAXY_COMPUTER_USE_STRATEGY"
STRATEGY_STEP = "step"
STRATEGY_SCRIPT = "script"


def computer_use_strategy() -> str:
    """这一轮按哪种粒度规划。认不出的值一律回落 ``step``(并留痕)。"""
    raw = os.environ.get(_STRATEGY_ENV, STRATEGY_STEP).strip().lower()
    if raw in (STRATEGY_STEP, STRATEGY_SCRIPT):
        return raw
    logger.warning("%s=%r 认不出,按 %s 走", _STRATEGY_ENV, raw, STRATEGY_STEP)
    return STRATEGY_STEP


_NATIVE_TOOL_ENV = "GALAXY_COMPUTER_USE_NATIVE_TOOL"


def _native_tool_enabled() -> bool:
    """要不要向厂商声明**原生 computer 工具**。默认关。

    关着时规划走既有的提示词路径(模型按 planner prompt 回扁平 JSON),那条路今天在跑。
    开着时会额外声明 Anthropic 的内建 computer 工具 —— 这要求这一轮的路由确实落到
    支持内建工具的型号上,所以它是**显式开关**,不是自动推断:推断错了的表现是请求
    带着一个对方不认的工具声明出门,而那种错很难从日志看出来是这里造成的。
    """
    return os.environ.get(_NATIVE_TOOL_ENV, "0").strip().lower() in ("1", "true", "yes", "on")


async def _screen_size_via_node(node_id: str) -> Optional[Tuple[int, int]]:
    """问执行节点要**真实屏幕**尺寸(它 pyautogui.size() 得到的那个)。

    为什么必须问执行侧,而不是自己算:点击最终落在**它**的坐标系里。
    Node_36 / Node_45 都有 ``screen_size`` 这个动作。

    拿不到就返回 ``None`` —— 上层据此**不换算**并留痕,而不是假设跟截图一样大。
    """
    try:
        from core.node_invocation import InvocationSource, invoke_node  # noqa: PLC0415

        result = await invoke_node(
            node_id,
            "get_screen_size" if node_id == _DEFAULT_NODE else "screen_size",
            {},
            invocation_source=InvocationSource.UNKNOWN,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("取屏幕尺寸失败(%s),坐标将不换算: %s", node_id, exc)
        return None
    if not getattr(result, "success", False):
        logger.debug("节点没给出屏幕尺寸(%s),坐标将不换算", getattr(result, "error", "") or "无错误信息")
        return None
    inner = getattr(result, "result", None)
    if not isinstance(inner, dict):
        return None
    width, height = inner.get("width"), inner.get("height")
    try:
        if width and height:
            return int(width), int(height)
    except (TypeError, ValueError):
        pass
    logger.debug("屏幕尺寸返回里没有可用的 width/height,坐标将不换算")
    return None


async def _default_perceive() -> Optional[str]:
    """此刻的屏幕(base64,不带 data: 前缀)。感知没在看返回 None——绝不闭眼操作。"""
    try:
        return await ScreenNow().look()
    except Exception as exc:  # noqa: BLE001
        logger.debug("computer_use 感知读取失败: %s", exc)
        return None


async def _act_on_this_desktop(action: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """这一步交给桌面自动化整体(:mod:`core.desktop_automation`,经 Windows 执行仲裁器)做。

    整体按现场挑方式:系统接口 → 控件(本仓 UIA)→ 坐标(桌面自动化节点 Node_45、桌面操作节点 Node_36),顺序随这一步
    带的信息与前台程序上的战绩调整。Node_36 已经是坐标级里的一个后端 —— 整体都没做成就是没做成,这里**不再**
    另派一次节点(原先仲裁器失败后会再单独调一次 Node_36,同一步可能被做两遍)。

    只有仲裁器本身用不了(载不进来 / 抛异常)才返回 ``None``,由调用方走节点派发,今天能跑的不至于跑不了。

    没做成就把真正的原因说出来(哪个控件没了、要先批准……),模型才知道下一步该换什么办法。
    """
    try:
        from core.windows_execution_arbiter import get_windows_arbiter
    except Exception as exc:  # noqa: BLE001
        logger.debug("computer_use 取仲裁器失败,回落节点派发: %s", exc)
        return None
    try:
        result = await get_windows_arbiter().execute(
            action=action,
            params=params,
            device_id="local",
            structural_only=True,  # 视觉级就是 Computer Use 闭环本身:一个动作没做成,不该就此再起一个
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("computer_use 仲裁器执行异常,回落节点派发: %s", exc)
        return None
    detail = getattr(result, "result", None) or {}
    via = f"arbiter:{getattr(getattr(result, 'final_level', None), 'value', '')}"
    if detail.get("backend"):
        via += f"/{detail['backend']}"
    if getattr(result, "success", False):
        return {"success": True, "error": "", "via": via}
    tried = (a for a in getattr(result, "attempts", None) or [] if a.get("status") != "skipped")
    whys = list(dict.fromkeys(str(a["error"]) for a in tried if a.get("error")))
    return {"success": False, "error": ";".join(whys) or str(detail.get("error") or "各级都没做成"), "via": via}


async def _default_act(action: str, params: Dict[str, Any], node_id: str) -> Dict[str, Any]:
    """派发一步动作:本机桌面交给桌面自动化整体;别的节点(如安卓)经规范执行器直接派。"""
    from core.node_invocation import InvocationSource, invoke_node

    if action == "open":
        from core.system_api.opening import what_to_open

        target, why = await asyncio.to_thread(what_to_open, str(params.get("target") or ""))
        if why or node_id != _DEFAULT_NODE:
            return {"success": False, "error": why or "这台设备上不能直接打开"}
        done = await _act_on_this_desktop("launch_app", {"target": target})
        return done or {"success": False, "error": "桌面自动化用不了,没打开"}

    if node_id == _DEFAULT_NODE:
        # 只对本机桌面走整体:它的降级链是本机专用的,派到别的节点(如安卓)上没有意义。
        done = await _act_on_this_desktop(action, params)
        if done is not None:
            return done

    node_action = _N36_ACTION.get(action, action)
    if node_id != _DEFAULT_NODE:
        try:
            from core.routes.ui_act import _ACTION_ALIAS

            node_action = _ACTION_ALIAS.get(node_id, {}).get(action, node_action)
        except Exception:  # noqa: BLE001 — 别名表不可用则用规范名
            pass
    result = await invoke_node(
        node_id,
        node_action,
        params,
        invocation_source=InvocationSource.UNKNOWN,
    )
    return {
        "success": bool(getattr(result, "success", False)),
        "error": getattr(result, "error", "") or "",
    }


class ComputerUseLoop:
    """感知 → 规划 → 执行 → 再感知 的自主闭环。

    Args:
        router: 规划用 LLM 路由器(须支持多模态 message);None 则用统一路由器。
        perceive_fn: 替身感知(测试用);返回屏幕帧 base64 或 None。
        act_fn: 替身执行(测试用);签名 (action, params, node_id) -> {success, error}。
        node_id: 桌面操作节点,缺省 Node_36_UIAWindows。
        memory: 情景记忆替身(测试用);None 则用 ComputerUseEpisodicMemory()。
    """

    def __init__(
        self,
        router: Any = None,
        perceive_fn: Optional[Callable[[], Awaitable[Optional[str]]]] = None,
        act_fn: Optional[Callable[[str, Dict[str, Any], str], Awaitable[Dict[str, Any]]]] = None,
        node_id: str = _DEFAULT_NODE,
        memory: Any = None,
    ) -> None:
        self._router = router
        # 本机桌面:一双贯穿整个任务的眼睛 —— 动手前后各长什么样,它记得
        self._eyes = ScreenNow() if perceive_fn is None and node_id == _DEFAULT_NODE else None
        self._perceive = perceive_fn or (self._eyes.look if self._eyes else _default_perceive)
        self._act = act_fn or _default_act
        self._node_id = node_id
        self._ear = Ear()
        self._thought: Optional[Thought] = None
        self._front: Any = None  # 看那一眼时,最前面的窗口里有哪些控件(读不到是 None)
        self._seen = Seen()  # 这次任务里看过的画面、随手记下的
        self._task = ""  # 现在在做的这件事(他中途改口的话也在里面)
        self._looked_again = False  # 因为画面变了刚重看过一次,还没动手
        self._island_id = ""  # 这一轮在灵动岛上那张卡的 id(run() 里起名,dry_run 不上岛)
        # 情景记忆:失败的步骤(带截图)与任务结局写进跨模态记忆,开跑前召回一次。
        # 没配记忆后端时整体是 no-op —— 见 core/computer_use_memory 的说明。
        self._memory = memory if memory is not None else ComputerUseEpisodicMemory()

    def _get_router(self):
        if self._router is None:
            from core.multi_llm_router import get_llm_router

            self._router = get_llm_router()
        return self._router

    async def _real_size(self) -> Any:
        """真实屏幕多大(坐标要从截图换回去)。节点说不出来,就按自己截到的那张算。"""
        return await _screen_size_via_node(self._node_id) or (self._eyes.size if self._eyes else None)

    async def _look(self) -> Optional[str]:
        """看一眼:屏幕,和最前面那个窗口的控件清单(本机 Windows 才有)。"""
        if self._eyes is None:
            return await self._perceive()
        screen, self._front = await asyncio.gather(self._perceive(), controls_in_front())
        return screen

    async def _let_it_settle(self) -> None:
        """动手之后等界面反应完,下一眼看到的才是动手的结果。"""
        if self._eyes is not None:
            await self._eyes.settle(_settle_s())
        else:
            longest = _settle_s()
            await asyncio.sleep(1.0 if longest is None else longest)

    async def _plan_step(
        self,
        instruction: str,
        history: List[StepRecord],
        screen_b64: str,
        experience: str = "",
        experience_media: Optional[List[Dict[str, Any]]] = None,
        advice: str = "",
        stream: Optional[TokenStream] = None,
    ) -> List[Dict[str, Any]]:
        """看一眼:任务 + 步骤史 + 截图 (+ 过往经验) → 接下来的几个动作。拿不到是空。"""
        controls = controls_text(self._front, measure_screenshot(screen_b64)[0], self._eyes and self._eyes.size)
        now = self._seen.notes_text() + advice + controls
        more = self._seen.pictures(others=self._cloud_is_looking())
        if experience_media:
            more += [
                {"type": "text", "text": "下面是记忆里与此相关的过往画面/声音(供参照,不是现状):"},
                *experience_media,
            ]
        messages = [
            {"role": "system", "content": _planner_system(self._node_id)},
            {"role": "user", "content": what_it_gets(instruction, experience, history, now, screen_b64, more)},
        ]
        # 厂商原生 computer 工具:默认**关**。开了才声明。
        #
        # 为什么默认关:开着就意味着这条请求必须落到支持内建工具的 Anthropic 型号上,
        # 而路由是按 task_type 选的,选到别家就会带着一个别家不认的工具声明出门。
        # 关着时走的是既有的提示词路径 —— 那条路今天在跑,不能因为加了这个而变。
        #
        # 尺寸从**这一张截图**量(见 anthropic_tool_for_screenshot),量不出就不声明:
        # 声明一个错的分辨率不会报错,只会让每一次点击都偏,那比不声明糟得多。
        tools = None
        if _native_tool_enabled():
            from core.computer_use_dialects import anthropic_tool_for_screenshot  # noqa: PLC0415

            tool, why = anthropic_tool_for_screenshot(screen_b64)
            if tool is None:
                logger.warning("已开启原生 computer 工具,但这一步没声明成: %s —— 本步回落提示词路径", why)
            else:
                tools = [tool]
                logger.debug("声明原生 computer 工具: %dx%d", tool["display_width_px"], tool["display_height_px"])

        try:
            resp = await asyncio.wait_for(
                self._get_router().chat(
                    messages=messages, task_type="agent_control", max_tokens=2048, tools=tools, stream=stream
                ),
                timeout=60.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("computer_use 规划调用失败: %s", exc)
            return []
        # 原生工具走的是 tool_calls,不是 content。两条都试:方言表本来就吃 Anthropic
        # 的 tool_use 形状,所以这里只需要把它交给同一个解析口。
        return _parse_actions(getattr(resp, "content", "") or "") or _parse_tool_calls(
            getattr(resp, "tool_calls", None)
        )

    def _cloud_is_looking(self) -> bool:
        """看图的是不是云端。只剩本地模型时多看一张图要多等好几秒:不自动多带,它要看自己翻。"""
        clouds = getattr(self._get_router(), "cloud_provider_names", None)
        return clouds is None or bool(clouds())

    async def _not_as_seen(self, action: str, params: Dict[str, Any], *, first: bool) -> bool:
        """这一步还能不能照着模型看的那一眼做。

        那一眼之后还没动过手(``first``):明摆着变了才算变。已经动过手了:说不准、看不了现场,都得重看。
        """
        if action == "run":  # 脚本不看屏幕
            return False
        if not first and (self._eyes is None or action in ("done", "fail")):
            return True
        if self._eyes is None or (first and self._looked_again):
            return False  # 刚为这个重看过一次了:要点的东西就是一直在动,照做
        x, y = params.get("x", params.get("from_x")), params.get("y", params.get("from_y"))
        spot = (x, y) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else None
        return await self._eyes.moved_on(spot) if first else not await self._eyes.still_as_seen(spot)

    async def _next_from(self, thought: Thought) -> Optional[Dict[str, Any]]:
        """模型写出的下一个动作;没有了是 None。它看的那一页在它想的时候已经换掉,给 :data:`_LOOK_AGAIN`。"""
        if thought.taken or self._eyes is None:
            return await thought.next()
        first, turned = asyncio.ensure_future(thought.next()), asyncio.ensure_future(self._eyes.page_turned())
        try:
            await asyncio.wait({first, turned}, return_when=asyncio.FIRST_COMPLETED)
            return await first if first.done() or self._looked_again else _LOOK_AGAIN
        finally:
            first.cancel()
            turned.cancel()

    async def _ask_for_script(
        self,
        instruction: str,
        history: List[StepRecord],
        screen_b64: str,
        experience: str = "",
    ) -> str:
        """问模型要一段脚本。拿不到返回空串。"""
        messages = script_messages(instruction, history, screen_b64, experience)
        try:
            resp = await asyncio.wait_for(
                self._get_router().chat(messages=messages, task_type="agent_control", max_tokens=800),
                timeout=60.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("脚本规划调用失败: %s", exc)
            return ""
        text = (getattr(resp, "content", "") or "").strip()
        # 模型常常还是套了代码块,尽管提示词说了不要 —— 剥掉,不因为这个整段拒绝。
        if "```" in text:
            import re as _re  # noqa: PLC0415

            m = _re.search(r"```(?:python)?\s*([\s\S]*?)```", text)
            if m:
                text = m.group(1).strip()
        return text

    async def _journaled_act(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """派发一个动作 —— 先记意图再动手，动完记结果（见 core.action_journal）。

        两种模式（逐步 / 脚本）都从这一个口子出去，所以「被叫停时正在飞的那一步结果
        不明」只在这里记一遍。
        """
        from core.action_journal import OUTCOME_FAILED, journaled  # noqa: PLC0415

        with journaled("computer_use", action, params) as entry:
            out = await self._act(action, params, self._node_id)
            if not out.get("success"):
                entry.outcome, entry.error = OUTCOME_FAILED, str(out.get("error", ""))
            return out

    async def _ask(
        self,
        instruction: str,
        steps: List[StepRecord],
        screen: str,
        experience: str,
        experience_media: Optional[List[Dict[str, Any]]],
        advice: str,
        sink: TokenStream,
    ) -> List[Dict[str, Any]]:
        return await self._plan_step(
            instruction, steps, screen, experience, experience_media, advice=advice, stream=sink
        )

    def _say_what(self, index: int, action: str, reason: str) -> None:
        """此刻正在做什么:灵动岛和说话的那一边同时知道。"""
        what = reason.removeprefix("正在") or action_word(action)
        if self._island_id:
            island_step(self._island_id, index, what)
        self._ear.doing(what)

    async def _wait_for_it(self, seconds: Any, idle: int) -> None:
        """「等一下」:画面变了就提前回来;连着等了几次都没变,一次比一次等得久。"""
        try:
            asked = max(0.1, float(seconds))
        except (TypeError, ValueError):
            asked = 1.0
        longest = min(_LONGEST_WAIT_S, asked * 2**idle)
        if self._eyes is not None:
            await self._eyes.wait_for_change(longest)
        else:
            await asyncio.sleep(longest)

    async def _run_one_script(
        self,
        instruction: str,
        steps: List[StepRecord],
        screen: str,
        experience: str,
        experience_media: Optional[List[Dict[str, Any]]],
        screen_size: Any,
        index: int,
        t0: float,
    ) -> Optional[Dict[str, Any]]:
        """问一段脚本并跑掉它。返回 ``None`` 表示"这一段跑完了,接着下一轮"。

        返回 dict 就是整个任务结束了(模型收尾、或者这一段出错到跑不下去)。
        """
        from core.desktop_script import run_script  # noqa: PLC0415

        source = await self._ear.unless_changed(self._ask_for_script(instruction, steps, screen, experience))
        if self._ear.news:
            return None
        if not source:
            return {
                "success": False,
                "stop_reason": "plan_failed",
                "message": "规划模型没给出可用的脚本",
                "steps": [s.to_dict() for s in steps],
            }

        shot_size, _ = measure_screenshot(screen)
        dispatched: List[str] = []

        async def _dispatch(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
            # 白名单在这里也要过 —— 脚本层已经限死了能调哪些函数,但这条
            # 不变式的权威是 ALLOWED_ACTIONS,两处对不上时以它为准。
            if action not in ALLOWED_ACTIONS:
                return {"success": False, "error": f"动作不在白名单: {action}"}
            if not await self._ear.clear_to_act():
                return {"success": False, "error": "他改口了,后面的没做"}
            mapped, why = map_action_to_screen(
                {"action": action, **params}, shot_size=shot_size, screen_size=screen_size
            )
            if why:
                logger.debug("坐标: %s", why)
            call_params = {k: v for k, v in mapped.items() if k != "action"}
            dispatched.append(action)
            return await self._journaled_act(action, call_params)

        result = await run_script(source, _dispatch)
        rec = StepRecord(
            index,
            f"script({result.executed}个动作)",
            {"source": source, "actions": result.actions},
            reason=f"脚本模式 · {', '.join(dispatched[:6])}{'…' if len(dispatched) > 6 else ''}",
            dispatched=bool(dispatched),
            success=result.ok,
            error=result.error,
        )
        steps.append(rec)

        if self._ear.news:
            return None
        if result.terminal:
            return {
                "success": result.terminal == "done",
                "stop_reason": result.terminal,
                "message": f"脚本自行收尾({result.terminal}),共执行 {result.executed} 个动作",
                "steps": [s.to_dict() for s in steps],
                "duration_s": round(time.monotonic() - t0, 1),
            }
        if not result.ok:
            return {
                "success": False,
                "stop_reason": "script_failed",
                "message": result.error,
                "steps": [s.to_dict() for s in steps],
                "duration_s": round(time.monotonic() - t0, 1),
            }
        return None

    async def run(self, instruction: str, *, max_steps: Optional[int] = None, dry_run: bool = False) -> Dict[str, Any]:
        """跑完整个任务闭环,返回 {success, stop_reason, message, steps}。

        全程置位仲裁器的递归保护标记：本闭环运行期间，任何回到仲裁器的动作都不得
        再降级到第 4 级(VLM)——那一级又会委托回本闭环，就是无限递归。标记由闭环
        自己持有而不是只在「被仲裁器叫起来」时置位：从 REST 路由/工具直接进来的
        那条路同样会发出动作，同样要防。
        """
        try:
            from core.windows_execution_arbiter import _in_computer_use_loop

            _guard_token = _in_computer_use_loop.set(True)
        except Exception:  # noqa: BLE001 — 仲裁器不可用时闭环照常跑
            _guard_token = None
        # 这一整段它在动这台机器的键鼠（本闭环只打 device_id="local"）—— 告诉在场层：
        # 岛上写「正在操作」，人按 Esc 能停。
        # dry_run 不算：它只规划、不落手，报成在操作是一句假话。
        from contextlib import nullcontext

        from core.approval_gate import part_of
        from core.liminal_activity import acting as _acting

        # 灵动岛上那张「桌面操作 第 k 步」的卡(core.island_cards):每一步原地更新,跑完由结论那张接替。
        # dry_run 不上岛:它没动这台机器。
        self._island_id = "" if dry_run else f"cu:{uuid.uuid4().hex[:12]}"
        try:
            # 要人点头的那几步(双击、组合键、拖动……)合成一次问:批的是「操作电脑:做这件事」
            with (
                part_of("computer_use:desktop", f"操作电脑:{instruction}"),
                nullcontext() if dry_run else _acting("computer_use"),
            ):
                result = await self._run_guarded(instruction, max_steps=max_steps, dry_run=dry_run)
        finally:
            if self._thought is not None:  # 做完了、被叫停了:还在写的别再写
                self._thought.drop()
                self._thought = None
            if _guard_token is not None:
                from core.windows_execution_arbiter import _in_computer_use_loop as _cv

                _cv.reset(_guard_token)
        if self._island_id:
            result["run_id"] = self._island_id
            island_finished(self._island_id, result)

        # 结局写在这一层,而不是 _run_guarded 里:那个函数有好几个 return 点
        # (disabled / bad_request / no_perception / plan_failed / action_rejected /
        # loop_detected / stuck / done|fail / max_steps),逐个补写必然漏掉一个,而漏掉的
        # 多半是最少见、也最值得记的那条退出路径。这里收成一处。
        #
        # dry_run 不写:它没有真的操作任何东西,记进去只会污染召回。
        # 模型说做完了的,也先不写:那只是它自己说的,等核对过屏幕再写(core.computer_use_verdict.settle)。
        if not dry_run and result.get("stop_reason") != "done":
            await self._write_outcome(self._task or instruction, result)
        # 记下的内容放在前面:交代这件事的那一边要用的往往就是它们
        did = [d for s in result.get("steps") or [] for d in s.get("did", ())]
        return {**({"notes": self._seen.notes} if self._seen.notes else {}), **({"did": did} if did else {}), **result}

    async def _write_outcome(self, instruction: str, result: Dict[str, Any]) -> None:
        """把一次运行的结局写进情景记忆。

        结局不带截图 —— 它是对整段情景的总结,不对应某一个具体画面;而失败的那些
        步骤已经各自带着自己的截图了。:mod:`core.computer_use_memory` 在没有截图时
        会退回纯文本写入。
        """
        try:
            await self._memory.remember_outcome(
                instruction,
                success=bool(result.get("success")),
                stop_reason=str(result.get("stop_reason", "")),
                message=str(result.get("message", "")),
                step_count=len(result.get("steps") or []),
            )
        except Exception as exc:  # noqa: BLE001 — 记不上结局不该改变任务的返回值
            logger.debug("情景记忆结局写入失败(不影响返回): %s", exc)

    async def _run_guarded(
        self, instruction: str, *, max_steps: Optional[int] = None, dry_run: bool = False
    ) -> Dict[str, Any]:
        """闭环本体。调用方必须是 :meth:`run`（它负责递归保护标记的置位与复位）。"""
        # 真实屏幕尺寸每轮只问一次执行节点。哨兵值区分"还没问"与"问了但拿不到"——
        # 后者是 None,意味着这一轮全程都不换算坐标(并且每一步都会留痕)。
        screen_size: Any = _SCREEN_SIZE_UNRESOLVED
        if not computer_use_enabled():
            return {
                "success": False,
                "stop_reason": "disabled",
                "message": "computer use 已被 GALAXY_COMPUTER_USE=0 关闭",
                "steps": [],
            }
        if not (instruction or "").strip():
            return {"success": False, "stop_reason": "bad_request", "message": "instruction 不能为空", "steps": []}

        limit = max_steps or _max_steps()
        self._ear, self._seen, self._task = Ear(), Seen(), instruction
        steps: List[StepRecord] = []
        t0 = time.monotonic()

        # 开跑前召回一次,整轮复用。不每步召回:那会把提示词撑大,也会把一次运行的
        # 延迟乘上步数,而「过往经验」在一个任务里基本是恒定的。
        # 裸调是不行的:契约是「记忆坏掉不该中断一个正在操作真实键鼠的闭环」,
        # 而这个契约必须在**调用点**成立。默认实现自己吞异常,但注入进来的替身
        # (或将来换的另一个实现)不一定守规矩 —— 这条 try 是最初漏掉的,被
        # tests/test_computer_use_memory.py::test_记忆层抛异常时任务照常完成 抓到。
        experience_media: List[Dict[str, Any]] = []
        try:
            # 一次召回,两样东西:文字进提示词,画面(如果开了回放)作为内容部件带走。
            # 走 ``recall_experience_parts`` 而不是两次召回 —— 召回本身要打向量库,
            # 打两遍既慢又可能因为并发写入拿到两份不一样的结果。
            parts = await self._memory.recall_experience_parts(instruction)
            experience = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
            experience_media = [p for p in parts if p.get("type") != "text"]
        except Exception as exc:  # noqa: BLE001
            logger.debug("情景记忆召回失败(不影响任务): %s", exc)
            experience = ""
        if experience:
            logger.info("computer_use 召回到过往经验 %d 条", experience.count("\n") + 1)
        if experience_media:
            logger.info("computer_use 这一轮带回了 %d 项过往画面/声音", len(experience_media))

        if self._eyes is not None:  # 覆盖层的光影从屏幕上收干净了再看第一眼
            await self._eyes.settle(_CLEAR_THE_STAGE_S)

        headway = Headway(self._eyes.news if self._eyes else _news)
        acted = blank = looks = 0  # 上次看屏幕时做到第几步;模型连着几次没答上来;连着放大看了几次
        thought: Optional[Thought] = None  # 看完那一眼模型在想的这一段
        screen: Optional[str] = None
        while not limit or len(steps) < limit:
            i = len(steps) + 1
            if self._ear.news:
                if thought is not None:
                    thought.drop()
                thought = None
                instruction += "".join(f"\n(做到一半他又说,以这句为准:{w})" for w in self._ear.take())
                self._task = instruction
                headway.reset()
            if thought is None:
                # ── 1. 感知 ────────────────────────────────────────────────
                if self._island_id and not steps:
                    island_step(self._island_id, i, "看屏幕")
                screen = await self._look()
                if not screen:
                    return {
                        "success": False,
                        "stop_reason": "no_perception",
                        "message": (
                            "拿不到新鲜的屏幕画面——桌面覆盖层的屏幕感知未开启或未授权。"
                            "请在 Electron 弹窗允许屏幕采集(或设 GALAXY_DESKTOP_PERCEPTION=1)后重试。"
                        ),
                        "steps": [s.to_dict() for s in steps],
                    }
                picture = self._eyes.seen if self._eyes else None
                picture = picture if picture is not None else _sketch(screen)
                headway.look(picture, len(steps) > acted)
                self._seen.add(i, screen, picture, headway.stood)
                where = foreground_app() if self._eyes else ""
                if steps and steps[-1].action != "zoom":
                    steps[-1].after = headway.after
                acted = len(steps)
                if headway.stuck:
                    return {
                        "success": False,
                        "stop_reason": "stuck",
                        "message": f"连着 {headway.idle} 次动手都没有新的画面({headway.after}),像是卡住了,先停在这里",
                        "steps": [s.to_dict() for s in steps],
                        "duration_s": round(time.monotonic() - t0, 1),
                    }

                # ── 2'. 脚本模式 ───────────────────────────────────────────
                # 一次问出一小段脚本,而不是一个动作。语言是受限的(见
                # core.desktop_script:不能 import、不能属性调用、循环上界必须是字面量),
                # 而且**解释执行,不 exec** —— 受限命名空间的 exec 是出了名的能逃。
                # 每一个动作照样过坐标换算 + 白名单 + 同一条派发路径,一步都没绕。
                if computer_use_strategy() == STRATEGY_SCRIPT:
                    if screen_size is _SCREEN_SIZE_UNRESOLVED:
                        screen_size = await self._real_size()
                    outcome = await self._run_one_script(
                        instruction, steps, screen, experience, experience_media, screen_size, i, t0
                    )
                    if outcome is not None:
                        return outcome
                    await self._let_it_settle()
                    continue

                # ── 2. 规划 ────────────────────────────────────────────────
                thought = Thought(
                    partial(self._ask, instruction, list(steps), screen, experience, experience_media, headway.advice())
                )
                self._thought = thought
            planned = await self._ear.unless_changed(self._next_from(thought))
            if self._ear.news:
                continue
            first = thought.taken == 1
            if not planned:
                thought.drop()
                done_with_it, thought = thought.taken > 0, None
                if planned is _LOOK_AGAIN:
                    logger.info("computer_use:模型还在想,画面已经换了,重看一眼")
                    self._looked_again, self._seen.closer = True, None
                elif not done_with_it:
                    if blank == len(_ASK_AGAIN_S):
                        return {
                            "success": False,
                            "stop_reason": "plan_failed",
                            "message": "规划模型未返回可解析的动作 JSON",
                            "steps": [s.to_dict() for s in steps],
                        }
                    await asyncio.sleep(_ASK_AGAIN_S[blank])
                    blank += 1
                continue
            blank = 0
            self._seen.note(planned.pop("note", None))
            # ── 2.5 坐标归位 ───────────────────────────────────────────
            # 模型给的坐标属于**它看到的那张截图**;手最终点在**真实屏幕**上。
            # 两边尺寸一旦不同(DPI 缩放、采集端压缩),每一次点击都按同一个比例偏,
            # 而且不报错 —— 界面看着"差不多点对了",只是总差一点。
            # 判据在 core.computer_use_dialects.map_action_to_screen:
            # 有一边不知道就**不换算**并标 coord_space=screenshot,绝不假设 1:1。
            if screen_size is _SCREEN_SIZE_UNRESOLVED:
                screen_size = await self._real_size()
            shot_size, _shot_why = measure_screenshot(screen)
            said = {k: v for k, v in planned.items() if k not in ("action", "reason")}
            planned, _coord_why = map_action_to_screen(planned, shot_size=shot_size, screen_size=screen_size)
            if _coord_why:
                logger.info("坐标: %s", _coord_why)

            planned, why_not = on_control(planned, self._front)
            if "on" in said:  # 编号只属于那一眼的清单,以后看步骤史得靠名字
                said["on"] = planned.get("name") or said["on"]

            action = str(planned.get("action", "")).strip().lower()
            reason = str(planned.get("reason", ""))
            params = {k: v for k, v in planned.items() if k not in ("action", "reason")}
            if action in ALLOWED_ACTIONS and await self._not_as_seen(action, params, first=first):
                logger.info("computer_use:画面跟刚才看的不一样了,后面的先不做,重看一眼")
                thought.drop()
                thought, self._looked_again = None, first
                continue

            # ── 3. 安全门 ──────────────────────────────────────────────
            if action not in ALLOWED_ACTIONS:
                rec = StepRecord(i, action, params, reason, error=f"动作不在白名单: {action}")
                steps.append(rec)
                return {
                    "success": False,
                    "stop_reason": "action_rejected",
                    "message": f"模型给出的动作 '{action}' 不在白名单内,已拒绝执行",
                    "steps": [s.to_dict() for s in steps],
                }

            # 终止动作
            if action in ("done", "fail"):
                steps.append(StepRecord(i, action, params, reason, success=(action == "done")))
                return {
                    "success": action == "done",
                    "stop_reason": action,
                    "message": str(params.get("result", "")) or reason,
                    "task": instruction,
                    "way": way_of(steps),
                    "steps": [s.to_dict() for s in steps],
                    "duration_s": round(time.monotonic() - t0, 1),
                }

            if action == "zoom" and not dry_run:
                thought.drop()
                thought = None
                why = await self._seen.look_closer(screen, params, self._eyes and self._eyes.whole)
                steps.append(StepRecord(i, action, params, reason, success=not why, error=why))
                looks += 1
                acted = len(steps) - (looks > _LOOKS)  # 只是看得仔细一点,不算动手;一直看不动手就算
                continue

            # 同一个动作做了两次画面都没变,还要再来一遍 → 判定原地打转
            what = {k: v for k, v in params.items() if k != "ref"}  # 凭证每看一眼换一次
            sig = f"{action}:{json.dumps(what, sort_keys=True, ensure_ascii=False)}"
            if first and not headway.starts_with(sig):
                steps.append(StepRecord(i, action, params, reason, error="重复动作循环"))
                return {
                    "success": False,
                    "stop_reason": "loop_detected",
                    "message": "同一个动作做了两次都没有反应,还要再做一遍,判定为死循环,已中止",
                    "steps": [s.to_dict() for s in steps],
                }

            if not dry_run and not await self._ear.clear_to_act():
                continue
            pressed = pressed_name(action, params, self._front)
            rec = StepRecord(
                i, action, params, reason, said=said, on=str(params.get("name") or "") or pressed, where=where
            )

            # ── 4. 执行 ────────────────────────────────────────────────
            if dry_run:
                rec.error = "dry_run:未执行"
                steps.append(rec)
                return {
                    "success": True,
                    "stop_reason": "dry_run",
                    "message": f"dry-run:第一步将执行 {action}({params}) — {reason}",
                    "steps": [s.to_dict() for s in steps],
                }

            self._looked_again, self._seen.closer, looks = False, None, 0
            self._say_what(i, action, reason)
            if action == "wait":
                await self._wait_for_it(params.get("seconds"), headway.idle)
                rec.dispatched = True
                rec.success = True
            elif action == "run" and self._node_id == DESKTOP_NODE:
                await run_as_step(rec, self._ear)
                thought.drop()
                thought = None  # 后面怎么做,得看脚本打印了什么
            else:
                if action == "together":
                    why_not = wrong_with(params.get("moves"))
                for name in [] if why_not else pressed_on_the_way(action, params, self._front):
                    why_not = why_not or await may_press(name, self._front.root.label)
                out: Any = {"error": why_not}
                if not why_not:
                    doing = self._journaled_act(*by_control(action, params))  # 做得久的,他改口就当场停
                    out = await (self._ear.unless_changed(doing) if action == "together" else doing)
                if out is None:
                    out = {"error": "他改口了,做到一半停下了"}
                rec.dispatched = not why_not
                rec.success = bool(out.get("success"))
                rec.error = str(out.get("error", ""))
            if rec.got and rec.got not in [s.got for s in steps]:  # 屏幕上看不出来,但有了新结果
                headway.reset()
                acted = i
            steps.append(rec)
            logger.info(
                "computer_use 步骤%d: %s %s → %s",
                i,
                action,
                {k: v for k, v in params.items() if k != "script"},
                "ok" if rec.success else f"失败:{rec.error}",
            )

            # 只记失败:顺利走过去的步骤下次也会顺利走过去,而失败那一步才是下次
            # 需要知道的。带上**当时那张截图** —— 让下次能凭「这个界面」召回,
            # 而不只是凭任务描述的字面相似。
            if not rec.success and not self._ear.news:
                if thought is not None:
                    thought.drop()  # 后面的是照着「这一步成了」想的
                thought = None
                try:
                    await self._memory.remember_failure(
                        instruction,
                        index=i,
                        action=action,
                        params={**said, "coord_space": "screenshot"},  # 跟一起记下的那张截图同一套坐标
                        error=rec.error,
                        screen_b64=screen,
                    )
                except Exception as exc:  # noqa: BLE001 — 同上:写不进记忆不该中断操作
                    logger.debug("情景记忆失败步骤写入失败(不影响任务): %s", exc)

            # ── 5. 静置后进入下一轮感知 ────────────────────────────────
            if action != "wait":
                await self._let_it_settle()

        return {
            "success": False,
            "stop_reason": "max_steps",
            "message": f"达到步数上限({limit})任务仍未完成",
            "steps": [s.to_dict() for s in steps],
            "duration_s": round(time.monotonic() - t0, 1),
        }


async def run_computer_use_task(
    instruction: str,
    *,
    max_steps: Optional[int] = None,
    dry_run: bool = False,
    node_id: str = _DEFAULT_NODE,
    verify: bool = True,
) -> Dict[str, Any]:
    """模块级便捷入口(REST 路由、openclawd 工具、仲裁器视觉级都调这里)。

    模型说「做完了」只是自报:跑完之后交给 :mod:`core.computer_use_verdict` 独立核对、定四值裁决,没收口的
    后台再做一次、仍不行进隔离队列。``verify=False`` 只给那次后台重做自己用(它自己会再核对一次)。
    """
    loop = ComputerUseLoop(node_id=node_id)
    result = await loop.run(instruction, max_steps=max_steps, dry_run=dry_run)
    if not verify or dry_run:
        return result
    from core.computer_use_verdict import settle

    return await settle(instruction, result)


COMPUTER_USE_LOOP_AUTHORITY: str = (
    "COMPUTER_USE_LOOP_V1: core/computer_use_loop.py | "
    "感知(DesktopPerceptionStore 屏幕帧)→规划(视觉模型经统一路由器,写出一个做一个)→安全门(动作白名单+"
    "有没有进展)→执行(本机经桌面执行仲裁器按现场挑后端,core.desktop_automation;仲裁器不可用才派节点)"
    "→静置再感知 的自主闭环;模型说做完了只是自报,裁决由 core.computer_use_verdict 独立核对后给. "
    "入口: run_computer_use_task() / POST /api/v1/computer-use/task / computer_use__run 工具."
)
