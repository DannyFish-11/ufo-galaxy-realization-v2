"""克隆下来第一次启动(launcher/first_run.py、launcher/later.py):用哪个 Python、先装哪些、其余的怎么在后台装好接上。

真的从零装一遍由 CI 的 clone-start 在 Windows 和 Linux 上跑;这里只钉判断。
"""

from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from launcher import deps, first_run, keep_alive, later
from launcher.record import EXIT_AGAIN, EXIT_DEPENDENCY

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def clone(monkeypatch, tmp_path):
    """一份刚克隆的:没有 .venv,用的是什么都没装的系统 Python。"""
    monkeypatch.delenv("GALAXY_KEEP_ALIVE_PARENT", raising=False)
    monkeypatch.delenv("GALAXY_PIP_INDEX", raising=False)
    monkeypatch.setenv("GALAXY_BANNER_SHOWN", "1")
    monkeypatch.setattr(first_run, "ROOT", tmp_path)
    monkeypatch.setattr(first_run, "VENV", tmp_path / ".venv")
    monkeypatch.setattr(first_run, "LOG", tmp_path / "logs" / "install.log")
    monkeypatch.setattr(first_run, "_given_up_file", lambda: tmp_path / "given-up.txt")
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: False)
    monkeypatch.setattr(first_run, "_used_here", lambda: False)
    monkeypatch.setattr(first_run, "wants_a_window", lambda argv: False)
    monkeypatch.setattr(first_run, "find_node", lambda: None)
    monkeypatch.setattr(deps, "missing_requirements", lambda: ["fastapi>=0.109", "nats-py>=2", "odd>=1", "numpy>=1"])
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


def test_only_what_starting_needs_is_installed_up_front(clone, monkeypatch):
    """所有者:「还要等半天先装依赖」——前面只装启动必需的,其余的起来以后在后台装。"""
    monkeypatch.setattr(first_run, "_used_here", lambda: True)
    asked = _pip(monkeypatch)
    assert first_run.get_ready([]) is None
    assert asked == [["fastapi>=0.109", "nats-py>=2", "numpy>=1"]], "一次全装,依赖关系一起算"

    monkeypatch.setattr(deps, "missing_requirements", lambda: ["odd>=1"])
    asked.clear()
    assert first_run.get_ready([]) is None and asked == [], "只缺用不着它也能启动的:一秒都不等"
    first_run.install_the_rest(["--backend"])
    assert asked == [["odd>=1"]]


def test_the_window_gets_its_node_before_the_big_ones(clone, monkeypatch):
    monkeypatch.setattr(first_run, "wants_a_window", lambda argv: True)
    monkeypatch.setattr(first_run, "has_node", lambda: False)
    monkeypatch.setattr(deps, "missing_requirements", lambda: ["odd>=1"])
    asked = _pip(monkeypatch)
    first_run.install_the_rest([])
    assert asked == [[first_run.NODE], ["odd>=1"]]


def test_the_banner_comes_before_everything_and_only_once(clone, monkeypatch, capsys):
    """所有者:「你直接把横幅改没了」。"""
    monkeypatch.setenv("GALAXY_BANNER_SHOWN", "")
    monkeypatch.setattr(first_run, "_make_venv", lambda: first_run._say("建虚拟环境") or True)
    monkeypatch.setattr(first_run, "_hand_over", lambda python, argv: 0)
    first_run.get_ready([])
    said = capsys.readouterr().out
    assert 0 < said.index("L4") < said.index("建虚拟环境")
    first_run.get_ready([])  # 换到 .venv 里又走一遍
    assert "L4" not in capsys.readouterr().out


def test_one_package_that_cannot_be_installed_does_not_stop_the_rest(clone, monkeypatch, capsys):
    monkeypatch.setattr(first_run, "_in_its_own_environment", lambda: True)
    asked = _pip(monkeypatch, refuses=("odd>=1",))
    first_run.get_ready(["install"])
    assert ["fastapi>=0.109", "nats-py>=2"] in asked and ["numpy>=1"] in asked
    assert "odd>=1" in capsys.readouterr().out

    monkeypatch.setattr(deps, "missing_requirements", lambda: ["odd>=1"])
    asked.clear()
    first_run.install_the_rest([])
    assert asked == [], "装不了的不每次启动都再试一遍"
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
    first_run.find_node()
    said = subprocess.run("npm install x", shell=True, capture_output=True, text=True).stdout
    assert said.strip().endswith("npm/bin/npm-cli.js install x")


def test_first_run_needs_nothing_installed():
    """它跑的时候一个依赖都没有:只许用标准库。``-S`` = 不看 site-packages。"""
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import launcher.first_run, launcher.deps, core.ascii_art"
    done = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert done.returncode == 0, done.stderr


# ── 起来以后接着装 ────────────────────────────────────────────────────────────


class _Installer:
    def wait(self):
        return 0


def _pick_up(monkeypatch, before, left, in_use=lambda: False):
    monkeypatch.setattr(later, "_installer", _Installer())
    monkeypatch.setattr(later, "_before", before)
    monkeypatch.setattr(later, "_LOOK_EVERY_S", 0)
    monkeypatch.setattr(later, "_in_use", in_use)
    monkeypatch.setattr(later, "step", lambda *a, **k: None)
    monkeypatch.setattr(deps, "missing_requirements", lambda: left)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    again = []
    asyncio.run(later.pick_up(None, lambda: again.append(1)))
    return len(again)


def test_what_came_later_is_picked_up_only_when_nobody_is_waiting(monkeypatch):
    busy = [True, True, False, True, False, False, False]
    assert _pick_up(monkeypatch, ["odd>=1"], [], in_use=lambda: busy.pop(0)) == 1
    assert busy == [], "中间又有人用了,重新数"


def test_nothing_new_means_no_restart(monkeypatch):
    """装不上的每次都没装上:为它重新起,就停不下来了。"""
    assert _pick_up(monkeypatch, ["odd>=1"], ["odd>=1"]) == 0
    assert _pick_up(monkeypatch, [first_run.NODE], []) == 0, "只多了 Node.js:窗口自己会开,后端用不着它"


def test_the_keeper_starts_it_again_at_once_and_says_why(monkeypatch, tmp_path):
    main = tmp_path / "main.py"
    main.write_text(
        "import os, sys\n"
        "open('seen', 'a').write(os.environ.get('GALAXY_PICKING_UP', '-'))\n"
        f"sys.exit({EXIT_AGAIN} if len(open('seen').read()) < 2 else 0)\n"
    )
    monkeypatch.setattr(keep_alive, "ROOT", tmp_path)
    monkeypatch.setattr(keep_alive, "PID_FILE", tmp_path / ".backend.pid")
    monkeypatch.setattr(keep_alive.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.chdir(tmp_path)
    assert keep_alive.watch(say=lambda text: pytest.fail(text)) == 0
    assert (tmp_path / "seen").read_text() == "-1"


def test_the_second_pass_shows_only_the_result_unless_it_fails(monkeypatch):
    for failed in (False, True):
        screen = io.StringIO()
        monkeypatch.setattr(sys, "stdout", screen)
        monkeypatch.setattr(sys, "stderr", screen)
        monkeypatch.setattr(later.atexit, "register", lambda *a: None)
        monkeypatch.setenv("GALAXY_PICKING_UP", "1")
        later.hold_the_screen()
        assert later.picking_up()
        print("中间的过程")
        later.release_the_screen(show=failed)
        print("就绪")
        assert screen.getvalue() == ("中间的过程\n" if failed else "") + "就绪\n"


def test_line_endings_survive_a_windows_clone():
    """Windows 的 git 默认把换行改成 CRLF:.sh 改了就跑不起来,.ps1 没有 BOM 的中文会让 PowerShell 5.1 报语法错。"""
    rules = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh  text eol=lf" in rules and "*.bat text eol=crlf" in rules
    listed = subprocess.run(["git", "ls-files", "*.ps1"], capture_output=True, text=True, cwd=ROOT).stdout.split()
    bad = [f for f in listed if not (raw := (ROOT / f).read_bytes()).isascii() and not raw.startswith(b"\xef\xbb\xbf")]
    assert bad == []
