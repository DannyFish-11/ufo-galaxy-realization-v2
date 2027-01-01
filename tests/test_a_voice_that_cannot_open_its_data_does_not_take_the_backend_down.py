"""离线朗读用的 espeak 打不开自己的数据目录时,会 ``exit(1)`` 把整个后端带走(真机:「后端意外退出,退出码 1」)。

所以先试过能打开的目录再交给它;哪个都打不开,就只是这个引擎用不了,换下一个出声。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from core.tts import kokoro_engine


@pytest.fixture
def espeak(monkeypatch, tmp_path):
    """装在「张三」家里的 espeak;``opens`` 说了算哪些目录打得开。"""
    data = tmp_path / "张三" / "espeak-ng-data"
    data.mkdir(parents=True)
    (data / "phontab").write_bytes(b"x")
    loader = types.ModuleType("espeakng_loader")
    loader.get_library_path = lambda: "espeak"
    loader.get_data_path = lambda: str(data)
    monkeypatch.setitem(sys.modules, "espeakng_loader", loader)
    monkeypatch.setenv("GALAXY_KOKORO_DIR", str(tmp_path / "kokoro"))

    class Library:
        opens = staticmethod(lambda path: True)

        def espeak_ng_InitializePath(self, path):
            self.path = path.decode("utf-8")

        def espeak_ng_Initialize(self, _context):
            return 0 if Library.opens(self.path) else 2

    monkeypatch.setattr(kokoro_engine.ctypes, "CDLL", lambda _path: Library())
    return Library, data, tmp_path / "kokoro" / "espeak-ng-data"


def test_the_bundled_data_is_used_when_it_opens(espeak):
    _library, data, ours = espeak
    assert kokoro_engine._espeak_data() == str(data)
    assert not ours.exists()


def test_data_it_cannot_open_is_copied_to_where_it_can(espeak):
    library, _data, ours = espeak
    library.opens = staticmethod(lambda path: "张三" not in path)
    assert kokoro_engine._espeak_data() == str(ours)
    assert (Path(ours) / "phontab").read_bytes() == b"x"


def test_on_windows_a_chinese_path_is_not_trusted_even_if_it_seems_to_open(espeak, monkeypatch, tmp_path):
    _library, _data, _ours = espeak
    monkeypatch.setattr(kokoro_engine.sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    monkeypatch.setenv("GALAXY_KOKORO_DIR", str(tmp_path / "张三" / "kokoro"))
    assert kokoro_engine._espeak_data() == str(tmp_path / "ProgramData" / "lumiv" / "espeak-ng-data")


def test_a_clone_in_a_chinese_folder_falls_back_to_programdata(espeak, monkeypatch, tmp_path):
    library, _data, _ours = espeak
    library.opens = staticmethod(lambda path: "张三" not in path)
    monkeypatch.setenv("GALAXY_KOKORO_DIR", str(tmp_path / "张三" / "kokoro"))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    assert kokoro_engine._espeak_data() == str(tmp_path / "ProgramData" / "lumiv" / "espeak-ng-data")


def test_when_nothing_opens_it_is_an_error_not_an_exit(espeak, monkeypatch):
    library, _data, _ours = espeak
    library.opens = staticmethod(lambda path: False)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(EspeakConfig=dict, Kokoro=None))
    with pytest.raises(RuntimeError, match="espeak"):
        kokoro_engine.KokoroTTSEngine()._ensure_loaded()


def test_the_real_library_says_no_without_leaving():
    loader = pytest.importorskip("espeakng_loader")
    library = kokoro_engine.ctypes.CDLL(loader.get_library_path())
    library.espeak_ng_InitializePath(b"/nowhere")
    assert library.espeak_ng_Initialize(None) != 0
    assert kokoro_engine._espeak_data() == loader.get_data_path()
