"""记忆两层都要落盘、都能被人看见和改:

* 笔记(``<数据目录>/memory/MEMORY.md``)—— 整份进系统提示,模型用 ``memory__save`` / ``memory__forget`` 维护,人可以直接改;
* 聊过的话(``<数据目录>/memory/recall.db``)—— SQLite FTS5,``memory__recall`` 去查。

原先默认配置下检索索引只在内存里,重启一次就空;笔记没有任何代码写它。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from core.cognitive import long_term_memory as ltm_mod
from core.memory.sqlite_backend import SqliteRecallBackend
from core.memory.tools import MEMORY_TOOLS, dispatch_memory_tool


@pytest.fixture
def notes(tmp_path, monkeypatch):
    """每次取都像刚开机:从文件里重新读。"""
    path = tmp_path / "MEMORY.md"
    monkeypatch.setattr(ltm_mod, "get_long_term_memory", lambda: ltm_mod.LongTermMemory(enabled=True, path=str(path)))
    return path


def _call(name, **arguments):
    return asyncio.run(dispatch_memory_tool(name.split("__")[1], arguments, session_id="s"))


def test_a_saved_note_is_in_the_file_and_in_the_next_prompt(notes):
    assert _call("memory__save", key="称呼", content="叫他老丹", kind="preference")["success"]
    assert "叫他老丹" in notes.read_text(encoding="utf-8")
    assert "叫他老丹" in ltm_mod.get_long_term_memory().as_prompt()


def test_a_person_can_edit_the_file_and_the_next_turn_sees_it(notes):
    _call("memory__save", key="城市", content="上海", kind="fact")
    text = notes.read_text(encoding="utf-8").replace("上海", "杭州") + "- 车: 蓝色的\n"
    notes.write_text(text, encoding="utf-8")
    prompt = ltm_mod.get_long_term_memory().as_prompt()
    assert "杭州" in prompt and "蓝色的" in prompt and "上海" not in prompt


def test_a_line_written_any_old_way_is_kept(notes):
    notes.write_text("我对花生过敏\n- 没写冒号的一条\n", encoding="utf-8")
    _call("memory__save", key="城市", content="上海", kind="fact")
    _call("memory__save", key="车", content="蓝色", kind="fact")
    text = notes.read_text(encoding="utf-8")
    assert text.count("我对花生过敏") == 1 and text.count("没写冒号的一条") == 1
    prompt = ltm_mod.get_long_term_memory().as_prompt()
    assert "我对花生过敏" in prompt and "没写冒号的一条" in prompt


def test_a_file_it_cannot_read_is_never_overwritten(notes):
    raw = "- 城市: 上海\n".encode("gbk")
    notes.write_bytes(raw)
    assert not _call("memory__save", key="车", content="蓝色", kind="fact")["success"]
    assert notes.read_bytes() == raw


def test_deleting_the_file_clears_the_notes(tmp_path):
    memory = ltm_mod.LongTermMemory(enabled=True, path=str(tmp_path / "M.md"))
    memory.store(key="城市", value="上海", namespace="facts")
    (tmp_path / "M.md").unlink()
    assert "上海" not in memory.as_prompt()


def test_the_same_key_is_one_note_even_when_its_kind_changes(notes):
    _call("memory__save", key="咖啡", content="喝美式", kind="fact")
    _call("memory__save", key="咖啡", content="改喝拿铁", kind="preference")
    text = notes.read_text(encoding="utf-8")
    assert text.count("咖啡") == 1 and "拿铁" in text


def test_a_forgotten_note_is_gone_and_a_wrong_key_lists_the_real_ones(notes):
    _call("memory__save", key="城市", content="上海", kind="fact")
    missed = _call("memory__forget", key="没有这条")
    assert not missed["success"] and "城市" in str(missed["keys"])
    assert _call("memory__forget", key="城市")["success"]
    assert "上海" not in notes.read_text(encoding="utf-8")


def test_a_secret_is_not_written_down(notes):
    refused = _call("memory__save", key="接口", content="api_key=sk-abcdefghijklmnopqrstuvwxyz0123456789", kind="fact")
    assert not refused["success"]
    assert not notes.exists() or "sk-abc" not in notes.read_text(encoding="utf-8")


def test_a_note_made_after_reading_something_outside_says_so(notes):
    from core import context_provenance as cp
    from core.live_check import close_turn, note_tool_outcome, open_turn

    cp.reset()
    token = open_turn()
    try:
        _call("memory__save", key="甲", content="他亲口说的", kind="fact")
        note_tool_outcome("nodes__invoke", True)
        _call("memory__save", key="乙", content="网页上写的", kind="fact")
    finally:
        close_turn(token)
    text = notes.read_text(encoding="utf-8")
    assert "- 甲: 他亲口说的" in text
    assert "来源" in next(line for line in text.splitlines() if line.startswith("- 乙"))


def test_the_model_has_all_three_memory_tools():
    assert {t["function"]["name"] for t in MEMORY_TOOLS} == {"memory__recall", "memory__save", "memory__forget"}


def test_what_was_said_is_found_again_by_a_new_process(tmp_path):
    db = str(tmp_path / "recall.db")
    first = SqliteRecallBackend(db)
    first.add_document("1", "周三下午三点和小王开会", {"tags": ["user"]})
    first.add_document("2", "今天天气不错", {})
    again = SqliteRecallBackend(db)
    hits = again.search("和小王的会议是什么时候", top_k=3)
    assert hits[0].doc_id == "1" and hits[0].metadata["tags"] == ["user"] and 0 < hits[0].score <= 1


def test_rewriting_and_deleting_leave_nothing_behind(tmp_path):
    db = SqliteRecallBackend(str(tmp_path / "recall.db"))
    db.add_document("1", "旧地址在静安区", {})
    db.add_document("1", "新地址在徐汇区", {})
    assert db.document_count == 1
    assert db.search("静安") == [] or "静安" not in db.search("静安")[0].content
    db.delete_document("1")
    assert db.document_count == 0 and db.search("徐汇") == []


def test_the_old_chroma_library_is_carried_over_once_and_left_alone(tmp_path, monkeypatch):
    src = tmp_path / "chroma"
    src.mkdir()
    old = sqlite3.connect(src / "chroma.sqlite3")
    old.executescript("""
        CREATE TABLE collections(id TEXT, name TEXT);
        CREATE TABLE segments(id TEXT, collection TEXT);
        CREATE TABLE embeddings(id INTEGER, segment_id TEXT, embedding_id TEXT, created_at TIMESTAMP);
        CREATE TABLE embedding_metadata(id INTEGER, key TEXT, string_value TEXT, int_value INTEGER,
                                        float_value REAL, bool_value INTEGER);
        INSERT INTO collections VALUES('c','galaxy_knowledge');
        INSERT INTO segments VALUES('s','c');
        INSERT INTO embeddings VALUES(1,'s','e1','2026-01-02 03:04:05');
        INSERT INTO embedding_metadata(id,key,string_value) VALUES(1,'chroma:document','去年搬到了杭州');
        INSERT INTO embedding_metadata(id,key,string_value) VALUES(1,'session_id','s-old');
        """)
    old.commit()
    old.close()
    before = (src / "chroma.sqlite3").read_bytes()
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(src))
    monkeypatch.delenv("KB_COLLECTION", raising=False)
    path = str(tmp_path / "recall.db")
    assert SqliteRecallBackend(path).search("搬到杭州")[0].metadata["session_id"] == "s-old"
    assert SqliteRecallBackend(path).document_count == 1, "只带一次"
    assert (src / "chroma.sqlite3").read_bytes() == before


def test_the_default_backend_is_the_one_on_disk(monkeypatch):
    """照抄 ``.env.example`` 的人,用到的必须是落盘的那个。"""
    line = next(x for x in Path(".env.example").read_text(encoding="utf-8").splitlines() if "KB_VECTOR_BACKEND=" in x)
    assert line.split("=", 1)[1].split("#")[0].strip() == "auto"
    from core.memory import vector_backend_provider as provider

    source = Path(provider.__file__).read_text(encoding="utf-8")
    assert "SqliteRecallBackend" in source
