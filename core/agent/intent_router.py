"""
core/agent/intent_router.py
============================
意图路由器 — 判定"聊天 vs 任务执行"

只按规则判（零延迟）。标签给界面和任务登记用，不决定模型手里有没有工具。

输出标准化 IntentResult（Pydantic 模型）：
  - mode: "chat_only" | "task_execute" | "hybrid"
  - confidence: 0.0 – 1.0
  - task_hint: 任务简述（task_execute / hybrid 时填充）
  - raw_intent: 底层意图标签（复用 ai_intent.ParsedIntent）
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from core.anticipatory_context import strip_appended_annotations

logger = logging.getLogger("Galaxy.Agent.IntentRouter")

# ──────────────────────────────────────────────────────────────────────────────
# 数据模型
# ──────────────────────────────────────────────────────────────────────────────


class IntentMode:
    CHAT_ONLY = "chat_only"
    TASK_EXECUTE = "task_execute"
    HYBRID = "hybrid"


class IntentResult(BaseModel):
    """标准化意图路由结果。"""

    mode: str = IntentMode.CHAT_ONLY
    """处理模式：chat_only / task_execute / hybrid"""

    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    """分类置信度"""

    task_hint: str = ""
    """任务简述（task_execute / hybrid 时非空）"""

    raw_intent: str = "chat"
    """底层意图标签（来自 ai_intent.ParsedIntent.intent 或规则推断）"""

    method: str = "rules"
    """分类方法：rules"""

    latency_ms: float = 0.0
    """分类耗时（毫秒）"""

    def is_execution(self) -> bool:
        """是否需要进入执行链路（task_execute 或 hybrid）。"""
        return self.mode in (IntentMode.TASK_EXECUTE, IntentMode.HYBRID)


# ──────────────────────────────────────────────────────────────────────────────
# 规则引擎
# ──────────────────────────────────────────────────────────────────────────────

# 高置信度任务执行关键词（命中即为 task_execute）
_TASK_KW_HIGH: List[str] = [
    # 中文 — 设备控制
    "打开",
    "关闭",
    "启动",
    "运行",
    "安装",
    "卸载",
    "截图",
    "截屏",
    "点击",
    "滑动",
    "输入",
    "搜索",
    "发送",
    "下载",
    "上传",
    "复制",
    "粘贴",
    "传输",
    "同步",
    "分享",
    "拍照",
    "录屏",
    "录音",
    "播放",
    "暂停",
    "停止",
    "查看电量",
    "查看状态",
    "连接设备",
    "断开设备",
    "帮我操作",
    "帮我执行",
    "帮我控制",
    "在手机上",
    "在电脑上",
    "在平板上",
    "在设备上",
    "切换应用",
    "返回桌面",
    "锁屏",
    "解锁",
    "传到手机",
    "传到电脑",
    "发到手机",
    "发到电脑",
    "跨设备",
    "同步剪贴板",
    "设备间",
    # 中文 — 任务/工具
    "帮我写",
    "帮我生成",
    "帮我分析",
    "帮我总结",
    "帮我查",
    "帮我做",
    "帮我完成",
    "帮我处理",
    "帮我创建",
    "帮我规划",
    "执行",
    "运行代码",
    "调用",
    "生成",
    "创建文件",
    "创建目录",
    "读取文件",
    "写入文件",
    "删除文件",
    "搜索文件",
    "提交",
    "部署",
    "构建",
    "测试",
    # 中文 — 通用任务动词（带明确宾语场景）
    "做一个",
    "做个",
    "做一份",
    "制作一个",
    "制作一份",
    "写一个",
    "写一段",
    "写代码",
    "写脚本",
    "写报告",
    "创建一个",
    "创建一份",
    "生成一个",
    "生成一份",
    "分析一下",
    "分析这个",
    "分析数据",
    "分析代码",
    "总结一下",
    "整理一下",
    "规划一下",
    "实现一个",
    "实现功能",
    "完成任务",
    # 英文
    "open ",
    "close ",
    "launch ",
    "run ",
    "install ",
    "uninstall ",
    "click ",
    "swipe ",
    "type ",
    "screenshot",
    "send ",
    "download ",
    "upload ",
    "execute ",
    "control ",
    "operate ",
    "on my phone",
    "on my pc",
    "on device",
    "on android",
    "take photo",
    "record ",
    "play ",
    "pause ",
    "stop ",
    "write code",
    "generate ",
    "create file",
    "read file",
    "delete ",
    "search for",
    "find file",
    "deploy ",
    "build ",
    "commit ",
    # 英文 — 通用任务动词
    "write a ",
    "write me ",
    "create a ",
    "create an ",
    "make a ",
    "make me ",
    "build a ",
    "build me ",
    "implement ",
    "develop ",
    "design a ",
    "analyze ",
    "analyse ",
    "summarize ",
    "summarise ",
    "plan ",
    "schedule ",
    "help me with",
    "do this ",
    "do the ",
    "complete ",
]

# 低置信度任务词（结合上下文判断，单独出现可能是聊天）
# 注意：末尾空格是有意为之，防止"please" 匹配 "displeased" 等词的部分字符串
_TASK_KW_LOW: List[str] = [
    "帮我",
    "我想",
    "能不能",
    "可以帮",
    "请帮",
    "help me",
    "can you",
    "could you",
    "please ",
]

# 强聊天指示词（命中则倾向 chat_only，除非同时有高置信度任务词）
_CHAT_KW: List[str] = [
    "你好",
    "hi",
    "hello",
    "聊聊",
    "说说",
    "告诉我",
    "介绍",
    "什么是",
    "为什么",
    "怎么",
    "如何理解",
    "解释",
    "有趣",
    "好玩",
    "推荐",
    "建议",
    "觉得",
    "讲个故事",
    "讲笑话",
    "陪我",
]


def _has_chat_word(msg: str, kw: str) -> bool:
    """聊天词命中:英文词按整词认(「hi」不认「this」「think」「high」「machine」),中文照旧按子串。"""
    if kw.isascii():
        return re.search(r"(?<![a-z0-9])" + re.escape(kw.strip()) + r"(?![a-z0-9])", msg) is not None
    return kw in msg


def _classify_by_rules(message: str) -> IntentResult:
    """基于关键词规则快速分类意图。只看用户说的话:机器追加在末尾的注解先剥掉。

    第 12 轮真跑:同一句「用节点删文件:…」第一次判成任务,第二次判成聊天 —— 末尾追加的
    ``[desktop_context_strategy execution_readiness=high; …]`` 里的 ``high`` 含「hi」,命中了聊天词;
    模型拿不到工具,那件事就没做。
    """
    msg = strip_appended_annotations(message or "").lower().strip()

    high_hit = any(kw in msg for kw in _TASK_KW_HIGH)
    chat_hit = any(_has_chat_word(msg, kw) for kw in _CHAT_KW)

    # 缓存第一个命中的任务关键词（避免重复遍历）
    task_kw = next((kw for kw in _TASK_KW_HIGH if kw in msg), "").strip()

    # ① 高置信度任务词优先判定（即使消息极短，如"截图"、"截屏"）
    if high_hit and chat_hit:
        # 同时命中任务词和聊天词 → hybrid
        return IntentResult(
            mode=IntentMode.HYBRID,
            confidence=0.75,
            task_hint=task_kw,
            raw_intent="hybrid",
            method="rules",
        )

    if high_hit:
        return IntentResult(
            mode=IntentMode.TASK_EXECUTE,
            confidence=0.9,
            task_hint=task_kw,
            raw_intent="task_execute",
            method="rules",
        )

    # ② 极短消息（无高置信度任务词）→ 聊天
    if len(msg) < 4:
        return IntentResult(mode=IntentMode.CHAT_ONLY, confidence=0.9, method="rules")

    # ③ 低置信度任务词检查（消息已 >= 4 字符）
    low_hit = any(kw in msg for kw in _TASK_KW_LOW)

    if chat_hit and not low_hit:
        return IntentResult(mode=IntentMode.CHAT_ONLY, confidence=0.85, method="rules")

    if low_hit:
        # 弱任务信号 → 倾向任务执行（如 "帮我…"、"help me…"），但不够确定
        # 使用 task_execute 而非 chat_only，以触发 Agent 创建链路
        task_kw_low = next((kw for kw in _TASK_KW_LOW if kw in msg), "").strip()
        return IntentResult(
            mode=IntentMode.TASK_EXECUTE,
            confidence=0.65,
            task_hint=task_kw_low,
            raw_intent="task_execute",
            method="rules",
        )

    # 无明确信号 → 对于较长的消息（>= 10 字符）默认进入任务执行链，
    # 对于极短的模糊消息保持聊天模式。
    # 设计原则：默认执行（task_execute），仅纯问答/闲聊保留 chat_only。
    if len(msg) >= 10:
        return IntentResult(
            mode=IntentMode.TASK_EXECUTE,
            confidence=0.55,
            task_hint="",
            raw_intent="task_execute",
            method="rules",
        )
    # 4~9 个字、没有任何信号:按聊天标。标签不影响能不能动手(「客厅灯亮一点」照样有工具可用)。
    return IntentResult(mode=IntentMode.CHAT_ONLY, confidence=0.55, method="rules")


# ──────────────────────────────────────────────────────────────────────────────
# 主路由器类
# ──────────────────────────────────────────────────────────────────────────────


class IntentRouter:
    """给一句话打标签。只看规则:聊天和办事走的是同一条路,标签判错了也不影响能不能办成,不值得为它多问一次模型。"""

    def __init__(self, llm_router: Optional[Any] = None) -> None:
        self._llm_router = llm_router

    async def route(self, message: str, context: Optional[List[Dict[str, Any]]] = None) -> IntentResult:
        t0 = time.monotonic()
        result = _classify_by_rules(message)
        result.latency_ms = (time.monotonic() - t0) * 1000
        return result
