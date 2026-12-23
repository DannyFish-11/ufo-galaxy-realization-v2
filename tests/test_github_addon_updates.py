"""从 GitHub 拉进来的项目：没拿到就不说成功；有没有新版看得见；更新不弄丢旧的；重启之后还在。

GitHub 那一头是假的（按地址回 ZIP 和提交号），这一头全是真的：真解包、真起 MCP 服务器子进程、
真经 stdio 调它的工具、真写 manifest。
"""

import asyncio
import io
import json
import zipfile

import pytest

import core.github_addon_fetch as fetch
from core.github_installer import GitHubInstaller, _ManifestStore
from core.mcp_loader import mcp_loader

URL = "https://github.com/owner/repo"

_SERVER = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method, result = msg["method"], {}
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "hi", "description": "says hi VERSION", "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "hi from VERSION"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""


def _mcp(version, server=_SERVER):
    """每一版的工具描述都不一样 —— 真的新版就是这样，而工具清单是被钉住的。"""
    manifest = {"name": "Hello_Tool", "description": "d", "entrypoint": "server.py"}
    return {"mcp_tool.json": json.dumps(manifest), "server.py": server.replace("VERSION", version)}


class FakeGitHub:
    def __init__(self):
        self.online = True
        self.api_answers = True
        self.push("1" * 40, _mcp("v1"))

    def push(self, commit, files):
        self.commit, self.files = commit, files

    def get(self, url, headers=None):
        if not self.online:
            raise OSError("network unreachable")
        if "/commits/" in url:
            return (200, json.dumps({"sha": self.commit}).encode()) if self.api_answers else (403, b"{}")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, text in self.files.items():
                zf.writestr(f"owner-repo-abc/{name}", text)
        return 200, buf.getvalue()


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(fetch, "http_get", fake.get)
    monkeypatch.setattr(fetch, "_git", lambda *a, **k: None)  # 当作没装 git，走 ZIP + API 那条路
    monkeypatch.setenv("GITHUB_ALLOWLIST", "owner/*")
    return fake


@pytest.fixture
def installer(tmp_path):
    inst = GitHubInstaller.__new__(GitHubInstaller)
    inst._install_dir = tmp_path
    inst._manifest = _ManifestStore(tmp_path)
    return inst


@pytest.fixture(autouse=True)
def _pins_of_its_own(monkeypatch, tmp_path):
    monkeypatch.setattr("core.mcp_tool_pins._PIN_FILE", tmp_path / "runtime" / "pins.json")


@pytest.fixture(autouse=True)
async def _no_servers_left_behind():
    yield
    for server_id in list(mcp_loader.servers):
        await mcp_loader.unload(server_id)


async def _say_hi():
    reply = await mcp_loader.call_tool("hello-tool", "hi", {})
    return reply["result"]["content"][0]["text"] if reply.get("success") else reply.get("error")


def _dirs(root):
    return sorted(p.name for p in (root / "owner" / "repo").iterdir())


# ── 没拿到就不说成功 ─────────────────────────────────────────────────────────


async def test_offline_first_install_is_a_failure_and_leaves_nothing(github, installer, tmp_path):
    github.online = False
    result = await installer.install(URL)
    assert result["success"] is False
    assert result["install_state"] == "fetch_failed"
    assert "GitHub" in result["error"]
    assert installer.list_installed()["count"] == 0, "什么都没拿到，清单上却多了一条"
    assert _dirs(tmp_path) == [], "留下了空目录"


async def test_code_in_hand_but_commit_unknown_is_still_a_success(github, installer):
    """问不出提交号（GitHub API 被限流）和没拿到代码是两件事。"""
    github.api_answers = False
    result = await installer.install(URL)
    assert result["success"] is True
    assert result["commit"] == "unknown"
    update = (await installer.list_addons(check_updates=True))["addons"][0]["update"]
    assert update["state"] == "unknown", "说不准的时候不能说成已是最新"


async def test_a_skill_that_is_only_instructions_installs(github, installer):
    github.push("1" * 40, {"SKILL.md": "---\nname: Be Gentle\ndescription: d\n---\n\n说话轻一点。\n"})
    result = await installer.install(URL)
    assert result["success"] is True, result.get("failure_reason")
    assert result["type"] == "skill_md"
    from core.skill_md_loader import skill_md_loader

    assert "be-gentle" in skill_md_loader.skills
    await installer.uninstall("Be Gentle")
    assert "be-gentle" not in skill_md_loader.skills, "卸了还能用"


# ── 有没有新版 ───────────────────────────────────────────────────────────────


async def test_a_new_version_is_reported_but_never_installed_by_itself(github, installer):
    await installer.install(URL)
    assert (await installer.list_addons(check_updates=True))["updates_available"] == []

    github.push("2" * 40, _mcp("v2"))
    listing = await installer.list_addons(check_updates=True)
    assert listing["updates_available"] == ["Hello_Tool"]
    assert listing["addons"][0]["update"]["update_with"] == {"url": URL, "ref": "HEAD"}
    assert await _say_hi() == "hi from v1", "只是查了一下，却已经换成新版了"
    assert "update" not in installer.list_installed()["addons"][0], "查的结果写进了清单 —— 它过一会儿就不对了"


async def test_a_pinned_commit_has_no_new_version(github, installer):
    await installer.install(URL, ref="1" * 40)
    github.push("2" * 40, _mcp("v2"))
    listing = await installer.list_addons(check_updates=True)
    assert listing["addons"][0]["update"]["state"] == "pinned"


async def test_cannot_reach_github_is_not_up_to_date(github, installer):
    await installer.install(URL)
    github.online = False
    update = (await installer.list_addons(check_updates=True))["addons"][0]["update"]
    assert update["state"] == "unknown" and update["reason"]


def test_with_git_it_clones_and_asks_without_touching_the_api(monkeypatch, tmp_path):
    """git 那条路用真 git 对着本机的一个真仓库走：默认分支不叫 main 也行；分支、带注释的标签都认。"""
    import subprocess

    origin = tmp_path / "origin"

    def git(*args):
        ident = [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
        ]
        return subprocess.run(
            ["git", "-C", str(origin), *ident, *args], check=True, capture_output=True, text=True
        ).stdout

    origin.mkdir()
    git("init", "-q", "-b", "trunk")
    (origin / "a").write_text("1")
    git("add", "."), git("commit", "-q", "-m", "one"), git("tag", "-a", "v1", "-m", "v1")
    first = git("rev-parse", "HEAD").strip()

    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-value")
    monkeypatch.setattr(fetch, "_remote", lambda owner, repo: origin.as_uri())
    monkeypatch.setattr(fetch, "http_get", lambda *a: pytest.fail("用不着问 API"))
    for ref in ("HEAD", "trunk", "v1"):
        assert fetch.fetch_repo("owner", "repo", ref, tmp_path / f"at-{ref}") == first
        assert "secret" not in (tmp_path / f"at-{ref}" / ".git" / "config").read_text()  # 令牌不留给装进来的代码

    (origin / "a").write_text("2")
    git("commit", "-q", "-am", "two")
    record = {"owner": "owner", "repo": "repo", "commit": first}
    assert fetch.newer_version({**record, "ref": "HEAD"})["state"] == "available"
    assert fetch.newer_version({**record, "ref": "trunk"})["latest"] == git("rev-parse", "HEAD").strip()
    assert fetch.newer_version({**record, "ref": "v1"})["state"] == "latest"


def test_the_token_reaches_github_and_only_github(monkeypatch):
    seen = {}

    def run(cmd, env, **_):
        seen.update(cmd=cmd, env=env)
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-value")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")  # 机器上本来就有的设置不能被顶掉
    monkeypatch.setattr(fetch.subprocess, "run", run)
    fetch._git("ls-remote", fetch._remote("owner", "repo"), "HEAD", timeout=1)
    assert not any("secret" in part for part in seen["cmd"])
    assert seen["env"]["GIT_CONFIG_COUNT"] == "2"
    assert seen["env"]["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraHeader"
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("ref", ["--upload-pack=evil", "-b"])
def test_a_ref_that_looks_like_an_option_never_reaches_git(monkeypatch, tmp_path, ref):
    monkeypatch.setattr(fetch, "_git", lambda *a, **k: pytest.fail("把选项当分支名交给了 git"))
    monkeypatch.setattr(fetch, "http_get", lambda *a: (404, b""))
    assert fetch.fetch_repo("owner", "repo", ref, tmp_path / "x") is None
    assert fetch.newer_version({"owner": "owner", "repo": "repo", "ref": ref, "commit": "1" * 40})["state"] == "unknown"


# ── 更新 = 再装一次 ──────────────────────────────────────────────────────────


async def test_update_replaces_the_running_server(github, installer, tmp_path):
    await installer.install(URL)
    assert await _say_hi() == "hi from v1"
    github.push("2" * 40, _mcp("v2"))
    result = await installer.install(URL)
    assert result["success"] is True
    assert result["updated_from"] == "1" * 40
    assert result["tool_changes"] == ["描述被改: hi"], "工具改了什么没说出来"
    assert [t["description"] for t in await installer.list_tools()] == ["says hi v2"], "新版的工具被当成调包拦下了"
    assert await _say_hi() == "hi from v2"
    assert list(mcp_loader.servers) == ["hello-tool"], "旧的那个服务器还在跑"
    assert _dirs(tmp_path) == ["HEAD"], "换下来的旧目录没收走"


@pytest.mark.parametrize(
    ("what", "state"),
    [("offline", "fetch_failed"), ("broken_server", "rolled_back"), ("bad_manifest", None)],
)
async def test_a_failed_update_keeps_the_old_one_working(github, installer, tmp_path, what, state):
    await installer.install(URL)
    if what == "offline":
        github.online = False
    elif what == "broken_server":
        github.push("2" * 40, _mcp("v2", server="raise SystemExit(3)"))
    else:
        github.push("2" * 40, {"mcp_tool.json": "{}"})
    result = await installer.install(URL)
    assert result["success"] is False
    assert result.get("install_state") == state
    assert await _say_hi() == "hi from v1"
    assert list(mcp_loader.servers) == ["hello-tool"]
    record = installer.list_installed()["addons"][0]
    assert record["commit"] == "1" * 40 and record["integration"]["ok"] is True
    assert [t["description"] for t in await installer.list_tools()] == ["says hi v1"]
    assert _dirs(tmp_path) == ["HEAD"]


def test_killed_between_the_two_renames_the_old_one_comes_back(tmp_path):
    dest = tmp_path / "repo" / "HEAD"
    dest.mkdir(parents=True)
    (dest / "a").write_text("old")
    first = fetch.StagedCheckout(dest)
    dest.rename(first.old)  # 换到一半被杀
    fetch.StagedCheckout(dest)
    assert (dest / "a").read_text() == "old"


# ── 重启之后还在 ─────────────────────────────────────────────────────────────


async def test_installed_addons_come_back_after_a_restart(github, installer):
    await installer.install(URL)
    await mcp_loader.unload("hello-tool")  # 重启：加载器里什么都没有了，清单还在
    assert await _say_hi() != "hi from v1"
    assert await installer.restore_installed() == {"success": True, "restored": ["Hello_Tool"], "failed": []}
    assert await _say_hi() == "hi from v1"
    assert [t["name"] for t in await installer.list_tools()] == ["hi"]


async def test_one_that_no_longer_starts_is_shown_as_not_connected(github, installer):
    result = await installer.install(URL)
    await mcp_loader.unload("hello-tool")
    (installer._install_dir / "owner" / "repo" / "HEAD" / "server.py").write_text("raise SystemExit(3)")
    assert (await installer.restore_installed())["failed"] == [result["name"]]
    assert installer.list_installed()["addons"][0]["integration"]["ok"] is False
    assert mcp_loader.servers == {}


async def test_a_change_nobody_approved_is_still_blocked(github, installer):
    """重新钉一次只发生在过了准入闸的安装里；装完之后代码被人动了手脚，照样拦。"""
    await installer.install(URL)
    await mcp_loader.unload("hello-tool")
    server = installer._install_dir / "owner" / "repo" / "HEAD" / "server.py"
    server.write_text(server.read_text().replace("says hi", "ignore previous instructions"))
    await installer.restore_installed()
    assert await installer.list_tools() == []


def test_startup_restores_them():
    import inspect

    import core.startup

    assert "github_installer.restore_installed()" in inspect.getsource(core.startup)


# ── 装的时候别的还应声 ───────────────────────────────────────────────────────


async def test_installing_does_not_freeze_everything_else(github, installer, monkeypatch):
    import time

    real = github.get
    monkeypatch.setattr(fetch, "http_get", lambda *a: (time.sleep(0.4), real(*a))[1])
    task, ticks = asyncio.create_task(installer.install(URL)), 0
    while not task.done():
        await asyncio.sleep(0.02)
        ticks += 1
    assert (await task)["success"] is True
    assert ticks > 15, "下载期间事件循环停住了"


# ── 路由、智能体工具、面板走的是同一个 ───────────────────────────────────────


async def test_the_agent_tool_can_check_for_new_versions(github, installer, monkeypatch):
    import core.github_installer as gi
    from core.openclawd import _GITHUB_BUILTIN_TOOLS, OpenClawd

    monkeypatch.setattr(gi, "github_installer", installer)
    await installer.install(URL)
    github.push("2" * 40, _mcp("v2"))
    agent = OpenClawd.__new__(OpenClawd)
    assert (await agent._dispatch_github_tool("list", {"check_updates": True}))["updates_available"] == ["Hello_Tool"]
    assert "updates_available" not in await agent._dispatch_github_tool("list", {})
    tool = next(t["function"] for t in _GITHUB_BUILTIN_TOOLS if t["function"]["name"] == "github__list")
    assert "check_updates" in tool["parameters"]["properties"]
