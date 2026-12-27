"""一份资料(文件 / 网页)→ 纯文字。只为让模型读、让知识库检索,不追求排版。

认这几种:PDF、Word(.docx)、PPT(.pptx)、网页、各种文本。读不出来就抛 :class:`Unreadable`,话是说给人听的 ——
「扫描件」「旧版 .doc」「要登录的网页」要分得清,不能拿一段空字或乱码当成读到了。
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from typing import Tuple
from xml.etree import ElementTree

#: 一份最大多少。再大多半不是给人读的文档。
MAX_BYTES = 100 * 1024 * 1024
#: 压缩包里单个部件解开后最大多少(防一小份文件解出几个 GB)。
_MAX_PART = 200 * 1024 * 1024

_TAG = re.compile(r"<[^>]+>")
_DROP = re.compile(
    r"<!--.*?-->|<(script|style|noscript|svg|nav|header|footer|aside|template)\b[^>]*>.*?</\1\s*>", re.S | re.I
)
_BLOCK_END = re.compile(r"<br\s*/?>|</(?:p|div|h[1-6]|li|section|tr|pre|blockquote|dd|dt)\s*>", re.I)
_OLD_OFFICE = b"\xd0\xcf\x11\xe0"


class Unreadable(ValueError):
    """读不出文字。消息直接给人看。"""


def read_document(data: bytes, name: str = "", content_type: str = "") -> Tuple[str, str]:
    """``(标题, 正文)``。标题只在文档自己写了时才有(网页的 ``<title>``),没有就是空串。"""
    if len(data) > MAX_BYTES:
        raise Unreadable(f"太大了({len(data) // 1024 // 1024} MB),最多 {MAX_BYTES // 1024 // 1024} MB")
    if data[:5] == b"%PDF-":
        text = pdf_to_text(data)
        if not text.strip():
            raise Unreadable("这份 PDF 里没有文字(多半是扫描件或纯图片)")
        return "", text
    if data[:4] == b"PK\x03\x04":
        return "", _office_text(data)
    if data[:4] == _OLD_OFFICE:
        raise Unreadable("这是旧版的 Office 文件(.doc / .ppt / .xls),另存为 .docx / .pptx 再存")
    text = _decode(data, content_type)
    if "html" in content_type.lower() or re.match(r"\s*(<!doctype html|<html)", text[:500], re.I):
        body = html_to_text(text)
        if not body.strip():
            raise Unreadable("这个网页打开是空的(内容要用浏览器跑起来才出现,或者要登录)")
        return html_title(text), body
    if not text.strip():
        raise Unreadable("里面是空的")
    return "", text


def html_title(page: str) -> str:
    found = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    return " ".join(html.unescape(_TAG.sub(" ", found.group(1))).split()) if found else ""


def html_to_text(page: str) -> str:
    """网页 → 正文(段落保留换行)。有 ``<article>`` / ``<main>`` 就只要那一块。"""
    body = page
    for tag in ("article", "main", "body"):
        found = re.search(rf"<{tag}\b[^>]*>(.*)</{tag}\s*>", page, re.S | re.I)
        if found:
            body = found.group(1)
            break
    text = html.unescape(_TAG.sub(" ", _BLOCK_END.sub("\n", _DROP.sub(" ", body))))
    lines = (" ".join(ln.split()) for ln in text.splitlines())
    return "\n".join(ln for ln in lines if ln)


def pdf_to_text(data: bytes) -> str:
    reader_type = _pdf_reader()
    try:
        return "\n".join((page.extract_text() or "") for page in reader_type(io.BytesIO(data)).pages)
    except Exception as exc:  # noqa: BLE001 — 坏文件 / 要密码的,pypdf 各抛各的
        raise Unreadable(f"这份 PDF 打不开(坏了或要密码):{exc}") from exc


def _pdf_reader():
    for module in ("pypdf", "PyPDF2"):
        try:
            return __import__(module).PdfReader
        except ImportError:
            continue
    from launcher.deps import pip_install  # 精简安装没带它:只装这一个,装一次

    if not pip_install(["pypdf"], stream=False).ok:
        raise Unreadable("读 PDF 要用 pypdf,没装上:手动运行 pip install pypdf")
    import importlib

    importlib.invalidate_caches()
    return importlib.import_module("pypdf").PdfReader


def _office_text(data: bytes) -> str:
    """.docx / .pptx 都是压缩包里的 XML:一段一行,表格的字也在段落里。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if "word/document.xml" in names:
                parts = ["word/document.xml"]
            else:
                slides = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
                parts = sorted(slides, key=lambda n: int(re.findall(r"\d+", n)[0]))
            if not parts:
                raise Unreadable("压缩包认不出是 Word 或 PPT(Excel 表格先导出成 CSV)")
            if any(z.getinfo(p).file_size > _MAX_PART for p in parts):
                raise Unreadable("文件里的内容大得不正常,没读")
            lines = [line for p in parts for line in _paragraphs(z.read(p))]
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, RuntimeError) as exc:
        raise Unreadable(f"这份文件打不开(坏了或要密码):{exc}") from exc
    if not lines:
        raise Unreadable("里面没有文字(可能全是图片)")
    return "\n".join(lines)


def _paragraphs(xml: bytes):
    if b"<!DOCTYPE" in xml[:2000]:  # Office 自己从不写;有就是冲着解析器来的
        raise Unreadable("文件内容不正常,没读")
    for node in ElementTree.fromstring(xml).iter():
        if node.tag.endswith("}p"):
            words = (("\t" if t.tag.endswith("}tab") else t.text or "") for t in node.iter() if _is_text(t.tag))
            line = "".join(words).strip()
            if line:
                yield line


def _is_text(tag: str) -> bool:
    return tag.endswith("}t") or tag.endswith("}tab")


def _decode(data: bytes, content_type: str) -> str:
    said = re.search(r"charset=[\"']?([\w-]+)", content_type, re.I) or re.search(
        rb"<meta[^>]+charset=[\"']?([\w-]+)", data[:3000], re.I
    )
    named = said.group(1) if said else ""
    named = named.decode("ascii", "ignore") if isinstance(named, bytes) else named
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        named = "utf-16"
    elif b"\x00" in data[:8000]:
        raise Unreadable("这不是文本,也不是认得的文档格式")
    for encoding in filter(None, (named, "utf-8-sig", "gb18030")):  # 中文 Windows 上的旧文本多是 GBK
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    raise Unreadable("认不出这份文本用的什么编码")
