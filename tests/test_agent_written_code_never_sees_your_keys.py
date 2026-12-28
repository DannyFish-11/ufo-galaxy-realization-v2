"""智能体写的代码和命令跑起来时,环境里没有你的密钥;别的变量照旧。真的起子进程看。"""

import asyncio
import importlib
import json
import sys

import pytest

LOOK = "import os,json;print(json.dumps(sorted(k for k in os.environ if k.startswith('PROBE_') or k == 'ANTHROPIC_API_KEY')))"
SECRETS = {
    "ANTHROPIC_API_KEY": "k",
    "PROBE_API_KEY": "k",
    "PROBE_TOKEN": "k",
    "PROBE_PASSWORD": "k",
    "PROBE_CLIENT_SECRET": "k",
}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    for k, v in {**SECRETS, "PROBE_REGION": "cn"}.items():
        monkeypatch.setenv(k, v)


def test_the_sandbox():
    sandbox = importlib.import_module("nodes.Node_09_Sandbox.main")
    env = sandbox._run_env()
    assert not SECRETS.keys() & env.keys() and env["PROBE_REGION"] == "cn" and "PATH" in env


def test_the_built_in_executor():
    from core.safe_executor import SafeExecutor

    out = asyncio.run(SafeExecutor()._run_subprocess([sys.executable, "-c", LOOK], 30, "", "python"))
    assert json.loads(out.stdout) == ["PROBE_REGION"]


def test_the_shell_unless_it_is_handed_over_on_purpose():
    shell = importlib.import_module("nodes.Node_122_Shell.main")
    run = shell.shell_service.execute

    def seen(**more):
        out = asyncio.run(run(shell.ExecuteRequest(command=sys.executable, args=["-c", LOOK], **more)))
        return json.loads(out["stdout"])

    assert seen() == ["PROBE_REGION"]
    assert seen(env={"PROBE_API_KEY": "x"}) == ["PROBE_API_KEY", "PROBE_REGION"]


def test_asking_the_shell_for_the_environment():
    shell = importlib.import_module("nodes.Node_122_Shell.main").shell_service
    assert not SECRETS.keys() & shell.get_env()["environment"].keys()
    one = shell.get_env("PROBE_API_KEY")
    assert one["exists"] is True and "value" not in one
    assert shell.get_env("PROBE_REGION")["value"] == "cn"


def test_the_checks_it_runs_on_its_own_changes(tmp_path):
    from core.config_schema import env_without_secrets
    from core.engineering_verification import isolated_env

    env = isolated_env(tmp_path / "home", env_without_secrets())
    assert not SECRETS.keys() & env.keys() and env["PROBE_REGION"] == "cn"
