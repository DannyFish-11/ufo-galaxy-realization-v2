"""上网查:搜网页 / 新闻 / 图片 / 视频,打开一个网址读正文。全系统就这一份。

* **不用任何密钥**:默认走开源库 ``ddgs``(MIT),它自己轮着问几家公开的搜索引擎;
* 配了 ``BRAVE_API_KEY`` 就先用 Brave 的正式接口(更稳),它没成再退回上面那条;
* 电脑上开着代理(系统设置里的,或 ``HTTPS_PROXY``)时跟着走代理。

模型用的是 ``web__search`` / ``web__read``;22、25、01 号节点的搜索和知识库存网页也都来这里。
搜不到、打不开都照实说,不编结果。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import urllib.request
from typing import Any, Dict, List, Tuple

import httpx

from core.spare_model import OFFER_TOOL, make_offer

logger = logging.getLogger("Galaxy.WebSearch")

BRAVE_URL = "https://api.search.brave.com/res/v1"
KINDS = ("web", "news", "images", "videos")
#: 一次读多少字;工具结果超过 4000 字会被掐头去尾,留出网址、标题的地方。
READ_CHARS = 3500
_TIMEOUT_S = 6
_CJK = re.compile(r"[\u4e00-\u9fff]")
#: 外面那几家都连不上、只有必应能用(没开代理的国内网络)—— 记住,下次先问它,不再干等一轮。
_bing_first = False


class SearchFailed(RuntimeError):
    """没搜成;话是说给人听的。"""


def search(query: str, count: int = 8, kind: str = "web", offset: int = 0) -> List[Dict[str, str]]:
    """搜一次,每条 ``{title, url, description, …}``。搜不成抛 :class:`SearchFailed`。同步,放线程里跑。"""
    query, count = query.strip(), max(1, min(int(count), 20))
    if not query:
        raise SearchFailed("要搜什么没说")
    if kind not in KINDS:
        raise SearchFailed(f"不认识的种类:{kind}(支持 {' / '.join(KINDS)})")
    key, why = (os.environ.get("BRAVE_API_KEY") or "").strip(), ""
    if key:
        try:
            if rows := _brave(key, query, count, kind, offset):
                return rows
        except (httpx.HTTPError, ValueError) as exc:
            why = f"Brave:{exc};"
            logger.info("Brave 没搜成,改走不用密钥的: %s", exc)
    try:
        return _free(query, count, kind, offset)
    except SearchFailed as exc:
        raise SearchFailed(f"{why}{exc}") from exc


def _brave(key: str, query: str, count: int, kind: str, offset: int) -> List[Dict[str, str]]:
    resp = httpx.get(
        f"{BRAVE_URL}/{kind}/search",
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        params={"q": query, "count": count, "offset": offset},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return _rows((data.get("web") or {}).get("results") if kind == "web" else data.get("results"))


def _free(query: str, count: int, kind: str, offset: int) -> List[Dict[str, str]]:
    global _bing_first
    try:
        from ddgs import DDGS
        from ddgs.engines.bing import Bing
        from ddgs.exceptions import DDGSException
    except ImportError as exc:
        raise SearchFailed("搜索用的库没装上(pip install ddgs)") from exc
    region = "cn-zh" if _CJK.search(query) else "us-en"
    page = 1 + offset // count
    net: Dict[str, Any] = {
        "proxy": urllib.request.getproxies().get("https"),
        "timeout": _TIMEOUT_S,
        "verify": os.environ.get("SSL_CERT_FILE") or True,
    }

    def several() -> List[Any]:
        ask = getattr(DDGS(**net), "text" if kind == "web" else kind)
        return ask(query, region=region, max_results=count, page=page)

    def bing() -> List[Any]:
        return [vars(r) for r in Bing(**net).search(query, region=region, page=page) or []]

    ways = [several, bing] if kind == "web" else [several]
    failed: List[str] = []
    for way in ways[::-1] if _bing_first else ways:
        try:
            if rows := _rows(way())[:count]:
                _bing_first = way is bing
                return rows
        except DDGSException as exc:
            failed.append(str(exc))
    empty = all("No results" in f for f in failed)
    if empty:  # 引擎弹「你是不是机器人」时,库也只说没有结果
        raise SearchFailed("没有搜到东西(也可能是搜索引擎把这台当成机器人拦了,换个说法或过会儿再试)")
    raise SearchFailed(f"几家搜索引擎都没连上,看看网络或代理({failed[0][:200]})")


def _rows(items: Any) -> List[Dict[str, str]]:
    """两边的字段名不一样,收成一种;空的不带。"""
    out = []
    for it in items or []:
        row = {
            "title": it.get("title"),
            "url": it.get("url") or it.get("href") or it.get("content"),
            "description": it.get("description") or it.get("body"),
            "published": it.get("date") or it.get("published") or it.get("age"),
            "image": it.get("image") if isinstance(it.get("image"), str) else (it.get("properties") or {}).get("url"),
        }
        if row["url"]:
            out.append({k: re.sub(r"</?strong>", "", str(v)) for k, v in row.items() if v})
    return out


async def read_page(url: str) -> Tuple[str, str]:
    """打开网址(网页、网上的 PDF / Word),回 ``(标题, 正文)``。打不开、没有字抛 ``ValueError``。"""
    from core.document_text import read_document
    from nodes.common.url_guard import guarded_async_client

    try:
        async with guarded_async_client(
            timeout=60.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (compatible; Galaxy)"}
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except Exception as exc:
        raise ValueError(f"抓取网页失败: {exc}") from exc
    return await asyncio.to_thread(read_document, resp.content, url, resp.headers.get("content-type", ""))


# ── 模型手里的两件工具 ───────────────────────────────────────────────────────

WEB_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web__search",
            "description": (
                "上网搜。最新的事、价格、新闻、你不确定或可能过时的说法,先搜再答,并说明出自哪个网址。"
                "回标题、网址和摘要;摘要不够就用 web__read 打开那一条。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜什么"},
                    "kind": {"type": "string", "enum": list(KINDS), "description": "默认 web"},
                    "count": {"type": "integer", "description": "要几条,默认 8"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web__read",
            "description": "打开一个网址读正文(网页、网上的 PDF / Word)。长的分页,按 next_offset 接着读。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "offset": {"type": "integer", "description": "从第几个字开始,默认 0"},
                },
                "required": ["url"],
            },
        },
    },
    OFFER_TOOL,
]


async def dispatch_web_tool(action: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    args = dict(arguments or {})
    try:
        if action == "search":
            rows = await asyncio.to_thread(
                search, str(args.get("query") or ""), int(args.get("count") or 8), str(args.get("kind") or "web")
            )
            return {"success": True, "result": rows}
        if action == "read":
            url = str(args.get("url") or "").strip()
            url = url if "://" in url else f"https://{url}"
            title, text = await read_page(url)
            start = max(0, int(args.get("offset") or 0))
            end = start + READ_CHARS
            more = {"next_offset": end} if end < len(text) else {}
            result = {"title": title, "url": url, "text": text[start:end], "total_chars": len(text), **more}
            return {"success": True, "result": result}
        if action == "offer_model":
            return {"success": True, "result": {"url": await make_offer(args)}}
    except (SearchFailed, ValueError) as exc:
        return {"success": False, "error": str(exc)}
    return {"success": False, "error": f"Unknown web action: '{action}'. Valid actions: search, read, offer_model."}


__all__ = ["KINDS", "SearchFailed", "WEB_TOOLS", "dispatch_web_tool", "read_page", "search"]
