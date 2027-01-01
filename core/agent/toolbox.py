"""模型手里的工具:常用的一直在,少用的说一声再拿 —— 渐进式披露。

全部工具连说明有近三万字,每一次调用模型都要重发一遍;表越长,模型也越容易挑错。所以:

* **一直在手里**:设备、节点、记忆、问人、操作电脑,加上人自己装的 MCP 工具和技能(不多时);
* **没列全的**:在 ``tools__find`` 的说明里按类报一句有什么,模型要用时搜一下,搜到的当场放进工具表。

放进来的只追加在末尾、同一段对话里不拿走 —— 工具表的前缀逐字不变,云端的前缀缓存才命中。

加新东西不用动这里:装一个 MCP 服务器、放一个 ``SKILL.md``、装一个 GitHub 插件,它们自己会出现在工具表里。
"""

from __future__ import annotations

import logging
from collections import Counter, OrderedDict
from typing import Any, Awaitable, Callable, Dict, List, Tuple

from core.cognitive.bm25_index import bm25_rank

logger = logging.getLogger("Galaxy.Agent.Toolbox")

FIND_TOOL = "tools__find"

#: 人自己装的(MCP / 技能)在这个数以内就全列出来;再多也改成按需。
ADDED_INLINE_MAX = 24
#: 搜一次最多放进来几个。
FIND_TOP_K = 6
_SESSIONS_MAX = 64

#: 少用、默认不列的几类内置工具 → 在 ``tools__find`` 说明里怎么介绍它。
_ABOUT = {
    "github": "GitHub 项目与插件(查、装、卸)",
    "academic": "论文检索与阅读,以前存过的论文(papers)",
    "engineer": "改这套系统自己的代码",
    "resource": "系统资源登记与健康",
    "tuning": "调系统参数(说话快慢、语速、音色、多久主动开口、灵敏度、采样等)",
    "knowledge": "知识库(把文件、文件夹、网页、文字存进去,看存了什么、删掉、取原文)",
    "devices": "把一台设备的剪贴板放到另一台、接入 / 移除设备、把发现的设备连上、让手机、手表出门也能连这台电脑、找驱动",
}

_unlocked: "OrderedDict[str, List[str]]" = OrderedDict()


def _name(tool: Dict[str, Any]) -> str:
    return str((tool.get("function") or {}).get("name") or "")


def _about(tool: Dict[str, Any]) -> str:
    return str((tool.get("function") or {}).get("description") or "")


def _always(name: str) -> bool:
    from core.context_trim import _core_markers

    return name.split("__")[0] not in ("tuning",) and any(m in name for m in _core_markers())


class Toolbox:
    """一轮里用的工具表。``tools`` 是同一个列表对象,搜到的新工具就地追加,下一次调模型就带上了。"""

    def __init__(self, catalogue: List[Dict[str, Any]], session_id: str = "") -> None:
        # 逐节点的包装(node__06__read …)不列:nodes__list / nodes__invoke 两个就能查到、调到全部节点
        self._all = {_name(t): t for t in catalogue if _name(t) and not _name(t).startswith("node__")}
        always = [n for n in self._all if _always(n)]
        added = [n for n in self._all if n not in always and n.split("__")[0] not in _ABOUT]
        self._unlocked = _unlocked.setdefault(session_id, []) if session_id else []
        if session_id:
            _unlocked.move_to_end(session_id)
            while len(_unlocked) > _SESSIONS_MAX:
                _unlocked.popitem(last=False)
        self._unlocked[:] = [n for n in self._unlocked if n in self._all]
        shown = always + (added if len(added) <= ADDED_INLINE_MAX else [])
        rest = [n for n in self._all if n not in shown]
        self.tools: List[Dict[str, Any]] = [self._all[n] for n in shown]
        if rest:
            self.tools.append(_find_tool(rest))
        self.tools.extend(self._all[n] for n in self._unlocked if n not in shown)

    def through(self, dispatch: Callable[[str, Dict[str, Any]], Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """把派发函数包一层:``tools__find`` 在这里答,其余照旧。"""

        async def _dispatch(name: str, args: Dict[str, Any]) -> Any:
            return self.find(str(args.get("query") or "")) if name == FIND_TOOL else await dispatch(name, args)

        return _dispatch

    def find(self, query: str) -> Dict[str, Any]:
        """按需要找工具;找到的放进工具表。"""
        if not query.strip():
            return {"success": False, "error": "query 不能为空"}
        have = {_name(t) for t in self.tools}
        # 它自己的说明和它那一类的介绍分开算:只按类对上的一样高,自己也对得上的排前
        scores: Dict[str, float] = {}
        for text in (_about, lambda t: _ABOUT.get(_name(t).split("__")[0], "")):
            docs: List[Tuple[str, str]] = [(n, f"{n.replace('_', ' ')} {text(t)}") for n, t in self._all.items()]
            for n, score in bm25_rank(query, docs, top_k=len(docs)):
                scores[n] = scores.get(n, 0.0) + score
        hits = sorted(scores, key=lambda n: -scores[n])[:FIND_TOP_K]
        # 找对了门就把那一类剩下的一起给:一类最多几个,少跑一趟;光按字面排,「找驱动」会漏掉说明写英文的那个
        doors = Counter(g for g in (n.split("__")[0] for n in hits) if g in _ABOUT)
        if doors:
            door = doors.most_common(1)[0][0]  # 找到最多的那一类;一样多时取排在前面的
            hits += [n for n in self._all if n.split("__")[0] == door and n not in have and n not in hits]
        for name in hits:
            if name not in have:
                self._unlocked.append(name)
                self.tools.append(self._all[name])
        if not hits:
            return {
                "success": True,
                "result": {"tools": [], "note": "没有对得上的;本机功能可以再用 nodes__list 找一遍"},
            }
        return {
            "success": True,
            "result": {
                "tools": [{"name": n, "about": _about(self._all[n])[:160]} for n in hits],
                "note": "这些现在可以直接调用了",
            },
        }


def _find_tool(rest: List[str]) -> Dict[str, Any]:
    groups: "OrderedDict[str, int]" = OrderedDict()
    for name in rest:
        groups[_group(name)] = groups.get(_group(name), 0) + 1
    listed = "、".join(f"{_ABOUT.get(g, g)}({n})" for g, n in groups.items())
    return {
        "type": "function",
        "function": {
            "name": FIND_TOOL,
            "description": f"还有些工具没列出来。要用时先在这里搜,搜到的马上就能调用。没列出来的有:{listed}。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "要做什么,几个词就行,如「找论文」"}},
                "required": ["query"],
            },
        },
    }


def _group(name: str) -> str:
    parts = name.split("__")
    return f"{parts[0]} {parts[1]}" if parts[0] in ("mcp", "skill") and len(parts) > 2 else parts[0]


__all__ = ["ADDED_INLINE_MAX", "FIND_TOOL", "Toolbox"]
