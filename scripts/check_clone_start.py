"""像用户那样从头走一遍:克隆 → 双击启动 → 能用 → 其余的在后台装好、自己接上 → 再点一次 → 停。CI 在 Windows 和 Linux 上跑(clone-start.yml)。

    python scripts/check_clone_start.py <要克隆到哪个空目录>

只用标准库,不碰当前这份仓库:克隆一份出来,在那份里跑 start.bat / start.sh。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
URL = "http://127.0.0.1:9000"
TOKEN = "written-by-hand-in-the-env-file"

_LIST = """
import json, os, sys, psutil
home, found = sys.argv[1].lower(), {}
for p in psutil.process_iter(["pid", "name", "cmdline"]):
    try:
        said = " ".join(p.info["cmdline"] or [])
        if p.pid == os.getpid() or "check_clone_start" in said:
            continue
        if home in said.lower() or home in (p.cwd() or "").lower():
            found[p.pid] = p.info["name"] + "  " + said[:160]
    except (psutil.Error, OSError):
        pass
print(json.dumps(found))
"""


def say(text: str) -> None:
    print(text, flush=True)


def get(path: str, token: str = "") -> int:
    request = urllib.request.Request(URL + path, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return 0


def shown(out: Path) -> str:
    return out.read_text(encoding="utf-8", errors="replace") if out.exists() else ""


def not_installed(clone: Path) -> list:
    """还缺的依赖。装不了的(记在 galaxy-not-installed.txt 里)也算缺。"""
    look = "import json; from launcher import deps; print(json.dumps(deps.missing_requirements()))"
    done = subprocess.run([str(python_of(clone)), "-c", look], cwd=clone, capture_output=True, text=True)
    return json.loads(done.stdout)


def python_of(clone: Path) -> Path:
    return clone / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")


def script(clone: Path, name: str) -> list:
    return ["cmd", "/d", "/c", str(clone / f"{name}.bat")] if WINDOWS else ["bash", str(clone / f"{name}.sh")]


def still_running(clone: Path) -> dict:
    done = subprocess.run(
        [str(python_of(clone)), "-c", _LIST, str(clone)], capture_output=True, text=True, encoding="utf-8"
    )
    return json.loads(done.stdout)


def crooked(screen: str) -> list:
    """启动画面上不整齐的行:记号不在第三格、不是那四个之一、太宽,或者日志插进来了。"""
    bad = []
    for line in re.sub(r"\x1b\[[0-9;]*m", "", screen).splitlines():
        wide = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line)
        if re.search(r"\| (ERROR|WARNING) +\|", line) or (re.match(r" {0,6}[●○•◆⏱⬇ℹ✔✅❌]", line)):
            bad.append(line)
        elif re.match(r" *[✓◐⚠✗] ", line) and not (re.match(r"  [✓◐⚠✗] \S", line) and wide <= 80):
            bad.append(line)
    return bad


def leave_it_running(minutes: float) -> None:
    """放着,同时把没有参数的查询接口一遍遍地问:会不会自己崩。崩了外面那个进程会在屏幕上说。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(
        urllib.request.Request(URL + "/openapi.json", headers={"Authorization": f"Bearer {TOKEN}"})
    ) as got:
        paths = json.load(got)["paths"]
    ask = [path for path, how in paths.items() if "get" in how and "{" not in path and "stream" not in path]
    until, answered = time.monotonic() + minutes * 60, 0
    while time.monotonic() < until:
        for path in ask:
            answered += get(path, TOKEN) != 0
            time.sleep(0.05)
    say(f"放了 {minutes:g} 分钟,{len(ask)} 个接口一共答了 {answered} 次")


def walk(clone: Path, out: Path, minutes: float = 1) -> list:
    """走一遍,返回不对的地方。"""
    wrong = []
    subprocess.run(["git", "clone", "-q", "--depth", "1", HERE.as_uri(), str(clone)], check=True)
    # 手写进 .env 的要认:先写好再启动(.env 在依赖装好之前是读不了的)
    env_file = (clone / ".env.example").read_text(encoding="utf-8")
    (clone / ".env").write_text(f"{env_file}\nGALAXY_API_TOKEN={TOKEN}\n", encoding="utf-8")

    started = time.monotonic()
    with open(out, "wb") as log:
        running = subprocess.Popen(
            script(clone, "start"), cwd=clone.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log
        )
    banner = 0.0
    while get("/health") != 200:
        if running.poll() is not None or time.monotonic() - started > 900:
            return [f"没起来(退出码 {running.poll()})"]
        if not banner and "v2." in shown(out):
            banner = time.monotonic() - started
            if "装" in shown(out):
                wrong.append("横幅不是最先出来的")
        time.sleep(0.2)
    say(f"横幅:{banner:.1f} 秒后出来;第一次:{time.monotonic() - started:.0f} 秒后能用")
    if not 0 < banner < 10:
        wrong.append("横幅没有一开就出来")

    while "装好了,接上" not in shown(out) and time.monotonic() - started < 1800 and running.poll() is None:
        time.sleep(1)
    say(f"其余的:{time.monotonic() - started:.0f} 秒后装好")
    while get("/health") == 200 and time.monotonic() - started < 1800:  # 正在停旧的
        time.sleep(0.2)
    off = time.monotonic()
    while get("/health") != 200 and time.monotonic() - off < 120:
        time.sleep(0.2)
    say(f"接上用了 {time.monotonic() - off:.0f} 秒")
    time.sleep(30)  # 窗口和后台那些还在起
    if not_installed(clone):
        wrong.append(f"没装齐: {not_installed(clone)}")
    leave_it_running(minutes)
    if "意外退出" in shown(out) or get("/health") != 200:
        wrong.append("放着的时候崩了")
    seen = still_running(clone)
    say("在跑的:\n  " + "\n  ".join(f"{pid} {what}" for pid, what in seen.items()))
    if not any("electron" in what.lower() for what in seen.values()):
        wrong.append("桌面窗口没开")
    if get("/api/v1/pair/card", TOKEN) != 200:
        wrong.append(f".env 里写的令牌不认({get('/api/v1/pair/card', TOKEN)})")
    if get("/api/v1/pair/card") != 401:
        wrong.append("没带令牌也进得去")

    again = subprocess.run(script(clone, "start"), cwd=clone.parent, stdin=subprocess.DEVNULL, timeout=120)
    if again.returncode != 0 or get("/health") != 200:
        wrong.append(f"再点一次不对(退出码 {again.returncode})")

    stopped = subprocess.run(script(clone, "stop"), cwd=clone.parent, stdin=subprocess.DEVNULL, timeout=180)
    time.sleep(3)
    left = still_running(clone)
    if stopped.returncode != 0 or left:
        wrong.append(f"没停干净(退出码 {stopped.returncode}): {left}")

    started = time.monotonic()
    with open(out, "ab") as log:
        subprocess.Popen(script(clone, "start"), cwd=clone.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    while get("/health") != 200 and time.monotonic() - started < 120:
        time.sleep(0.5)
    took = time.monotonic() - started
    say(f"第二次:{took:.0f} 秒后能用")
    if took >= 120:
        wrong.append("停掉以后再启动,两分钟还没好")
    subprocess.run(script(clone, "stop"), cwd=clone.parent, stdin=subprocess.DEVNULL, timeout=180)
    return wrong


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    clone = Path(sys.argv[1]).resolve()
    clone.parent.mkdir(parents=True, exist_ok=True)
    out = clone.parent / "start-output.txt"
    wrong = walk(clone, out, *map(float, sys.argv[2:3]))
    wrong += [f"启动画面不齐: {line}" for line in crooked(shown(out))]
    # 还在后台装的不是坏的;新电脑上唯一真缺的是模型
    wrong += [f"说成坏了: {line.strip()}" for line in shown(out).splitlines() if "✗ " in line and "AI 大脑" not in line]
    if not (clone / "logs" / "startup.txt").exists():
        wrong.append("没写 logs/startup.txt")
    say("―― 启动时屏幕上的 ――\n" + shown(out)[-12000:])
    log = clone / "logs" / "lumiv.log"
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        say("―― 日志里的错误 ――\n" + "\n".join([line[:300] for line in lines if "ERROR" in line][:40]))
    log = clone / "logs" / "crashes" / "backend.log"
    if log.exists():
        say("―― 崩的时候 ――\n" + log.read_text(encoding="utf-8", errors="replace")[-8000:])
    log = clone / "logs" / "install.log"
    if wrong and log.exists():
        say("―― 安装日志的最后 ――\n" + log.read_text(encoding="utf-8", errors="replace")[-4000:])
    say("\n".join(f"✗ {what}" for what in wrong) or "✓ 从克隆到停,都对")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
