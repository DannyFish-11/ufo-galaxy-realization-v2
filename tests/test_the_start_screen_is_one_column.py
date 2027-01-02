"""启动画面:好了的都是 ✓,记号排成一列,一项一行,说得短;完整的在 logs/startup.txt。

所有者:「已经 ok 了,但是前面没有对勾,用了蓝色的点或者其他点,跟其他的就不对齐……右边这些解释有点冗杂,
既把上面全部搞清楚,又能把完整信息传达出来」。
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from core.ascii_art import display_width
from core.console_log import ConsoleGate
from launcher import services, ui
from launcher.record import StartupRecord


@pytest.fixture(autouse=True)
def _a_record_of_its_own(monkeypatch):
    monkeypatch.setattr(ui, "_record", StartupRecord(version="t"))


def test_every_state_has_its_mark_in_the_same_column(capsys):
    for status in ("ok", "doing", "warn", "error"):
        ui.step("语音", status, "一句话" * 40, hint="长长的说明")
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [line[2] for line in lines] == ["✓", "◐", "⚠", "✗"]
    assert all(display_width(line) <= 80 for line in lines), lines


def test_what_is_cut_on_screen_is_whole_in_the_file(capsys, tmp_path):
    said = "这一句话很长," * 12
    ui.step("消息总线", "ok", said, hint="要这样修", more="第一条\n第二条")
    ui.note("基础设施", "info", "用不到")
    assert "基础设施" not in capsys.readouterr().out
    told = open(ui.render_explained(root=str(tmp_path)), encoding="utf-8").read()
    for part in (said, "要这样修", "第一条", "第二条", "基础设施"):
        assert part in told


def _record(level, text):
    return logging.LogRecord("x", level, __file__, 1, text, None, None)


def test_errors_wait_until_the_list_is_done(monkeypatch):
    monkeypatch.delenv("GALAXY_VERBOSE", raising=False)
    gate = ConsoleGate()
    ConsoleGate.hold()
    try:
        assert gate.filter(_record(logging.ERROR, "坏了")) is False
    finally:
        held = ConsoleGate.release()
    assert held == ["坏了"]
    assert gate.filter(_record(logging.ERROR, "又坏了")) is True, "启动完了照旧上屏"


def test_errors_are_not_swallowed_when_it_never_gets_to_the_card(monkeypatch, capsys):
    monkeypatch.delenv("GALAXY_VERBOSE", raising=False)
    ConsoleGate.hold()
    ConsoleGate().filter(_record(logging.ERROR, "坏了"))
    ConsoleGate._left_over()
    assert "坏了" in capsys.readouterr().err


def _voice(result, **attrs):
    async def run():
        async def started():
            if isinstance(result, Exception):
                raise result
            return result

        done = asyncio.create_task(started())
        await asyncio.wait([done])
        one = services.GalaxyUnified.__new__(services.GalaxyUnified)
        for name, value in attrs.items():
            setattr(one, name, value)
        return one._voice_line(done)

    return asyncio.run(run())


def test_the_voice_row_is_honest(monkeypatch):
    monkeypatch.delenv("GALAXY_VOICE", raising=False)
    monkeypatch.setattr("launcher.later.installing", lambda: False)
    assert _voice(True)[1] == "ok"
    assert _voice(False, _voice_retry_task=object())[1] == "doing"
    said, status, _, todo = _voice(False, _voice_input_disabled_reason="没有麦克风")
    assert status == "warn" and "没有麦克风" in todo
    assert "炸了" in _voice(RuntimeError("炸了"))[3]


def test_a_gateway_that_stops_by_itself_does_not_leave_a_dead_backend(monkeypatch):
    """接口没了而进程还在:窗口、手机全连不上,看着就是卡死,也没有人来拉它。"""

    async def run():
        async def over():
            return None

        one = services.GalaxyUnified.__new__(services.GalaxyUnified)
        one.web_ui = type("W", (), {"_serve_task": asyncio.create_task(over())})()
        nap = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda _s: nap(0))
        await asyncio.wait_for(one.watch_processes(), 5)

    with pytest.raises(RuntimeError, match="接口服务"):
        asyncio.run(run())


def test_what_is_still_being_installed_is_not_called_broken(monkeypatch):
    """真 Windows 第一次启动:后台正装着的包被说成「✗ 依赖用不了 … 重装一遍」。"""
    import main
    from launcher import deps, later, ui

    said = []
    monkeypatch.setattr(ui, "step", lambda name, status="ok", *a, **k: said.append((name, status, *a)))
    monkeypatch.setattr(later, "installing", lambda: True)
    monkeypatch.setattr(later, "_before", ["edge-tts>=6.1", "sherpa-onnx>=1.10"])
    monkeypatch.setattr(main, "_settle_ollama_presence", lambda _env: False)
    monkeypatch.setattr(deps, "probe_missing", lambda modules: {n: "坏了" for n in modules.values() if n in gone})

    gone = ["edge-tts", "sherpa-onnx"]
    assert main.phase2_ensure_deps({"env_exists": True}) is True
    assert not [row for row in said if row[1] == "error"]
    assert ("依赖", "doing") in [row[:2] for row in said]

    gone = ["edge-tts", "cryptography"]  # 这个装了却坏着,要说
    assert main.phase2_ensure_deps({"env_exists": True}) is False
    assert [row[2] for row in said if row[1] == "error"] == ["cryptography"]


def test_a_speedup_that_does_not_load_is_not_an_error(monkeypatch):
    """真 Windows:winloop 加载不了,画面报「✗ 依赖用不了」。它只管提速,系统自带的已经顶上了。"""
    import main
    from launcher import deps, ui

    said = []
    monkeypatch.setattr(ui, "step", lambda name, status="ok", *a, **k: said.append((name, status, k.get("more"))))
    monkeypatch.setattr(main, "_settle_ollama_presence", lambda _env: False)
    monkeypatch.setattr(deps.os, "name", "nt")
    monkeypatch.setattr(
        deps, "probe_missing", lambda modules: {n: "DLL load failed" for n in modules.values() if n == "winloop"}
    )
    assert main.phase2_ensure_deps({"env_exists": True}) is True
    assert ("winloop 用不了", "info", "DLL load failed") in said
    assert not [row for row in said if row[1] == "error"]


def test_install_really_replaces_what_is_installed_but_unusable(monkeypatch):
    """画面叫人 ``python main.py install``,它却只看装没装过就说「齐了」—— 照做没有任何用。"""
    import main
    from launcher import deps

    broken, asked = {"winloop": "DLL load failed"}, []
    monkeypatch.setattr(deps, "missing_requirements", lambda: [])
    monkeypatch.setattr(deps, "probe_missing", lambda modules: dict(broken))
    monkeypatch.setattr(deps, "_run_pip", lambda cmd, **how: (asked.append(cmd), broken.clear(), (0, ""))[-1])
    assert main._run_install_command() == 0
    assert "--force-reinstall" in asked[0] and "winloop" in asked[0][-1]

    broken["winloop"], broken["cryptography"] = "被系统拦了", "坏了"
    monkeypatch.setattr(deps, "_run_pip", lambda cmd, **how: (1, "ERROR"))
    assert main._run_install_command() != 0  # 修不好的照实说,不说「齐了」
    del broken["cryptography"]
    assert main._run_install_command() == 0


def test_every_package_the_check_imports_is_known_to_the_installer(monkeypatch):
    """两份名单写法不一样(huggingface-hub / huggingface_hub)也要认成同一个。"""
    from launcher import deps, later

    lines = [line.split("#")[0].strip() for line in deps.REQUIREMENTS.read_text(encoding="utf-8").splitlines()]
    monkeypatch.setattr(later, "installing", lambda: True)
    monkeypatch.setattr(later, "_before", [line for line in lines if line])
    names = [*deps.platform_core_modules().values(), *deps.VOICE_MODULES.values(), "winloop", "PyAudioWPatch"]
    assert [name for name in names if not later.on_its_way(name)] == []
