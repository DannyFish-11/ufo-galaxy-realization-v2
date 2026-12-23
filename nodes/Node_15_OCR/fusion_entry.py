"""Node_15_OCR 的入口:从图片里认字。先问你配的主模型(要能看图);没有,或它没认成,就用本机的 tesseract。"""

import asyncio
import base64
import importlib.util
import logging
import os
from typing import Any, Dict

logger = logging.getLogger("Node_15_OCR")

_PROMPTS = {
    "ocr": "把图片里的文字原样抄出来,只回文字。",
    "document_markdown": "把这页文档转成 Markdown,保留标题、列表和表格,只回 Markdown。",
    "ui_analysis": "列出这张截图里的界面元素:名称、类型、大致位置和当前状态。",
    "table_extract": "把图片里的表格转成 Markdown 表格,只回表格。",
    "handwriting": "识别图片里的手写文字,只回文字。",
}
_SAME_AS_OCR = ("extract_text", "free_ocr")


def _load_main():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
    spec = importlib.util.spec_from_file_location("nodes.Node_15_OCR.main", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _image_base64(image: Any) -> str:
    if isinstance(image, bytes):
        return base64.b64encode(image).decode()
    text = str(image or "")
    if text.startswith("data:"):
        return text.split(",", 1)[1]
    path = os.path.expanduser(text)
    if len(text) < 4096 and os.path.isfile(path):
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode()
    try:
        base64.b64decode(text, validate=True)
    except ValueError:
        raise ValueError(f"没有这张图片:{text[:200]}") from None
    if not text:
        raise ValueError("没给图片(image_path 或 image)")
    return text


class FusionNode:
    def __init__(self):
        self.node_id = "Node_15_OCR"
        self.main = _load_main()

    async def execute(self, command: str, /, **params) -> Dict[str, Any]:
        command = "ocr" if command in _SAME_AS_OCR else command
        prompt = str(params.get("prompt") or "") if command == "custom" else _PROMPTS.get(command)
        if not prompt:
            return {"success": False, "error": f"不认识 {command},可以用 {'、'.join(actions())}(custom 要给 prompt)"}
        try:
            image = await asyncio.to_thread(_image_base64, params.get("image_path") or params.get("image"))
        except (OSError, ValueError) as exc:
            return {"success": False, "error": str(exc)}
        try:
            return {"success": True, "data": await self.main._ocr_model(image, prompt)}
        except Exception as exc:  # noqa: BLE001 — 模型不行时纯认字还有 tesseract
            reason = str(getattr(exc, "detail", "") or exc)
        if command == "ocr" and self.main.TESSERACT_AVAILABLE:
            try:
                picture = self.main._decode_image(image)
                return {"success": True, "data": await asyncio.to_thread(self.main._ocr_tesseract, picture)}
            except Exception as exc:  # noqa: BLE001 — 两条路都不行,把两边的原因都说出来
                reason = f"{reason};tesseract:{getattr(exc, 'detail', '') or exc}"
        return {"success": False, "error": reason}


def actions() -> dict:
    """``execute`` 认的命令(模型的节点目录 nodes__list 照这个列)。"""
    image = {"name": "image_path", "type": "str", "required": True, "note": "图片在本机的路径"}
    said = {
        "ocr": "从图片里提取文字",
        "document_markdown": "把文档图片转成 Markdown",
        "ui_analysis": "分析截图里的界面元素",
        "table_extract": "提取图片里的表格",
        "handwriting": "识别手写",
    }
    table = {name: {"summary": text, "params": [image]} for name, text in said.items()}
    prompt = {"name": "prompt", "type": "str", "required": True}
    table["custom"] = {"summary": "按给的提示词看图", "params": [image, prompt]}
    return table


def get_node_instance():
    return FusionNode()
