"""克隆下来第一次启动(launcher/first_run.py):用哪个 Python、缺的怎么补、装不上怎么说。

真的从零装一遍由 CI 的 clone-start 在 Windows 和 Linux 上跑;这里只钉判断。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from launcher import deps, first_run
from launcher.record import EXIT_DEPENDENCY

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def clone(monkeypatch, tmp_path):
    """一份刚克隆的:没有 .venv,用的是什么都没装的系统 Python。"""
    monkeypatch.delenv("GALAXY_KEEP_ALIVE_PARENT", raising=False)
    monkeypatch.delenv("GALAXY_PIP_INDEX", raising=False)
    monkeypatch.setattr(first_run, "ROOT", tmp_path)
    monkeypatch.setattr(first_run, "VENV", tmp_path / ".venv")
    monkeypatch.setattr(first_run, "LOG", tmp_path / "logs" / "install.log")
    monkeypatch.setattr(first_run, "_given_up_file", lambda: tmp_path / "given-up.txt")
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: False)
    monkeypatch.setattr(first_run, "_used_here", lambda: False)
    monkeypatch.setattr(first_run, "_wants_a_window", lambda argv: False)
    monkeypatch.setattr(first_run, "_find_node", lambda: None)
    monkeypatch.setattr(deps, "missing_requirements", lambda: ["fastapi>=0.109", "odd>=1", "numpy>=1"])
    monkeypatch.setattr(deps, "quickest_first", list)
    monkeypatch.setattr(deps, "someone_answers", lambda indexes: True)
    return tmp_path


def _pip(monkeypatch, refuses=(), offline=False):
    """装一个假的 pip:``refuses`` 里的装不了,一批里有一个装不了就整批不装 —— 真的 pip 就是这样。"""
    asked = []

    def install(packages, **_):
        asked.append(list(packages))
        if offline:
            return deps.InstallResult(ok=False, target="", stderr_tail="ConnectionError")
        bad = [p for p in packages if p in refuses]
        return deps.InstallResult(
            ok=not bad, target="", stderr_tail="build failed" if bad else "", stopped_early=bool(bad)
        )

    monkeypatch.setattr(deps, "pip_install", install)
    return asked


def test_a_fresh_clone_builds_its_own_environment_and_moves_there(clone, monkeypatch):
    built = []
    monkeypatch.setattr(first_run, "_make_venv", lambda: built.append(1) or True)
    monkeypatch.setattr(first_run, "_hand_over", lambda python, argv: (str(python), list(argv)))
    where, argv = first_run.get_ready(["--port", "9000"])
    assert built and where.startswith(str(clone / ".venv")) and argv == ["--port", "9000"]


def test_the_environment_already_there_is_used_from_any_python(clone, monkeypatch):
    monkeypatch.setattr(first_run, "_used_in_venv", lambda: True)
    monkeypatch.setattr(first_run, "_works", lambda python: True)
    monkeypatch.setattr(first_run, "_make_venv", lambda: pytest.fail("不该重建"))
    monkeypatch.setattr(first_run, "_hand_over", lambda python, argv: 7)
    assert first_run.get_ready([]) == 7
    assert first_run.get_ready(["--stop"]) == 7, "只看一眼的也要换过去:系统的 Python 里没有 psutil,停不掉"


@pytest.mark.parametrize("argv", [["--help"], ["--stop"], ["--check-only"], ["nodes", "--json"], ["doctor"]])
def test_just_looking_installs_nothing(clone, monkeypatch, argv):
    monkeypatch.setattr(first_run, "_make_venv", lambda: pytest.fail("不该建环境"))
    asked = _pip(monkeypatch)
    assert first_run.get_ready(argv) is None and asked == []


def test_the_python_people_already_used_is_topped_up_in_place(clone, monkeypatch):
    monkeypatch.setattr(first_run, "_used_here", lambda: True)
    asked = _pip(monkeypatch)
    assert first_run.get_ready([]) is None
    assert asked == [["fastapi>=0.109", "odd>=1", "numpy>=1"]], "一次全装,依赖关系一起算"


def test_one_package_that_cannot_be_installed_does_not_stop_the_rest(clone, monkeypatch, capsys):
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: True)
    asked = _pip(monkeypatch, refuses=("odd>=1",))
    assert first_run.get_ready([]) is None, "少一个用不着它也能启动的,照样启动"
    assert ["fastapi>=0.109"] in asked and ["numpy>=1"] in asked
    assert "odd>=1" in capsys.readouterr().out

    monkeypatch.setattr(deps, "missing_requirements", lambda: ["odd>=1"])
    asked.clear()
    assert first_run.get_ready([]) is None and asked == [], "装不了的不每次启动都再试一遍"
    first_run.get_ready(["install"])
    assert asked == [["odd>=1"]], "自己说要装的时候再试"


def test_without_a_network_it_stops_and_says_so_and_tries_again_next_time(clone, monkeypatch, capsys):
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: True)
    monkeypatch.setattr(deps, "someone_answers", lambda indexes: False)
    asked = _pip(monkeypatch, offline=True)
    assert first_run.get_ready([]) == EXIT_DEPENDENCY
    assert len(asked) == 1, "网不通,拆开再装也一样"
    assert "网络" in capsys.readouterr().out
    assert not (clone / "given-up.txt").exists()


def test_the_index_written_in_env_file_counts(clone, monkeypatch):
    (clone / ".env").write_text("GALAXY_PIP_INDEX=https://my.corp/simple  # 公司的\n", encoding="utf-8")
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: True)
    _pip(monkeypatch)
    try:
        first_run.get_ready([])
        assert deps.pip_index_candidates()[0] == "https://my.corp/simple"
    finally:
        os.environ.pop("GALAXY_PIP_INDEX", None)


def test_the_quickest_index_goes_first_and_a_dead_one_last(monkeypatch):
    monkeypatch.delenv("GALAXY_PIP_INDEX", raising=False)
    monkeypatch.setattr(deps, "_pip_has_its_own_index", lambda: False)
    monkeypatch.setattr(deps, "_ask_each", lambda candidates: {None: 2.0, "https://b": 0.1})
    assert deps.quickest_first([None, "https://a", "https://b"]) == ["https://b", None, "https://a"]


@pytest.mark.skipif(os.name == "nt", reason="Windows 那份由 clone-start 真跑")
def test_node_installed_by_pip_brings_a_working_npm(monkeypatch, tmp_path):
    """pip 那份 Node.js 自带的 npm 入口跑不起来:换成自己写的,路径里有空格和中文也要行。"""
    home = tmp_path / "我的 电脑" / "nodejs_wheel"
    (home / "bin").mkdir(parents=True)
    (home / "__init__.py").write_text("")
    (home / "bin" / "node").write_text('#!/bin/sh\necho "$@"\n')
    (home / "bin" / "node").chmod(0o755)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "我的 电脑"))
    monkeypatch.setattr(
        first_run.importlib.util, "find_spec", lambda name: SimpleNamespace(origin=str(home / "__init__.py"))
    )
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(first_run.shutil, "which", lambda name: None)
    first_run._find_node()
    said = subprocess.run("npm install x", shell=True, capture_output=True, text=True).stdout
    assert said.strip().endswith("npm/bin/npm-cli.js install x")


def test_first_run_needs_nothing_installed():
    """它跑的时候一个依赖都没有:只许用标准库。``-S`` = 不看 site-packages。"""
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import launcher.first_run, launcher.deps"
    done = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert done.returncode == 0, done.stderr


def test_line_endings_survive_a_windows_clone():
    """Windows 的 git 默认把换行改成 CRLF:.sh 改了就跑不起来,.ps1 没有 BOM 的中文会让 PowerShell 5.1 报语法错。"""
    rules = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh  text eol=lf" in rules and "*.bat text eol=crlf" in rules
    listed = subprocess.run(["git", "ls-files", "*.ps1"], capture_output=True, text=True, cwd=ROOT).stdout.split()
    bad = [f for f in listed if not (raw := (ROOT / f).read_bytes()).isascii() and not raw.startswith(b"\xef\xbb\xbf")]
    assert bad == []
