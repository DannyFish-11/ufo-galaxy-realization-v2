"""``python main.py`` 自带的看护:真起进程、真杀,只把「整套系统」换成一个小脚本。"""

import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from launcher import keep_alive

REPO = Path(__file__).resolve().parent.parent
posix_only = pytest.mark.skipif(os.name == "nt", reason="用 POSIX 信号模拟崩溃 / 停机")


@pytest.mark.parametrize("code", [0, 2, 4, 5, 130, 143, -2, -15])
def test_stopping_on_purpose_is_not_a_crash(code):
    assert not keep_alive.crashed(code, 3600)


@pytest.mark.parametrize("code", [-9, -11, 3, 134, 0xC0000005, 1])
def test_dying_is_a_crash(code):
    assert keep_alive.crashed(code, 3600)


def test_failing_to_start_is_not_retried():
    assert not keep_alive.crashed(1, 3)
    assert keep_alive.crashed(-9, 3)


@pytest.fixture
def system(tmp_path):
    """一个目录,里面的 main.py 用真的 keep_alive,干的活由 ``work`` 给。"""

    def make(work: str, env=None):
        (tmp_path / "launcher").mkdir(exist_ok=True)
        (tmp_path / "launcher" / "__init__.py").write_text("")
        for name in ("keep_alive.py", "record.py"):
            shutil.copy(REPO / "launcher" / name, tmp_path / "launcher" / name)
        (tmp_path / "main.py").write_text(
            "import os, sys, time, signal\nfrom launcher import keep_alive as k\n"
            "k.WAITS_S = (0.05, 0.05)\n"
            "if '--stop' in sys.argv:\n    print(k.stop(5)); sys.exit(0)\n"
            "if not k.is_the_backend():\n    sys.exit(k.watch(lambda t: print(t, flush=True)))\n"
            "print('up', os.getpid(), flush=True)\n" + textwrap.dedent(work),
            encoding="utf-8",
        )
        return subprocess.Popen(
            [sys.executable, "main.py"],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, **(env or {})},
        )

    yield make


def until(check, wait=10.0):
    end = time.time() + wait
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError("等不到")


@posix_only
def test_killed_it_comes_back(system):
    p = system("time.sleep(30)")
    first = int(p.stdout.readline().split()[1])
    os.kill(first, signal.SIGKILL)
    said = p.stdout.readline()
    assert "意外退出" in said and "-9" in said
    line = p.stdout.readline().split()
    assert int(line[1]) != first
    p.terminate()
    assert p.wait(10) != 0 and not psutil.pid_exists(int(line[1]))


@posix_only
def test_crashing_every_time_it_gives_up(system):
    p = system("os.kill(os.getpid(), signal.SIGKILL)")
    out, _ = p.communicate(timeout=20)
    assert out.count("up ") == 3 and "不再自动拉起" in out


def test_ending_on_purpose_ends_it(system):
    p = system("sys.exit(4)")
    out, _ = p.communicate(timeout=20)
    assert p.returncode == 4 and out.count("up ") == 1


@posix_only
def test_the_watcher_gone_takes_the_backend_with_it(system):
    p = system("time.sleep(30)")
    backend = int(p.stdout.readline().split()[1])
    p.kill()
    p.wait(5)
    until(lambda: not psutil.pid_exists(backend) or psutil.Process(backend).status() == psutil.STATUS_ZOMBIE)


@posix_only
def test_stop_stops_both_and_nothing_comes_back(system, tmp_path):
    p = system("time.sleep(30)")
    backend = int(p.stdout.readline().split()[1])
    assert int((tmp_path / ".backend.pid").read_text()) == p.pid
    done = subprocess.run(
        [sys.executable, "main.py", "--stop"], cwd=tmp_path, capture_output=True, text=True, timeout=30
    )
    assert str(p.pid) in done.stdout
    p.wait(10)
    until(lambda: not psutil.pid_exists(backend))
    assert not (tmp_path / ".backend.pid").exists()


@posix_only
def test_stop_leaves_someone_elses_process_alone(system, tmp_path):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path)
    try:
        p = system("sys.exit(0)")
        p.communicate(timeout=20)
        (tmp_path / ".backend.pid").write_text(str(other.pid))
        subprocess.run([sys.executable, "main.py", "--stop"], cwd=tmp_path, check=True, timeout=30)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


@posix_only
def test_a_second_ctrl_c_in_the_middle_of_the_first_still_stops():
    """双击 Ctrl+C:第二下打断了对第一下的处理。此前看护的那个会把自己锁死,谁也停不掉。"""
    code = """
        import os, signal, sys
        from launcher import keep_alive as k
        k._command = lambda: [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(30)"]
        k._write_pid = k._clear_pid = lambda: None
        left = [20]

        def trace(frame, event, arg):
            if event == "call":
                inside = frame.f_code.co_name == "_stop" or frame.f_back.f_trace is trace
                return trace if inside and "subprocess" not in frame.f_code.co_filename else None
            if left[0] and event == "line":
                left[0] -= 1
                os.kill(os.getpid(), signal.SIGTERM)
            return trace

        sys.settrace(trace)
        sys.exit(k.watch())
    """
    p = subprocess.Popen([sys.executable, "-c", textwrap.dedent(code)], cwd=REPO, stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline() == "up\n"
    p.send_signal(signal.SIGTERM)
    try:
        assert p.wait(5) == 143
    finally:
        if p.poll() is None:
            for child in psutil.Process(p.pid).children():
                child.kill()
            p.kill()


def test_a_half_done_download_does_not_keep_a_stopped_backend_alive():
    """真跑:听写模型下到一半按了停止,屏幕上说「已停止」,进程却一直赖着,再启动就撞上它。"""
    code = (
        "import threading, time\n"
        "from launcher.keep_alive import leave\n"
        "threading.Thread(target=time.sleep, args=(60,)).start()\n"
        "raise SystemExit(leave(130, 0.3))\n"
    )
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent, timeout=30)
    assert done.returncode == 130
    assert time.monotonic() - started < 20
