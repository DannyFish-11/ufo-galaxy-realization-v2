"""跑代码的两条路(09 号沙箱、内置执行器)真能拿来算数据。

真跑查出来的:沙箱只给 256 MB 地址空间,pandas 和 node 光启动就不够;用的是系统里的 python3,不是智能体自己那份
(库都装在自己那份里,Windows 上也没有这个命令);代码里出现 ``.format(`` / ``re.compile(`` 就被当成危险命令拦下。
"""

from __future__ import annotations

import asyncio
import shutil
import sys

import pytest

import nodes.Node_09_Sandbox.main as sandbox
from core.safe_executor import SafeExecutor, check_code_safety


def _node(code, language="python"):
    return asyncio.run(sandbox.execute_code(sandbox.ExecuteRequest(code=code, language=language)))


def _builtin(code):
    out = asyncio.run(SafeExecutor()._execute_builtin(code, "python", 30, 0, ""))
    return {"success": out.success, "stdout": out.stdout, "stderr": out.stderr}


@pytest.mark.parametrize("run", [_node, _builtin])
def test_a_small_table_is_really_computed(run, tmp_path):
    pytest.importorskip("pandas")
    table = tmp_path / "表.csv"
    table.write_text("组,值\n甲,1\n甲,3\n乙,10\n", encoding="utf-8")
    code = f"""
import re
import pandas as pd
t = pd.read_csv({str(table)!r})
note = '''两行
文字'''
assert note == "两行" + chr(10) + "文字", "多行文字不能被改动"
print("平均 {{:.1f}}".format(t.groupby("组")["值"].mean()["甲"]), re.compile("甲").pattern)
"""
    out = run(code)
    assert out["success"], out
    assert out["stdout"].strip() == "平均 2.0 甲"


@pytest.mark.parametrize("run", [_node, _builtin])
def test_it_is_the_agents_own_python(run):
    assert run("import sys; print(sys.executable)")["stdout"].strip() == sys.executable


@pytest.mark.skipif(shutil.which("node") is None, reason="这台没装 node")
def test_javascript_fits_in_the_limit():
    assert _node("console.log(1 + 1)", "javascript")["stdout"].strip() == "2"


def test_a_runaway_program_is_still_stopped_by_the_limit():
    if not sandbox._RESOURCE_AVAILABLE:
        pytest.skip("Windows 没有这个限制")
    assert not _node("x = bytearray(6 * 1024 ** 3)")["success"]


def test_ordinary_words_pass_and_dangerous_commands_do_not():
    for code in ('"{:.2f}".format(1)', "crosshair = True", 'df["format"]'):
        assert sandbox.check_code_safety(code)[0], code
    for code in (
        "format c:",
        "format.com D:",
        'run(["format", "c:"])',
        "ssh root@host",
        "rm -rf /",
        "mkfs.ext4 /dev/sda",
    ):
        assert not sandbox.check_code_safety(code)[0], code
    assert check_code_safety("re.compile('a')") is None
    assert check_code_safety("compile('a', 'b', 'exec')") and check_code_safety("x.recompile('a')")
    assert check_code_safety("format c:", "bash") and check_code_safety("rm -rf /", "bash")
    assert check_code_safety("date +'%F' # format", "bash") is None


# ── 05 号账号节点:没有人人都知道的默认密码 ────────────────────────────────────


def test_no_built_in_admin_password(tmp_path, monkeypatch):
    import nodes.Node_05_Auth.main as auth

    monkeypatch.setenv("AUTH_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.delenv("AUTH_ADMIN_PASSWORD", raising=False)
    fresh = auth.AuthManager()
    assert fresh.authenticate("admin", "admin123") is None

    fresh.create_user("admin", "admin123", role="admin", permissions=["*"])  # 旧版留下的
    assert auth.AuthManager().authenticate("admin", "admin123") is None

    monkeypatch.setenv("AUTH_ADMIN_PASSWORD", "我自己定的")
    again = auth.AuthManager()
    assert again.authenticate("admin", "admin123") is None
    assert again.authenticate("admin", "我自己定的") is not None

    monkeypatch.delenv("AUTH_ADMIN_PASSWORD")
    assert auth.AuthManager().authenticate("admin", "我自己定的") is not None, "改过的密码不受影响"
