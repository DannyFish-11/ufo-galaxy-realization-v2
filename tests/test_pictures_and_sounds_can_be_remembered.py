"""图片和声音记忆:一个开关真管事、按画面内容找得到、要看时真拿得出来。

真权重(CLIP ViT-B/32)在这里不下载;用一个「看平均颜色」的小模型替它,走的是同一条存、找、去重、过滤的代码。
"""

from __future__ import annotations

import asyncio
import base64
import io

import pytest

pytest.importorskip("chromadb")
Image = pytest.importorskip("PIL.Image")

from core.memory import media_store, unified  # noqa: E402
from core.memory.clap_provider import ClapMemoryProvider  # noqa: E402
from core.memory.clip_provider import ClipMemoryProvider  # noqa: E402

_WORDS = {"red": (1.0, 0.0, 0.0), "green": (0.0, 1.0, 0.0), "blue": (0.0, 0.0, 1.0)}


class _ColourModel:
    """图 → 平均颜色,字 → 颜色词。两边同一个空间,就是 CLIP 的最小替身。"""

    def encode(self, what, normalize_embeddings=True):
        import numpy as np

        if isinstance(what, str):
            v = sum((np.array(c) for w, c in _WORDS.items() if w in what), np.full(3, 0.01))
        else:
            v = np.asarray(what, dtype="float32").mean(axis=(0, 1)) / 255 + 0.01
        return v / np.linalg.norm(v)


def _picture(colour: str) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), colour).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


@pytest.fixture()
def memory(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GALAXY_MEMORY_MEDIA", "1")
    for key in (
        "GALAXY_MEMORY_BACKENDS",
        "GALAXY_CLIP_DIR",
        "GALAXY_CLAP_DIR",
        "CHROMA_PERSIST_DIR",
        "GALAXY_CLIP_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ClipMemoryProvider, "_load", lambda self: _ColourModel())
    monkeypatch.setattr(ClipMemoryProvider, "available", lambda self: True)
    monkeypatch.setattr(ClapMemoryProvider, "available", lambda self: False)
    monkeypatch.setattr(unified, "_instance", None)
    return unified.get_unified_memory()


def _recall(**args):
    from core.memory.tools import dispatch_memory_tool

    return asyncio.run(dispatch_memory_tool("recall", args))


def test_the_one_switch_turns_on_storing_and_finding(memory, monkeypatch):
    """开关只管存、不管找的时候,打开它等于只占硬盘。"""
    assert memory.backend_names == ["vector_backend", "clip"]
    monkeypatch.setenv("GALAXY_MEMORY_MEDIA", "0")
    assert unified.get_unified_memory().backend_names == ["vector_backend"], "关掉立刻生效,不用重启"


def test_what_was_written_down_explicitly_still_wins(monkeypatch):
    monkeypatch.setenv("GALAXY_MEMORY_MEDIA", "1")
    monkeypatch.setenv("GALAXY_MEMORY_BACKENDS", "vector,clap")
    assert unified._wanted_backends() == {"vector", "clap"}


def test_a_picture_is_found_by_what_it_shows_not_by_its_caption(memory):
    for colour in ("red", "green", "blue"):
        memory.remember_media(_picture(colour), modality="image", mime="image/png", caption=f"第 {len(colour)} 张")
    hits = [h for h in memory.recall("something green") if h.source == "clip"]
    assert len(hits) == 1, "不像的不能拿来凑数"
    assert hits[0].content.endswith("第 5 张")


def test_the_same_screen_is_kept_once(memory):
    for said in ("先看这个", "再说别的", "还有别的"):
        memory.remember_media(_picture("red"), modality="image", mime="image/png", caption=said)
    clip = memory.providers[1]
    assert clip._get_col().count() == 1
    assert clip.recall("red")[0].content.endswith("先看这个"), "配的是第一次看到它时说的话"


def test_two_pictures_with_the_same_caption_are_both_found(memory):
    for colour in ("#ff0000", "#fa0000"):
        memory.remember_media(_picture(colour), modality="image", mime="image/png", caption="[camera]")
    assert len([h for h in memory.recall("red") if h.modality == "image"]) == 2


def test_the_model_can_ask_to_see_it_and_nothing_is_sent_otherwise(memory):
    memory.remember_media(_picture("blue"), modality="image", mime="image/png", caption="当时的屏幕")
    plain = _recall(query="蓝色的那张图", also=["blue picture"])
    row = next(r for r in plain["result"]["hits"] if r["modality"] == "image")
    assert row["from"] == "当时的画面" and "_media" not in plain
    for i in range(3):
        memory.remember(f"蓝色的那张图我说过 {i} 次", origin="user")
    seen = _recall(query="蓝色的那张图", also=["blue picture"], show=True, top_k=1)
    assert seen["_media"][0]["image_url"]["url"].endswith(_picture("blue"))

    from core.tool_result_text import tool_result_text

    assert "base64" not in tool_result_text(seen), "图走图的位置,不能混进文字结果里"


def test_pictures_live_in_the_data_directory(memory, tmp_path):
    memory.remember_media(_picture("red"), modality="image", mime="image/png", caption="x")
    assert media_store._root() == tmp_path / "memory_media"
    assert (tmp_path / "clip_memory").is_dir()


def test_weights_that_cannot_be_downloaded_are_not_retried_on_every_sentence(tmp_path, monkeypatch, caplog):
    tries = []

    def fail(self):
        tries.append(1)
        raise OSError("连不上")

    monkeypatch.setenv("GALAXY_CLIP_DIR", str(tmp_path))
    monkeypatch.setattr(ClipMemoryProvider, "_load", fail)
    picture = tmp_path / "a.png"
    picture.write_bytes(base64.b64decode(_picture("red")))
    p = ClipMemoryProvider()
    for _ in range(3):
        p.remember("x", modality="image", metadata={"media_path": str(picture)})
    assert len(tries) == 1 and "模型没加载成" in caplog.text


def test_what_was_on_camera_and_on_screen_is_remembered_with_what_was_said(memory, monkeypatch):
    from core import session_memory_facade as facade
    from core.perception import desktop_perception_store as dps

    class _Store:
        def snapshot_media(self):
            seen = {"image_b64": _picture("green"), "image_mime": "image/png"}
            return {**seen, "screen_b64": _picture("blue"), "screen_mime": "image/png"}

        def build_multimodal_context(self):
            return None

    monkeypatch.setattr(dps, "get_desktop_perception_store", lambda: _Store())

    async def go():
        await facade._remember_the_scene("s1", "帮我看看这个")

    asyncio.run(go())
    for colour, where in (("green", "camera"), ("blue", "screen")):
        hit = next(h for h in memory.recall(colour) if h.source == "clip")
        assert where in hit.content and "帮我看看这个" in hit.content and hit.metadata["session_id"] == "s1"


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("name", ["audio", "audios"])
def test_sounds_work_on_both_old_and_new_transformers(tmp_path, monkeypatch, wrapped, name):
    """transformers 5 改了参数名、又给返回值包了一层:照旧写法,录音一条都存不进去,而且只在 debug 日志里说。"""
    torch = pytest.importorskip("torch")
    pytest.importorskip("librosa")
    import types
    import wave

    class _Model:
        def get_text_features(self, **kw):
            return self._out()

        def get_audio_features(self, heard):
            assert heard == 48000
            return self._out()

        def _out(self):
            v = torch.tensor([[3.0, 4.0]])
            return types.SimpleNamespace(pooler_output=v) if wrapped else v

    body = {
        "audio": "def __call__(self, text=None, audio=None, **kw): return self.go(text, audio)",
        "audios": "def __call__(self, text=None, audios=None, **kw): return self.go(text, audios)",
    }[name]
    space: dict = {}
    exec(body, space)  # 两种签名只差一个参数名
    processor = type(
        "P", (), {"__call__": space["__call__"], "go": lambda self, t, a: {} if t else {"heard": len(a)}}
    )()
    path = tmp_path / "a.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x00" * 16000)
    monkeypatch.setenv("GALAXY_CLAP_DIR", str(tmp_path / "clap"))
    monkeypatch.setattr(ClapMemoryProvider, "_load", lambda self: (_Model(), processor))
    p = ClapMemoryProvider()
    p.remember("门铃响了", modality="audio", metadata={"media_path": str(path)})
    assert [(h.content, h.score) for h in p.recall("a doorbell")] == [("门铃响了", 1.0)]


def test_the_picture_really_reaches_the_model_in_the_loop_chat_uses(memory):
    """真跑时:工具拿到了图,模型那边一张没收到 —— 对话走的是通用工具循环,只改另一条等于没改。"""
    import types

    from core.agent.react_loop import run_react_tool_loop
    from core.memory.tools import dispatch_memory_tool

    memory.remember_media(_picture("blue"), modality="image", mime="image/png", caption="当时的屏幕")
    call = {"id": "1", "function": {"name": "memory__recall", "arguments": '{"query": "blue", "show": true}'}}
    asked = []

    async def llm(messages):
        asked.append(list(messages))
        return types.SimpleNamespace(content="看到了", tool_calls=[call] if len(asked) == 1 else [])

    async def dispatch(name, args):
        return await dispatch_memory_tool("recall", args)

    start = [{"role": "user", "content": "看看"}]
    asyncio.run(run_react_tool_loop(messages=start, llm_call=llm, dispatch_tool=dispatch, max_iterations=3))
    tool, picture = asked[1][-2:]
    assert tool["role"] == "tool" and "base64" not in tool["content"]
    assert picture["content"][1]["image_url"]["url"].endswith(_picture("blue"))
