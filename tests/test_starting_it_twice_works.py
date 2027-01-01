"""再启动一次时,上一份还在后台:叫出它的窗口,或者换成新的,别人的程序不动。真起进程、真占端口。

所有者的 Windows 上:上一次的后端还在,端口预检没看出来,uvicorn 报 10048,后面照样起完一整套还写「就绪」。
"""

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from launcher import keep_alive, one_copy, port_guard
from launcher.record import EXIT_OK, EXIT_PORT_IN_USE

REPO = Path(__file__).resolve().parent.parent

# 外面一个、里面一个,和真的一样;里面那个听端口
GALAXY = """
import http.server, subprocess, sys
port, answers = sys.argv[1], sys.argv[2]
if len(sys.argv) == 3:
    sys.exit(subprocess.call([sys.executable, "main.py", port, answers, "inner"]))
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(int(answers)); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(("0.0.0.0", int(port)), H).serve_forever()
"""


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """一个装着 Galaxy 的目录;``start`` 起一份,``again`` 再启动一次。"""
    (tmp_path / "main.py").write_text(GALAXY, encoding="utf-8")
    (tmp_path / ".git" / "logs").mkdir(parents=True)
    head = tmp_path / ".git" / "logs" / "HEAD"
    head.write_text("")
    os.utime(head, (1, 1))
    monkeypatch.setattr(keep_alive, "ROOT", tmp_path)
    monkeypatch.setattr(keep_alive, "PID_FILE", tmp_path / ".backend.pid")
    monkeypatch.setattr(one_copy, "_ASK_S", (0.5, 0.5))
    monkeypatch.setattr(one_copy, "_shell", lambda: None)
    end = keep_alive.end
    monkeypatch.setattr(keep_alive, "end", lambda proc, wait_s=0: end(proc, 0.5))  # 这个小脚本不会自己收,别等
    started = []

    class Desk:
        said: list = []
        woken = 0
        updated = head

        def __init__(self):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]

        def update(self, later_s=5.0):
            """现在这份启动以后才更新的代码。"""
            when = time.time() + later_s
            os.utime(self.updated, (when, when))

        def start(self, answers=200, cwd=tmp_path, prefix=()):
            proc = subprocess.Popen([*prefix, sys.executable, "main.py", str(self.port), str(answers)], cwd=cwd)
            started.append(proc)
            end = time.time() + 15
            while not port_guard.someone_listens(self.port):
                assert time.time() < end
                time.sleep(0.05)
            return proc

        def again(self):
            self.said = []
            return one_copy.make_way(self.port, lambda *a: self.said.append(" ".join(a)), lambda: 77)

    d = Desk()

    def wake():
        d.woken += 1
        return True

    monkeypatch.setattr(one_copy, "_wake_the_window", wake)
    yield d
    for proc in started:
        try:
            keep_alive.end(psutil.Process(proc.pid))
        except psutil.Error:
            pass
        proc.wait(5)


def test_nothing_running_just_starts(desk):
    assert desk.again() is None and desk.said == []


def test_the_same_version_is_brought_up_instead_of_started_twice(desk):
    first = desk.start()
    assert desk.again() == EXIT_OK
    assert desk.woken == 1 and first.poll() is None
    assert "已经在跑" in desk.said[0]


def test_started_right_after_an_update_is_not_an_old_one(desk):
    """``git pull`` 完马上启动:系统报的启动时间会早到一秒,看起来像更新之前就在跑。"""
    first = desk.start()
    desk.update(later_s=psutil.Process(first.pid).create_time() + 0.9 - time.time())
    assert desk.again() == EXIT_OK and desk.woken == 1


def test_its_window_is_gone_so_a_new_one_is_opened(desk, monkeypatch):
    desk.start()
    monkeypatch.setattr(one_copy, "_wake_the_window", lambda: False)
    assert desk.again() == 77


@pytest.mark.parametrize("why", ["old code", "not answering"])
def test_a_stale_one_makes_way(desk, why):
    first = desk.start(answers=200 if why == "old code" else 500)
    if why == "old code":
        desk.update()
    assert desk.again() is None
    first.wait(5)
    assert not port_guard.someone_listens(desk.port), "里面那个也得停,端口才空得出来"


@pytest.mark.skipif(os.name == "nt", reason="用 sh 套一层")
def test_a_wrapper_around_it_is_not_it(desk, tmp_path):
    """套在外面的 ``sh`` 命令行里也有 ``main.py``;对着它喊停,里面的听不见,要干等到超时。"""
    wrapper = desk.start(prefix=["/bin/sh", "-c", '"$@"; true', "sh"])
    found = keep_alive.whole(one_copy._listener(desk.port))
    assert found.pid != wrapper.pid and found.ppid() == wrapper.pid


def test_one_that_cannot_be_stopped_is_said_out_loud(desk, monkeypatch):
    first = desk.start()
    desk.update()
    monkeypatch.setattr(keep_alive, "end", lambda *_, **__: None)  # 管理员身份启动的,停不动
    assert desk.again() == EXIT_PORT_IN_USE
    assert str(first.pid) in desk.said[-1]
    monkeypatch.undo()


def test_a_window_that_stays_is_not_waited_for(tmp_path, monkeypatch):
    """Windows 上窗口不会跟着后端关。它不是后端,不值得为它等满那二十几秒。"""
    monkeypatch.setattr(keep_alive, "ROOT", tmp_path)
    monkeypatch.setattr(keep_alive, "PID_FILE", tmp_path / ".backend.pid")
    window = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    (tmp_path / "main.py").write_text(
        f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {window!r}]); time.sleep(60)"
    )
    proc = psutil.Process(subprocess.Popen([sys.executable, "main.py"], cwd=tmp_path).pid)
    until = time.time() + 15
    while not proc.children():
        assert time.time() < until
        time.sleep(0.05)
    left = proc.children()
    asked = time.time()
    keep_alive.end(proc)
    assert time.time() - asked < 10
    assert not any(p.is_running() for p in left)


def test_ending_what_is_already_gone_is_fine():
    gone = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    proc = psutil.Process(gone.pid)
    gone.communicate(b"\n")
    keep_alive.end(proc)


def test_someone_elses_program_is_named_and_left_alone(desk, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "main.py").write_text(GALAXY, encoding="utf-8")
    theirs = desk.start(cwd=other)
    desk.update()
    assert desk.again() == EXIT_PORT_IN_USE
    assert re.search(r"pid \d+", desk.said[0])
    assert theirs.poll() is None


def test_stop_finds_one_that_left_no_pid_file(desk):
    first = desk.start()
    assert not keep_alive.PID_FILE.exists()
    assert str(first.pid) in one_copy.stop_leftovers(desk.port)
    first.wait(5)
    assert one_copy.stop_leftovers(desk.port) == ""


def test_a_listener_is_noticed_even_where_a_second_bind_would_pass(monkeypatch):
    with socket.socket() as holder:
        holder.bind(("0.0.0.0", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        monkeypatch.setattr(socket.socket, "bind", lambda *_: None)  # 所有者的 Windows 上试绑通过了
        assert port_guard._probe_port_bindable(port)


def test_the_window_waits_for_the_backend_that_opened_it():
    """窗口比网关先起来;那一套后端还在,它就等着,不自己再拉一套去抢端口。"""
    js = (REPO / "electron" / "main.js").read_text(encoding="utf-8")
    ensure = js[js.index("async function ensureGatewayOnline") : js.index("function backendStatusSnapshot")]
    assert ensure.index("while (_backendIsComing())") < ensure.index("spawn(py, args")
    assert "process.env.GALAXY_BACKEND_PID" in js
    assert "GALAXY_BACKEND_PID" in (REPO / "launcher" / "keep_alive.py").read_text(encoding="utf-8")
    assert ".finally(() => { backendStartPromise = null; })" in ensure
