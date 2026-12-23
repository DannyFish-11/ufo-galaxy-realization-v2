"""节点要问模型时,只问你配的那个主模型(与对话主链同一个路由)。

原先每个节点各读各的 ``DEEPSEEK_API_KEY`` / ``OPENAI_API_KEY``:你只配了一家时,写代码、摘要、看图这些节点要么说「没配
密钥」,要么把错误文字当结果交回去。现在它们都从这里走 —— 选型号、换备用、记费用都由 ``core.multi_llm_router`` 管。

没有可用的模型时抛 :class:`ModelUnavailable`(HTTP 503),节点不接住它,调用方就看到失败和原因。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

from fastapi import HTTPException

_FENCE = re.compile(r"```[ \t]*[A-Za-z0-9_+#.-]*[ \t]*\r?\n(.*?)```", re.S)


class ModelUnavailable(HTTPException):
    """一个能用的模型都没有。"""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=503, detail=detail)


async def complete(messages: List[Dict[str, Any]], **options: Any) -> Any:
    """把一组消息交给主模型,回 ``LLMResponse``(``content`` / ``tool_calls`` / ``model`` …)。"""
    from core.multi_llm_router import get_llm_router

    # 路由会往 system 消息里补身份说明,给它一份自己的
    resp = await get_llm_router().chat(messages=[dict(m) for m in messages], **options)
    if not resp.provider or resp.provider == "none":
        raise ModelUnavailable(resp.content or "没有可用的模型,先在面板上配一个")
    return resp


async def ask(user: str, *, system: str = "", images: Sequence[str] = (), **options: Any) -> str:
    """问一句,回文字。``images`` 收 http(s) 地址、data URI 或裸 base64。"""
    content: Any = user
    if images:
        content = [*(image_part(i) for i in images), {"type": "text", "text": user}]
    messages = [{"role": "system", "content": system}] if system else []
    resp = await complete([*messages, {"role": "user", "content": content}], **options)
    text = (resp.content or "").strip()
    if not text:
        raise HTTPException(status_code=502, detail=f"模型 {resp.model} 回了空内容")
    return text


def image_part(image: str) -> Dict[str, Any]:
    url = image if image.startswith(("data:", "http://", "https://")) else f"data:image/jpeg;base64,{image}"
    return {"type": "image_url", "image_url": {"url": url}}


def configured() -> bool:
    """有没有配好的模型(给 /health、/status 显示用,不发请求)。"""
    try:
        from core.multi_llm_router import get_llm_router

        return bool(get_llm_router().adapters)
    except Exception:  # noqa: BLE001 — 只用于显示
        return False


def code_block(text: str) -> str:
    """回答里第一个代码块的内容;没有代码块就原样回。"""
    found: Optional[re.Match[str]] = _FENCE.search(text)
    return found.group(1).strip("\n") if found else text.strip()


__all__ = ["ModelUnavailable", "ask", "code_block", "complete", "configured", "image_part"]
