"""知识库:什么资料都能存、存一份只有一份、问一次全查、说明出自哪里、跟着数据目录走。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import zipfile

import pytest

from core import knowledge_tools
from core.document_text import Unreadable, html_to_text, read_document
from core.knowledge_store import CHUNK_CHARS, KnowledgeStore, split_text
from nodes.Node_105_UnifiedKnowledgeBase.main import UnifiedKnowledgeBase


def _pdf(text: str) -> bytes:
    """手写的最小 PDF。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = io.BytesIO(b""), []
    out.write(b"%PDF-1.4\n")
    for n, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (n, body))
    xref = out.tell()
    out.write(b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets))
    out.write(b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref)
    return out.getvalue()


def _zip(**parts: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in parts.items():
            z.writestr(name.replace("__", "/"), body)
    return buf.getvalue()


def _docx(*paragraphs: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    return _zip(**{"word__document.xml": f"<w:document {ns}><w:body>{body}</w:body></w:document>"})


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    store = UnifiedKnowledgeBase(str(tmp_path / "kb"))
    monkeypatch.setattr("nodes.Node_105_UnifiedKnowledgeBase.main.kb", store)
    return store


def _tool(action, **args):
    return asyncio.run(knowledge_tools.dispatch_knowledge_tool(action, args))


def _recall(**args):
    from core.memory.tools import dispatch_memory_tool

    return asyncio.run(dispatch_memory_tool("recall", args))["result"]


# ── 各种文件变成文字 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "data, name, expected",
    [
        (_docx("保修期三年", "电话在封底"), "说明书.docx", "保修期三年\n电话在封底"),
        ("保修期三年".encode("gb18030"), "旧文本.txt", "保修期三年"),
        ("\ufeff保修期三年".encode("utf-8"), "a.txt", "保修期三年"),
        ("保修期三年".encode("utf-16"), "a.txt", "保修期三年"),
    ],
)
def test_documents_become_text(data, name, expected):
    assert read_document(data, name)[1].lstrip("\ufeff") == expected


def test_a_pdf_becomes_text():
    pytest.importorskip("pypdf")
    assert "warranty lasts three years" in read_document(_pdf("The warranty lasts three years"), "a.pdf")[1]


def test_slides_come_out_in_order():
    ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    slides = {f"ppt__slides__slide{n}.xml": f"<x {ns}><a:p><a:r><a:t>第{n}页</a:t></a:r></a:p></x>" for n in (10, 2, 1)}
    assert read_document(_zip(**slides))[1] == "第1页\n第2页\n第10页"


def test_a_web_page_keeps_the_article_and_drops_the_rest():
    page = (
        "<html><head><title>保修 &amp; 退换</title><style>p{}</style></head><body><nav>首页</nav>"
        '<article class="post"><h1>保修</h1><p>保修期<b>三年</b></p><script>x()</script></article>'
        "<footer>备案</footer></body></html>"
    )
    title, text = read_document(page.encode(), "https://x.test/a", "text/html; charset=utf-8")
    assert title == "保修 & 退换"
    assert text.splitlines() == ["保修", "保修期 三年"]


def test_a_paper_page_does_not_start_with_leftover_markup():
    """真读 1706.03762 时,全文第一行是 ``class="ltx_document …">`` —— 标签切到一半。"""
    assert (
        html_to_text('<body><article class="ltx_document ltx_authors_1line"><h1>Attention</h1></article>')
        == "Attention"
    )


@pytest.mark.parametrize(
    "data, why",
    [
        (b"\xd0\xcf\x11\xe0" + b"\0" * 50, "旧版"),
        (b"\x89PNG\r\n\x1a\n\0\0\0", "不是文本"),
        (b"%PDF-1.4 broken", "打不开"),
        (b"PK\x03\x04broken", "打不开"),
        (_docx(), "没有文字"),
        (b"<html><body><script>app()</script></body></html>", "空的"),
        (b"  \n", "空的"),
    ],
)
def test_what_cannot_be_read_is_said_not_stored_as_garbage(data, why):
    if data.startswith(b"%PDF"):
        pytest.importorskip("pypdf")
    with pytest.raises(Unreadable, match=why):
        read_document(data, "x")


# ── 存 ──────────────────────────────────────────────────────────────────────


def test_pieces_put_back_together_are_the_original():
    text = "".join(f"第{i}句话说了一件事。" + ("\n" if i % 7 == 0 else "") for i in range(900)) + "尾" * 3000
    parts = split_text(text)
    assert "".join(parts) == text
    assert max(map(len, parts)) <= CHUNK_CHARS


def test_the_same_thing_is_kept_once_and_a_changed_file_replaces_the_old(kb, tmp_path):
    f = tmp_path / "保修.docx"
    f.write_bytes(_docx("保修期三年"))
    assert _tool("add", source=str(f))["result"]["said"] == "存好了"
    assert "没有重复存" in _tool("add", source=str(f))["result"]["said"]
    copy = tmp_path / "副本.docx"
    copy.write_bytes(f.read_bytes())
    assert "没有重复存" in _tool("add", source=str(copy))["result"]["said"]
    assert len(kb.documents()) == 1

    f.write_bytes(_docx("保修期五年"))
    assert "换成了新的" in _tool("add", source=str(f))["result"]["said"]
    assert [e.content for e in kb.search_hybrid("保修期")] == ["保修期五年"]


def test_two_passages_of_text_do_not_replace_each_other(kb):
    _tool("add", text="红烧肉先焯水再炒糖色")
    _tool("add", text="清蒸鱼水开后蒸八分钟")
    assert len(kb.documents()) == 2


def test_saving_a_paper_again_replaces_the_pieces_the_old_version_left(kb):
    for n in (1, 2):
        kb.add_document(f"old piece {n}", f"academic://arXiv/1706.03762#{n}", "academic")
    kb.add_document("the whole paper", "academic://arXiv/1706.03762", "academic", title="Attention")
    assert [d["title"] for d in kb.documents()] == ["Attention"]
    assert knowledge_tools.cite(kb.search_hybrid("paper")[0])["where"] == "https://arxiv.org/abs/1706.03762"


def test_the_same_paper_summary_is_kept_once(kb):
    from core.rag_memory import RAGMemory

    rag = RAGMemory(data_dir=str(kb.persist_dir) + "-log")
    ids = {rag.ingest_knowledge("Attention is all you need", "academic://arXiv/1", "academic") for _ in range(3)}
    assert len(ids) == 1 and len(kb.knowledge_entries) == 1 and len(rag._experiences) == 1


def test_a_folder_goes_in_and_what_failed_is_named(kb, tmp_path):
    folder = tmp_path / "资料"
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "config.txt").write_text("别收我")
    (folder / "a.md").write_text("甲", encoding="utf-8")
    (folder / "b.docx").write_bytes(b"PK\x03\x04broken")
    (folder / "c.exe").write_bytes(b"MZ")
    result = _tool("add", source=str(folder))["result"]
    assert result["新存"] == 1 and len(result["没存成"]) == 1 and "b.docx" in result["没存成"][0]
    assert [d["title"] for d in kb.documents()] == ["a.md"]


def test_a_missing_file_and_a_password_are_refused_in_plain_words(kb):
    assert "文件不存在" in _tool("add", source="/没有/这个.pdf")["error"]
    refused = _tool("add", text="api_key = sk-abcdefghijklmnopqrstuvwxyz1234567890")
    assert not refused["success"] and "密钥" in refused["error"]
    assert not kb.documents()


def test_a_web_address_is_fetched_guarded_and_stored_as_text(kb, monkeypatch):
    import httpx

    def answer(request):
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "https://site.test/new"})
        return httpx.Response(200, html="<html><title>保修政策</title><body><p>保修期三年</p></body></html>")

    def client(**kw):
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kw)

    monkeypatch.setattr("nodes.Node_105_UnifiedKnowledgeBase.main.guarded_async_client", client)
    assert _tool("add", source="https://site.test/old")["result"]["title"] == "保修政策"
    assert kb.search_hybrid("保修期")[0].content == "保修期三年"
    monkeypatch.undo()
    from nodes.Node_105_UnifiedKnowledgeBase import main as node

    monkeypatch.setattr(node, "kb", kb)
    assert not _tool("add", source="http://169.254.169.254/latest/meta-data")["success"], "内网地址照旧拦着"


# ── 问一次全查 ────────────────────────────────────────────────────────────────


def test_one_question_searches_chats_papers_and_own_files_and_says_which(kb, tmp_path, monkeypatch):
    from core.memory.sqlite_backend import SqliteRecallBackend
    from core.memory.unified import UnifiedMemory
    from core.memory.vector_backend_provider import VectorBackendProvider

    provider = VectorBackendProvider()
    provider._backend = SqliteRecallBackend(str(tmp_path / "recall.db"), chroma_import=False)
    um = UnifiedMemory([provider])
    um.remember("我上周问过保修期的事", tags=["user"], origin="user")
    monkeypatch.setattr("core.memory.get_unified_memory", lambda: um)
    f = tmp_path / "说明书.docx"
    f.write_bytes(_docx("保修期三年"))
    _tool("add", source=str(f))
    kb.add_document("保修期的统计研究", "academic://arXiv/2401.1", "academic", title="On Warranty")

    got = _recall(query="保修期")
    assert got["hits"][0]["from"] == "聊过的话"
    assert {d["from"] for d in got["documents"]} == {"你存的文件《说明书.docx》", "论文《On Warranty》"}
    where = {d["from"]: d["where"] for d in got["documents"]}
    assert where["你存的文件《说明书.docx》"] == str(f)

    from core.memory_provenance import last_recall_origin

    assert last_recall_origin() in ("external", "unknown"), "外来资料不能被当成可信的记忆"


def test_a_chinese_question_finds_an_english_paper(kb):
    text = "Multi-head attention allows the model to jointly attend to information from different subspaces."
    kb.add_document(text, "academic://arXiv/1706.03762", "academic", title="Attention Is All You Need")
    kb.add_document("客厅墙面使用乳胶漆,有什么问题打电话", "/x/合同.txt", "file")
    missed = _recall(query="多头注意力有什么用")
    assert "documents" not in missed and "also" in missed["note"], "没对上要告诉模型怎么再查"
    got = _recall(query="多头注意力有什么用", also=["multi-head attention"])
    assert got["documents"][0]["from"] == "论文《Attention Is All You Need》"


def test_a_note_made_after_reading_saved_material_is_not_passed_off_as_the_users_words(kb):
    from core.live_check import TurnLedger, use_turn
    from core.memory.tools import origin_now

    kb.add_document("保修期三年", "/x/a.txt", "file", title="a.txt")
    with use_turn(TurnLedger()):
        _recall(query="完全不相干的词汇")
        assert origin_now() == "model"
        _recall(query="保修期")
        assert origin_now() is None


# ── 看、删、取原文 ────────────────────────────────────────────────────────────


def test_list_read_whole_and_forget(kb, tmp_path):
    text = "".join(f"第{i}条:注意事项写在这里。\n" for i in range(300))
    f = tmp_path / "手册.txt"
    f.write_text(text, encoding="utf-8")
    _tool("add", source=str(f))
    doc = _tool("list")["result"]["documents"][0]
    assert doc["title"] == "手册.txt" and doc["kind"] == "你存的文件"
    whole, offset = "", 0
    while offset is not None:
        page = _tool("read", chunk_id=doc["id"], offset=offset)
        whole, offset = whole + page["content"], page["next_offset"]
    assert whole == text
    assert _tool("read", chunk_id=f"{doc['id']}-2")["content"] in text

    assert _tool("forget", key="没有这份")["have"] == ["手册.txt"]
    assert _tool("forget", key="手册.txt")["success"]
    assert not kb.documents() and not kb.search_hybrid("注意事项") and f.exists()


def test_the_tools_are_offered_and_the_writing_ones_are_not_marked_read_only():
    from core.openclawd import _MEMORY_BUILTIN_TOOLS
    from core.tool_permissions import _AGENT_READS, _AGENT_WRITES

    names = {t["function"]["name"] for t in _MEMORY_BUILTIN_TOOLS if t["function"]["name"].startswith("knowledge__")}
    assert names == {"knowledge__add", "knowledge__list", "knowledge__forget", "knowledge__read"}
    assert {"knowledge__add", "knowledge__forget"} <= set(_AGENT_WRITES)
    assert names - set(_AGENT_WRITES) <= set(_AGENT_READS) and "knowledge__*" not in _AGENT_READS


# ── 跟着数据目录走,旧的带过来 ─────────────────────────────────────────────────


def test_the_old_library_in_the_program_folder_comes_along(tmp_path, monkeypatch):
    program, data = tmp_path / "app", tmp_path / "data"
    old = program / "unified_kb"
    old.mkdir(parents=True)
    paper = {"content": "Attention is all you need", "source_type": "academic", "source": "academic://arXiv/1"}
    page = {
        "content": "<html><body><p>保修期三年</p></body></html>" + " " * 2000,
        "source_type": "url",
        "source": "https://x",
    }
    rows = [
        {"id": str(i), "metadata": {"title": "T"}, "timestamp": 1.7e9, **r} for i, r in enumerate([paper, paper, page])
    ]
    (old / "knowledge.json").write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.chdir(program)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(data))

    kb = KnowledgeStore()
    assert kb.persist_dir == str(data / "unified_kb")
    assert sorted(e.content for e in kb.knowledge_entries.values()) == ["Attention is all you need", "保修期三年"]
    assert {e.timestamp for e in kb.knowledge_entries.values()} == {1.7e9}, "存进来的日子不能变成今天"
    assert (old / "knowledge.json").exists(), "原来的不动"

    kb.clear()
    assert not KnowledgeStore().documents(), "只带一次:删掉的不能重启又回来"


def test_the_library_survives_a_restart_and_two_processes_see_the_same(tmp_path):
    one, two = KnowledgeStore(str(tmp_path)), KnowledgeStore(str(tmp_path))
    one.add_document("保修期三年", "/x/a.txt", "file")
    assert two.search_hybrid("保修期")[0].content == "保修期三年"
    assert KnowledgeStore(str(tmp_path)).documents()[0]["title"] == "a.txt"


def test_chats_from_an_old_chroma_store_do_not_end_up_in_the_library(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "core.memory.sqlite_backend.SqliteRecallBackend._bring_over_chroma", lambda self: seen.append(1)
    )
    KnowledgeStore(str(tmp_path))
    assert not seen


def test_the_node_answers_the_same_way(kb, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from nodes.Node_105_UnifiedKnowledgeBase import main as node

    f = tmp_path / "a.docx"
    f.write_bytes(_docx("保修期三年"))
    headers = {"Authorization": f"Bearer {os.environ['GALAXY_API_TOKEN']}"}
    with TestClient(node.app, headers=headers) as client:
        added = client.post("/add", json={"source_type": "file", "source": str(f)})
        assert added.status_code == 200 and added.json()["status"] == "new"
        broken = client.post("/add", json={"source_type": "file", "source": "/没有.pdf"})
        assert broken.status_code == 422 and "文件不存在" in broken.json()["detail"]
        found = client.post("/search", json={"query": "保修期多久"}).json()
        assert found["results"][0]["content"] == "保修期三年"


def test_a_paper_is_saved_under_its_title_not_its_copyright_line(monkeypatch):
    import types

    from core import arxiv_client

    page = (
        f"<title>Attention Is All You Need</title><article><p>Permission is granted</p>{'<p>word</p>' * 900}</article>"
    )
    resp = types.SimpleNamespace(status_code=200, headers={"content-type": "text/html"}, text=page)
    monkeypatch.setattr(arxiv_client, "_get", lambda *a, **k: resp)
    assert arxiv_client.fetch_text("1706.03762")[0].splitlines()[0] == "Attention Is All You Need"
