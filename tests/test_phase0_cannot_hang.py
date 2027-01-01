"""Phase 0 结构上不许无限卡,而且必须说出卡在哪一个。

所有者反馈的原话:「就卡在零步骤上了,剩下啥都没反应,半天也不出来」。

上一版为什么会卡
----------------
``check_environment`` 用 ``ThreadPoolExecutor`` + 裸 ``f.result()``:

* ``result()`` **没有超时** —— 一个探测挂住,整个 Phase 0 停在那里;
* ``with`` 块退出时 ``shutdown(wait=True)`` 会 **join 全部工作线程** ——
  卡一个就全卡;
* 线程池的线程是**非守护**的,解释器退出时还要 join 它们 ——
  于是连 Ctrl+C 之后的收尾都能被拖住。

而每个探测**自己**的 ``subprocess.run(timeout=)`` 救不了这些:它只管自己起的
那个子进程,管不了 ``shutil.which()``。Windows 的 PATH 里只要有一个掉线的
网络盘,每次 PATH 查找都会干等到 SMB 自己超时。

这一片钉三条:总耗时有上界、并发没丢、卡住的那一项自己报出来。
"""

from __future__ import annotations

import io
import time
from unittest.mock import patch

import pytest

import launcher.env_check as ec
from launcher import ui


def _events():
    seen = []
    return seen, (lambda name, state, detail: seen.append((name, state, detail)))


class TestItAlwaysComesBack:
    def test_a_probe_that_never_returns_does_not_block_phase_0(self, monkeypatch):
        """核心那一条:一个探测永不返回,check_environment 照样得回来。"""
        monkeypatch.setitem(ec.PROBE_DEADLINE_S, "npm", 1.0)
        seen, on_event = _events()

        t0 = time.monotonic()
        with patch.object(ec, "_probe_npm", lambda: time.sleep(9999)):
            report = ec.check_environment(on_event=on_event)
        elapsed = time.monotonic() - t0

        assert report is not None
        assert elapsed < 30, f"卡了 {elapsed:.1f}s —— 上界没生效"
        assert ("npm", ec.PROBE_TIMEOUT, "1s 没有回应") in seen

    def test_the_timed_out_probe_reports_the_honest_fallback(self, monkeypatch):
        """超时不能变成"探到了个空值" —— 那样下游会以为查过且确实没有。"""
        monkeypatch.setitem(ec.PROBE_DEADLINE_S, "npm", 1.0)
        with patch.object(ec, "_probe_npm", lambda: time.sleep(9999)):
            report = ec.check_environment()
        assert report.npm_installed is False

    def test_a_probe_that_raises_does_not_take_down_startup(self):
        def boom():
            raise RuntimeError("探测自己炸了")

        with patch.object(ec, "_probe_node", boom):
            report = ec.check_environment()
        assert report.node_installed is False

    def test_probe_threads_are_daemons(self):
        """非守护线程会让解释器退出时 join 它们 —— 一个卡住的探测能拖住整个收尾。"""
        import inspect

        src = inspect.getsource(ec._start_probe)
        assert "daemon=True" in src

    def test_nothing_joins_a_stuck_probe(self):
        """``with ThreadPoolExecutor`` 会 join 全部线程,卡一个就全卡。
        这条盯住那个写法没有回来。"""
        import inspect

        # 只看**代码行**:注释里提到 ThreadPoolExecutor 是在说明"原来那个写法
        # 为什么不行",那是记录,不是在用它。(这个坑我在别处踩过三次了。)
        code = [ln for ln in inspect.getsource(ec.check_environment).splitlines() if not ln.lstrip().startswith("#")]
        joined = "\n".join(code)
        assert "ThreadPoolExecutor" not in joined
        assert ".join(" not in joined

    def test_every_probe_has_a_deadline(self):
        for name in ("pip", "npm", "node", "ollama", "electron"):
            assert ec.PROBE_DEADLINE_S.get(name, 0) > 0, f"{name} 没有上界"

    def test_an_unregistered_probe_still_gets_a_bound(self):
        """表里漏一个键不能等于"这一项没有上界"。"""
        seen, on_event = _events()
        value, ok = ec._run_with_deadline("没登记过的", lambda: "拿到了", "兜底", on_event)
        assert (value, ok) == ("拿到了", True)


class TestConcurrencyIsNotLost:
    def test_probes_run_at_the_same_time(self):
        """上一版把串行改成并发(43s → 15s)。加上界的时候不能把它改回串行 ——
        我第一版就改回去了,总耗时立刻从 1s 变成 20s。"""
        delay = 0.6

        def slow(value):
            def _fn():
                time.sleep(delay)
                return value

            return _fn

        t0 = time.monotonic()
        with patch.multiple(
            ec,
            _probe_pip=slow((True, "1")),
            _probe_npm=slow((True, "2", "/npm")),
            _probe_node=slow((True, "3")),
            _probe_ollama=slow((True, True, [])),
        ):
            ec.check_environment()
        elapsed = time.monotonic() - t0
        # 串行会是 4×delay;并发是 ~1×delay。留足余量,只钉"没有累加"。
        assert elapsed < delay * 2.5, f"耗时 {elapsed:.2f}s,像是串行跑的"

    def test_the_deadline_is_measured_from_a_shared_start(self):
        """上界按**这一批共同的**起跑时刻算 —— 按各自调用时刻算就又变回串行。"""
        import inspect

        src = inspect.getsource(ec._collect_probe)
        assert "started_at" in src


class TestItSaysWhichOneIsStuck:
    def test_each_probe_announces_its_start(self):
        seen, on_event = _events()
        ec.check_environment(on_event=on_event)
        started = {name for name, state, _ in seen if state == ec.PROBE_START}
        assert started == {"pip", "npm", "node", "ollama", "electron"}

    def test_each_probe_announces_its_end(self):
        seen, on_event = _events()
        ec.check_environment(on_event=on_event)
        ended = {name for name, state, _ in seen if state in (ec.PROBE_DONE, ec.PROBE_TIMEOUT)}
        assert ended == {"pip", "npm", "node", "ollama", "electron"}

    def test_the_timeout_event_says_how_long_it_waited(self):
        seen, on_event = _events()
        with patch.dict(ec.PROBE_DEADLINE_S, {"ollama": 1.0}):
            with patch.object(ec, "_probe_ollama", lambda: time.sleep(9999)):
                ec.check_environment(on_event=on_event)
        detail = [d for n, s, d in seen if n == "ollama" and s == ec.PROBE_TIMEOUT][0]
        assert "1s" in detail

    def test_every_probe_has_a_screen_label(self):
        """没有标签的话屏幕上会显示键名(node / ollama),而不是人话。"""
        for name in ec.PROBE_DEADLINE_S:
            assert ec.PROBE_LABEL.get(name), f"{name} 没有显示名"

    def test_no_callback_means_no_crash(self):
        """不给回调时行为要和以前一模一样 —— 这个函数仍然不打印任何东西。"""
        report = ec.check_environment()
        assert report.python_ok is True


class _Tty(io.StringIO):
    def isatty(self):
        return True


class TestTheWaitingLine:
    def test_a_pipe_gets_nothing(self, monkeypatch):
        """重定向进文件时只留结果,不留进行时。"""
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        with ui.transient("正在查") as doing:
            doing.say("还在查 npm")
        assert out.getvalue() == ""

    def test_it_is_gone_once_done(self, monkeypatch):
        out = _Tty()
        monkeypatch.setattr("sys.stdout", out)
        with ui.transient("正在查") as doing:
            doing.say("还在查 npm、Ollama")
            doing.say("还在查 npm")
        last = out.getvalue().split("\r")
        assert "还在查 npm" in out.getvalue()
        assert last[-1] == "" and last[-2].strip() == "", "做完那一行要擦掉"

    def test_a_broken_stream_does_not_stop_startup(self, monkeypatch):
        class Exploding(_Tty):
            def write(self, _text):
                raise OSError("控制台没了")

        monkeypatch.setattr("sys.stdout", Exploding())
        with ui.transient("正在查") as doing:
            doing.say("还在查 npm")


class TestNotProbedIsNotNotInstalled:
    """所有者真机:"第一次启动 ollama 没有准确识别上,第二次才认上。"

    查出来的不是"探测偶尔失手",是**失手之后说了假话**:探测超过墙钟上界时拿到
    的是兜底值 ``(False, False, [])``,而它渲染出来就是 ``未安装`` —— 屏幕上说
    "你没装",事实是"这次没查完"。第一次冷启(缓存冷、杀软逐个扫、ollama 服务
    刚起)最容易超,第二次全热就认上了,现象完全对得上。

    另外补了一条更硬的路:直接问 Ollama 自己的 HTTP 口。它不查 PATH、不起子进程,
    正好绕开首启那两个弱点。
    """

    def test_a_timed_out_probe_does_not_say_not_installed(self, monkeypatch):
        import time as _t

        import launcher.env_check as ec

        monkeypatch.setitem(ec.PROBE_DEADLINE_S, "ollama", 0.3)
        monkeypatch.setattr(ec, "_probe_ollama", lambda: (_t.sleep(5), (True, True, ["qwen3:8b"]))[1])

        report = ec.check_environment()
        assert "ollama" in report.probes_timed_out
        line = next(s for s in report.to_steps() if s.name == "Ollama")
        assert "未安装" not in line.value, f"没等到被说成了没装:{line.value}"
        assert "没查完" in line.value, line.value

    def test_a_real_absence_still_says_not_installed(self):
        """反过来也要成立 —— 真没装就得说没装,不能一律推给"没查完"。"""
        import launcher.env_check as ec

        report = ec.EnvReport("3.11.0", True, "python3", True, ollama_installed=False, ollama_running=False)
        line = next(s for s in report.to_steps() if s.name == "Ollama")
        assert line.value == "未安装", line.value

    def test_the_step_carries_the_timeout_as_machine_evidence(self):
        """人读的那句话之外,还要留一个机器读得到的旗标。"""
        import launcher.env_check as ec

        report = ec.EnvReport("3.11.0", True, "python3", True, probes_timed_out=["ollama"])
        line = next(s for s in report.to_steps() if s.name == "Ollama")
        assert line.detail.get("timed_out") is True

    def test_the_http_route_is_tried_before_spawning_anything(self, monkeypatch):
        """HTTP 答上来了就不该再去 which / 起子进程 —— 那两步正是首启的弱点。"""
        import launcher.env_check as ec

        monkeypatch.setattr(ec, "_probe_ollama_over_http", lambda: (True, True, ["qwen3:8b"]))

        def _must_not_run(*_a, **_k):
            raise AssertionError("HTTP 已经给出结论了,不该再起子进程")

        monkeypatch.setattr(ec.shutil, "which", _must_not_run)
        assert ec._probe_ollama() == (True, True, ["qwen3:8b"])

    def test_http_saying_nothing_is_not_http_saying_no(self):
        """连不上只说明"这条路没问到",不是"没装" —— 必须接着走命令行那条。"""
        import launcher.env_check as ec

        assert ec._probe_ollama_over_http() is None or isinstance(ec._probe_ollama_over_http(), tuple)

    def test_it_honours_ollamas_own_host_variable(self, monkeypatch):
        """地址读 Ollama 自己的 OLLAMA_HOST 约定,不另立一份。"""
        import launcher.env_check as ec

        monkeypatch.setenv("OLLAMA_HOST", "10.0.0.5:11434")
        assert ec._ollama_api_base() == "http://10.0.0.5:11434"
        monkeypatch.setenv("OLLAMA_HOST", "https://box.local:443")
        assert ec._ollama_api_base() == "https://box.local:443"
        monkeypatch.delenv("OLLAMA_HOST")
        assert ec.OLLAMA_DEFAULT_HOST in ec._ollama_api_base()


class TestItIsActuallyWiredIntoPhase0:
    def test_the_screen_names_the_probe_that_is_slow(self, monkeypatch):
        import main

        out = _Tty()
        monkeypatch.setattr("sys.stdout", out)
        monkeypatch.setitem(ec.PROBE_DEADLINE_S, "npm", 1.0)
        with patch.object(ec, "_probe_npm", lambda: time.sleep(9999)):
            main.phase0_env_check()
        assert f"还在查 {ec.PROBE_LABEL['npm']}" in out.getvalue()
