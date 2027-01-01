"""像用户那样从头走一遍:克隆 → 双击启动 → 能用 → 再点一次 → 停。CI 在 Windows 和 Linux 上跑(clone-start.yml)。

    python scripts/check_clone_start.py <要克隆到哪个空目录>

只用标准库,不碰当前这份仓库:克隆一份出来,在那份里跑 start.bat / start.sh。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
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


def script(clone: Path, name: str) -> list:
    return ["cmd", "/d", "/c", str(clone / f"{name}.bat")] if WINDOWS else ["bash", str(clone / f"{name}.sh")]


def still_running(clone: Path) -> dict:
    python = clone / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
    done = subprocess.run([str(python), "-c", _LIST, str(clone)], capture_output=True, text=True, encoding="utf-8")
    return json.loads(done.stdout)


def walk(clone: Path, out: Path) -> list:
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
    while get("/health") != 200:
        if running.poll() is not None or time.monotonic() - started > 1800:
            return [f"没起来(退出码 {running.poll()})"]
        time.sleep(1)
    say(f"第一次:{time.monotonic() - started:.0f} 秒后能用")

    time.sleep(45)  # 窗口和后台那些还在起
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
    wrong = walk(clone, out)
    shown = out.read_text(encoding="utf-8", errors="replace") if out.exists() else ""
    say("―― 启动时屏幕上的 ――\n" + shown[-12000:])
    log = clone / "logs" / "lumiv.log"
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        say("―― 日志里的错误 ――\n" + "\n".join([line[:300] for line in lines if "ERROR" in line][:40]))
    if "No module named" in shown:
        wrong.append("启动时有依赖没装上")
    say("\n".join(f"✗ {what}" for what in wrong) or "✓ 从克隆到停,都对")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
