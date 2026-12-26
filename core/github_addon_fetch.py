"""core/github_addon_fetch.py —— 把一个 GitHub 仓库拿下来、换上去、看它有没有新版

从 ``core/github_installer.py`` 拆出来的一件独立的事。安装器管"拿下来之后算什么、注册到哪";
这里管三件更底下的事:

* **拿下来**(:func:`fetch_repo`)—— git 浅克隆,不行再下 ZIP。返回 ``None`` 只有一个意思:
  **没拿到**。提交号问不出来但代码到手了,返回 ``"unknown"`` —— 这两件事从前共用一个 ``None``,
  安装器只好当成"无伤大雅",于是断网时装一个项目会得到一个空目录加一句"成功"。
* **换上去**(:class:`StagedCheckout`)—— 新的先放在旁边,查过了再和旧的对调;旧的留到新的确实能用
  为止。拿到一半断网、新版清单不合规、新版起不来,原来那份都还在。
* **看有没有新版**(:func:`newer_version`)—— 拿装的时候记下的提交号,和 GitHub 上那条分支现在的
  提交号比。只看不动;要不要更新由人定,更新就是把同一个地址再装一次。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("Galaxy.GitHubInstaller")

__all__ = [
    "GITHUB_API_BASE",
    "UNKNOWN_COMMIT",
    "StagedCheckout",
    "build_gh_headers",
    "fetch_repo",
    "get_token",
    "http_get",
    "newer_version",
    "remove_tree",
]

# GitHub archive download URL template (no git required)
_ARCHIVE_URL_TMPL = "https://api.github.com/repos/{owner}/{repo}/zipball/{ref}"
GITHUB_API_BASE = "https://api.github.com"

#: 代码到手了,但问不出它是哪个提交。
UNKNOWN_COMMIT = "unknown"

_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,200}$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def get_token() -> str:
    """登录过的 GitHub 令牌,没登录就用 GITHUB_TOKEN,都没有是空串。"""
    from core.oauth_connectors import token_for

    return token_for("github")


def http_get(url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, bytes]:
    """Minimal HTTP GET using urllib (no third-party deps)."""
    import urllib.request

    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.getcode(), resp.read()
    except Exception as exc:
        logger.debug("HTTP GET %s failed: %s", url, exc)
        raise


def build_gh_headers() -> Dict[str, str]:
    headers: Dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = get_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# ── 拿下来 ────────────────────────────────────────────────────────────────────


def _resolve_ref(owner: str, repo: str, ref: str) -> Optional[str]:
    """Resolve a ref/branch/tag to a commit SHA via GitHub API."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{ref}"
    try:
        status, body = http_get(url, build_gh_headers())
        if status == 200:
            return json.loads(body).get("sha") or None
    except Exception as exc:
        logger.debug("resolve_ref %s/%s@%s failed: %s", owner, repo, ref, exc)
    return None


def _download_and_extract(owner: str, repo: str, ref: str, dest: Path) -> Optional[str]:
    """下 ZIP 解到 *dest*。返回提交号;代码到手但问不出提交号时 ``"unknown"``;没拿到 ``None``。"""
    commit_sha = _resolve_ref(owner, repo, ref)

    archive_url = _ARCHIVE_URL_TMPL.format(owner=owner, repo=repo, ref=ref)
    logger.info("Downloading %s/%s@%s from %s", owner, repo, ref, archive_url)
    try:
        status, body = http_get(archive_url, build_gh_headers())
        if status not in (200, 302):
            logger.error("Download failed (status=%s)", status)
            return None
    except Exception as exc:
        logger.error("Download error: %s", exc)
        return None

    # GitHub 的 ZIP 里只有一个顶层目录 "{owner}-{repo}-{sha}/",拆开后把它改名成 dest。
    unpack = dest.with_name(dest.name + ".unpack")
    try:
        remove_tree(unpack)
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            zf.extractall(unpack)
        top = next(p for p in unpack.iterdir() if p.is_dir())
        remove_tree(dest)
        top.rename(dest)
    except Exception as exc:  # 空包里连顶层目录都没有时是 StopIteration,同样算没拿到
        logger.error("Extract error: %r", exc)
        return None
    finally:
        remove_tree(unpack)

    return commit_sha or UNKNOWN_COMMIT


def _git(*args: str, timeout: int) -> Optional[str]:
    """跑一条 git,返回标准输出;没装 git、没成都是 ``None``。

    仓库不存在时 GitHub 会让 git 去要用户名 —— 后端没有终端可答(会干等到超时),Windows 上还会弹登录窗,
    所以一律不许它问。
    """
    if shutil.which("git") is None:
        return None
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    token = get_token()
    if token:
        # 经环境变量给 git,不写进地址:地址会留在装好的项目的 .git/config 里(那是别人的代码能读到的地方),也会出现在进程列表里。
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env[f"GIT_CONFIG_KEY_{n}"] = "http.https://github.com/.extraHeader"
        env[f"GIT_CONFIG_VALUE_{n}"] = f"Authorization: Basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(n + 1)
    try:
        done = subprocess.run(
            ["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git %s error: %s", args[0], type(exc).__name__)
        return None
    if done.returncode != 0:
        logger.debug("git %s failed: %s", args[0], done.stderr)
        return None
    return done.stdout


def _remote(owner: str, repo: str) -> str:
    return f"https://github.com/{owner}/{repo}.git"


def _acceptable(owner: str, repo: str, ref: str) -> bool:
    """外部输入先过白名单:以 ``-`` 开头的值会被 git 当成选项(参数注入)。"""
    ok = all(_OWNER_REPO_RE.match(x or "") for x in (owner, repo)) and bool(_REF_RE.match(ref or ""))
    if not ok:
        logger.warning("git rejected: invalid owner/repo/ref %r/%r@%r", owner, repo, ref)
    return ok


def _latest_commit(owner: str, repo: str, ref: str) -> Optional[str]:
    """这条分支 / 标签现在指着哪个提交。先用 git 问(不占 API 每小时 60 次的额度),不行再问 API。"""
    if _acceptable(owner, repo, ref):
        # 带注释的标签自己也是个对象,``^{}`` 那条才是它指着的提交。
        names = ["HEAD"] if ref == "HEAD" else [f"refs/heads/{ref}", f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}"]
        out = _git("ls-remote", _remote(owner, repo), *names, timeout=20)
        found = dict(reversed(line.split("\t", 1)) for line in (out or "").splitlines() if "\t" in line)
        for name in names:
            if name in found:
                return found[name]
    return _resolve_ref(owner, repo, ref)


def _clone_shallow(owner: str, repo: str, ref: str, dest: Path) -> Optional[str]:
    """Shallow-clone the repo using git (if available). Returns the HEAD commit SHA, or ``None`` on failure."""
    if not _acceptable(owner, repo, ref):
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    # HEAD = 仓库自己的默认分支。它不是分支名,写成 --branch HEAD git 会说找不到。
    branch = [] if ref == "HEAD" else ["--branch", ref]
    if _git("clone", "--depth", "1", *branch, _remote(owner, repo), str(dest), timeout=120) is None:
        return None
    return (_git("-C", str(dest), "rev-parse", "HEAD", timeout=10) or "").strip() or None


def fetch_repo(owner: str, repo: str, ref: str, dest: Path) -> Optional[str]:
    """拿下来。成功返回提交号(问不出来时 ``"unknown"``),**没拿到返回 ``None``**。"""
    sha = _clone_shallow(owner, repo, ref, dest)
    if sha:
        return sha
    return _download_and_extract(owner, repo, ref, dest)


# ── 换上去 ────────────────────────────────────────────────────────────────────


def remove_tree(path: Path) -> None:
    """删一整个目录;不在就算了。

    Windows 上 ``.git`` 里的对象是只读的,``shutil.rmtree`` 会停在第一个上 —— 改成可写再删一次。
    """

    def _writable_then_again(func, target, _exc) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=_writable_then_again)


class StagedCheckout:
    """新的放旁边(``new``),和正在用的(``dest``)对调,旧的留到 :meth:`finish`。

    对调就是两次改名。中途被杀(断电、后端被结束)时 ``dest`` 不在而 ``old`` 在 ——
    下一次装同一个项目时先把它放回去。
    """

    def __init__(self, dest: Path) -> None:
        self.dest = dest
        self.new = dest.with_name(f".{dest.name}.new")
        self.old = dest.with_name(f".{dest.name}.old")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.old.exists() and not dest.exists():
            self.old.rename(dest)
        remove_tree(self.new)
        remove_tree(self.old)

    def swap(self) -> None:
        """把新的换上去。换不上(Windows 上旧目录还被占着)就抛 ``OSError``,旧的原样在位。"""
        if self.dest.exists():
            self.dest.rename(self.old)
        try:
            self.new.rename(self.dest)
        except OSError:
            if self.old.exists():
                self.old.rename(self.dest)
            raise

    def rollback(self) -> None:
        """新的不能用:扔掉,把旧的放回来。"""
        remove_tree(self.dest)
        self.old.rename(self.dest)

    def finish(self) -> None:
        """收尾:没换上去的新的、换下来的旧的都不要了。"""
        for leftover in (self.new, self.old):
            try:
                remove_tree(leftover)
            except OSError as exc:
                logger.warning("Could not remove %s: %s", leftover, exc)


# ── 看有没有新版 ──────────────────────────────────────────────────────────────


def newer_version(record: Dict[str, Any]) -> Dict[str, str]:
    """这一个项目在 GitHub 上有没有新版。只看,不动。

    ``state``:``available`` 有新版 · ``latest`` 已是最新 · ``pinned`` 装的时候就指定了某个提交,
    它不会有新版 · ``unknown`` 说不准(连不上 GitHub,或者装的时候没问到提交号)。
    ``unknown`` 不许并进 ``latest``:"没查到"说成"是最新的",人就再也不会去查了。
    """
    owner, repo, ref = (str(record.get(k) or "") for k in ("owner", "repo", "ref"))
    current = str(record.get("commit") or "")
    if _COMMIT_RE.match(ref) and current.lower().startswith(ref.lower()):
        return {"state": "pinned", "current": current, "latest": current}
    latest = _latest_commit(owner, repo, ref or "HEAD")
    if not latest:
        return {"state": "unknown", "current": current, "latest": "", "reason": "连不上 GitHub,或这条分支已经不在了"}
    if current in ("", UNKNOWN_COMMIT):
        return {"state": "unknown", "current": current, "latest": latest, "reason": "装的时候没问到它是哪个提交"}
    return {"state": "latest" if latest == current else "available", "current": current, "latest": latest}
