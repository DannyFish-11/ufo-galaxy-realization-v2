#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/setup_omni_talk.py — 把 MiniCPM-o 5.5 的本机实时对话准备好,并测这台机器跟不跟得上

5.5 是 35B 的混合专家模型:大部分权重(专家)放内存,显卡只放其余的,所以 8 GB 显存 + 64 GB 内存有机会跑。
「有机会」不等于「跟得上」:它一秒算一份,算一份超过一秒就会越说越落后。所以最后一步是真跑一场,跟得上才启用。
它还能说着话自己把事交给智能体(更吃力一些):先量这一种,跟不上、或者不会交,再量只听、看、说的。

用法(什么都不加 = 看看还缺什么):

    python scripts/setup_omni_talk.py --all        # 编引擎、下权重、测速,跟得上就把 B 档换成它
    python scripts/setup_omni_talk.py --build      # 只编引擎(源码固定在核对过的那一版)
    python scripts/setup_omni_talk.py --download   # 只下权重(二十多 GB,断了重跑会接着下)
    python scripts/setup_omni_talk.py --test       # 只测速(测之前先把 Galaxy 关掉,别抢显卡)

测出来跟不上:什么都不改,B 档照旧用 MiniCPM-o 4.5。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import omni_engine  # noqa: E402
from core.voice_omni_talk import TOO_FAR_BEHIND, UNIT_S, AgentTalkAdapter, OmniTalkAdapter  # noqa: E402

#: 权重 + 编译要留的地方(GB)。
NEED_DISK_GB = 40
#: 专家放内存:模型二十多 GB,系统和别的程序也要用。
NEED_RAM_GB = 32
#: 给画面、窗口滚动和桌面留的显存(MB)。
SPARE_VRAM_MB = 1200
#: 测多久(秒)。前面几秒是让它开口。
TALK_S = 45

ASK = "你好,请你给我讲一个长一点的故事,慢慢讲,讲满一分钟,中间不要停下来问我。"
#: 前一件该它自己做(打开一个程序),后一件该交给智能体(要上网查)。看它分不分得清。
ASK_TO_DO = "帮我打开记事本,再查一下明天的天气。另外,"
RULES = "你是一个语音助手,说中文。对方让你讲故事时就一直讲下去,不要停。"


def say(mark: str, text: str) -> None:
    print(f"  {mark} {text}", flush=True)


def gpu() -> Optional[Dict[str, Any]]:
    """显存最大的那块英伟达显卡;没有就是 None。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    cards = [[x.strip() for x in line.split(",")] for line in out.splitlines() if line.count(",") == 2]
    found = [{"name": n, "total": int(t), "free": int(f)} for n, t, f in cards if t.isdigit() and f.isdigit()]
    return max(found, key=lambda c: c["total"]) if found else None


# ── 看看还缺什么 ──────────────────────────────────────────────────────────────


def check() -> None:
    import psutil

    card, ram = gpu(), psutil.virtual_memory().total / 1024**3
    near = omni_engine.home()
    while not near.exists():
        near = near.parent
    disk = shutil.disk_usage(near).free / 1024**3
    say("✓" if card else "✗", f"显卡:{card['name']},{card['total']} MB" if card else "没看到英伟达显卡")
    say("✓" if ram >= NEED_RAM_GB else "✗", f"内存:{ram:.0f} GB(要 {NEED_RAM_GB} GB 以上)")
    if not omni_engine.installed():
        say("✓" if disk >= NEED_DISK_GB else "✗", f"空闲磁盘:{disk:.0f} GB(要 {NEED_DISK_GB} GB)")
    engine, missing, last = omni_engine.binary(), omni_engine.missing_weights(), omni_engine.measured()
    say("✓" if engine else "✗", f"引擎:{engine}" if engine else "引擎:还没编(--build)")
    say("✗" if missing else "✓", f"权重:还差 {len(missing)} 个文件(--download)" if missing else "权重:齐了")
    say("✓" if last.get("keeps_up") else "✗", f"测速:{last.get('words') or '还没测(--test)'}")


# ── 编引擎 ────────────────────────────────────────────────────────────────────


def build() -> bool:
    """从官方源码编。Windows 没有现成的安装包,显卡加速(CUDA)也要在本机编。"""
    lacking = [name for name in ("git", "cmake", "nvcc") if not shutil.which(name)]
    if lacking:
        say("✗", f"还缺:{'、'.join(lacking)}。装好之后开一个新的终端再来:")
        say(" ", "git    https://git-scm.com")
        say(" ", "cmake  https://cmake.org/download(Windows 上还要 Visual Studio 生成工具,勾「使用 C++ 的桌面开发」)")
        say(" ", "nvcc   https://developer.nvidia.com/cuda-downloads(在 Visual Studio 之后装)")
        return False
    src = omni_engine.home()
    src.mkdir(parents=True, exist_ok=True)
    steps: List[List[str]] = []
    if not (src / ".git").exists():
        steps.append(["git", "init", "-q", str(src)])
    steps += [
        ["git", "-C", str(src), "fetch", "-q", "--depth", "1", omni_engine.SOURCE, omni_engine.SOURCE_COMMIT],
        ["git", "-C", str(src), "checkout", "-q", "-f", "FETCH_HEAD"],
        ["cmake", "-S", str(src), "-B", str(src / "build"), "-DCMAKE_BUILD_TYPE=Release", "-DGGML_CUDA=ON"]
        + ["-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_UI=OFF", "-DLLAMA_OPENSSL=OFF"],
        ["cmake", "--build", str(src / "build"), "--config", "Release", "--target", "llama-omni-server", "-j"],
    ]
    for argv in steps:
        say("…", " ".join(argv))
        if subprocess.call(argv) != 0:
            say("✗", "这一步没成,原因在上面")
            return False
    say("✓" if omni_engine.binary() else "✗", f"引擎:{omni_engine.binary() or '编完了却没找到 llama-omni-server'}")
    return bool(omni_engine.binary())


# ── 下权重 ────────────────────────────────────────────────────────────────────


def download() -> bool:
    from huggingface_hub import hf_hub_download

    for name in omni_engine.missing_weights():
        say("…", f"{omni_engine.REPO} / {name}")
        try:
            hf_hub_download(repo_id=omni_engine.REPO, filename=name, local_dir=str(omni_engine.weights_dir()))
        except Exception as exc:  # noqa: BLE001 — 网断了、没这个文件、盘满了:都要说清楚是哪个文件
            say("✗", f"{name} 没下来:{exc}")
            say(" ", "连不上 huggingface.co 就先设 HF_ENDPOINT=https://hf-mirror.com 再来;已经下好的不会重下")
            return False
    say("✓", "权重齐了")
    return True


# ── 测速 ──────────────────────────────────────────────────────────────────────


async def _question(text: str) -> Any:
    """要它做的那句话,16 kHz 浮点。本机合成不出来就是空的:只靠说明让它开口。"""
    import numpy as np

    from core.modality_bridge import _decode_audio_to_pcm
    from core.speech_output import synthesize_to_file

    path = await synthesize_to_file(text)
    if not path:
        return np.zeros(0, "f4")
    try:
        pcm = _decode_audio_to_pcm(Path(path).read_bytes(), rate=16000)
    finally:
        os.remove(path)
    return np.zeros(0, "f4") if pcm is None else np.asarray(pcm, dtype="f4")


def _picture() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.effect_mandelbrot((1024, 576), (-2.0, -1.2, 0.8, 1.2), 60).convert("RGB").save(out, "JPEG", quality=70)
    return out.getvalue()


async def talk(url: str, question: Any, tool_tokens: int = 0, seconds: int = TALK_S) -> Dict[str, Any]:
    """真按一秒一份跑一场:先问一句,之后一直安静地听;每三秒换一张画面。返回量到的数。

    ``tool_tokens``:量自己会交事的那种,给它智能体的那几个工具和「自己动手」那一个,看它交不交、分不分得清。
    """
    import numpy as np
    import websockets

    from core.voice_duplex_adapters import DuplexEventType
    from core.voice_call_agent import CALL_TOOLS, SCREEN_TOOL, call_instructions
    from core.voice_duplex_session import DuplexSessionConfig

    adapter = AgentTalkAdapter(tool_tokens) if tool_tokens else OmniTalkAdapter()
    cfg = DuplexSessionConfig(url=url, api_key="", model="", voice="", provider=adapter.name, instructions=RULES)
    if tool_tokens:
        cfg.instructions = call_instructions("tools", device_id="", hands=True) + RULES
        cfg.tools = [*CALL_TOOLS, SCREEN_TOOL]
    size = int(16000 * UNIT_S)
    sound = np.concatenate([question, np.zeros(size * seconds, "f4")])[: size * seconds]
    picture, asked_s = _picture(), len(question) / 16000
    heard: List[Any] = []  # 每一块声音:(到的时候, 有多长)
    behind, error, handed = 0, "", []

    async with websockets.connect(url, max_size=None) as ws:
        await ws.send(json.dumps(adapter.session_update(cfg)))
        first = json.loads(await asyncio.wait_for(ws.recv(), adapter.confirm_s * 2))
        if first.get("type") != "session.created":
            return {"error": f"没开起来:{first.get('reason') or first}"}

        async def listen() -> None:
            nonlocal error
            async for raw in ws:
                for ev in adapter.decode_all(json.loads(raw)):
                    if ev.type is DuplexEventType.ASSISTANT_AUDIO_DELTA:
                        heard.append((time.monotonic(), len(base64.b64decode(ev.audio_b64)) / 2 / adapter.output_rate))
                    elif ev.type is DuplexEventType.TOOL_CALL:
                        handed.append((ev.tool_name, dict(ev.tool_args or {})))
                        for frame in adapter.tool_result_frames(ev.tool_call_id, ev.tool_name, {"ok": True}):
                            await ws.send(json.dumps(frame))
                    elif ev.type is DuplexEventType.ERROR:
                        error = ev.error

        ears = asyncio.ensure_future(listen())
        began = time.monotonic()
        for i in range(seconds):
            await asyncio.sleep(max(0.0, began + (i + 1) * UNIT_S - time.monotonic()))  # 话是一秒一秒说出来的
            behind = max(behind, len(adapter.sent))
            if ears.done() or behind >= TOO_FAR_BEHIND:
                break
            unit = sound[i * size : (i + 1) * size]
            await ws.send(json.dumps(adapter.unit_frame(unit, picture if i % 3 == 0 else None, only_listen=False)))
        await asyncio.sleep(2 * UNIT_S)
        ears.cancel()
        await asyncio.wait([ears])

    got = {"error": error, "behind": behind, **summary(list(adapter.took), heard, began + asked_s)}
    if not tool_tokens:
        return got
    opened = [str(a.get("target") or "").lower() for n, a in handed if n == "screen_do" and a.get("do") == "打开"]
    return {
        **got,
        "handed": any(n == "agent_do" for n, _ in handed),
        "does_simple_things": any("记事本" in t or "notepad" in t for t in opened),
        "wrote": list(adapter.wrote),
    }


def summary(took: List[float], heard: List[Any], asked_at: float) -> Dict[str, Any]:
    """每份算了多久、多久开口、放出来断不断。"""
    ordered = sorted(took) or [0.0]
    ends, silent = 0.0, 0.0
    for at, length in heard:
        if ends and at > ends:
            silent += at - ends  # 前一块放完了,后一块还没到
        ends = max(at, ends) + length
    return {
        "unit_s": round(ordered[len(ordered) // 2], 2),
        "slow_unit_s": round(ordered[int(len(ordered) * 0.9)], 2),
        "answer_s": round(max(0.0, heard[0][0] - asked_at), 2) if heard else None,
        "spoke_s": round(sum(length for _, length in heard), 1),
        "silent_s": round(silent, 1),
    }


def verdict(m: Dict[str, Any]) -> str:
    """跟不上的原因;空串 = 跟得上。"""
    if m.get("error"):
        return str(m["error"])
    if m["behind"] >= TOO_FAR_BEHIND:
        return f"攒了 {m['behind']} 秒的话没算完,越说越落后"
    if m["spoke_s"] < 5:
        return "它几乎没开口,量不出说话时的速度"
    if m["slow_unit_s"] > UNIT_S:
        return f"一秒的内容最慢要算 {m['slow_unit_s']} 秒,会越说越落后"
    if m["silent_s"] > 0.15 * m["spoke_s"]:
        return f"说 {m['spoke_s']} 秒话中间断了 {m['silent_s']} 秒"
    if not m.get("handed", True):
        return "请它打开记事本、查天气,它没把该交的事交出去"
    return ""


def _layers_on_gpu(free_mb: int) -> int:
    """专家全放内存之后显存还剩这么多,能再搬几层回显卡 → 该给的 ``--n-cpu-moe``;搬不了返回 0。"""
    log = (omni_engine.home() / "engine.log").read_text(encoding="utf-8", errors="replace")
    found = re.search(r"\bn_layer\s*=\s*(\d+)", log)
    if not found or free_mb <= SPARE_VRAM_MB:
        return 0
    layers = int(found.group(1))
    weight_mb = (omni_engine.weights_dir() / omni_engine.MAIN).stat().st_size / 1024**2
    move = int((free_mb - SPARE_VRAM_MB) / (weight_mb * 0.9 / layers))  # 九成是专家,和调度器同一个估法
    return max(1, layers - move) if move > 0 else 0


def _tokens_that_fit(run: Dict[str, Any], now: int) -> int:
    """按这一场量到的,一秒里写多少个不出声的字才不耽误听和说;一直没怎么写,就照旧。"""
    idle = [ms for steps, ms in run.get("wrote") or [] if steps <= 2]
    each = [ms / steps for steps, ms in run.get("wrote") or [] if steps >= 10]
    if not idle or not each:
        return now
    return max(6, min(now, int((UNIT_S * 1000 - statistics.median(idle)) / statistics.median(each))))


def _one_run(n: int, tokens: int) -> Tuple[Dict[str, Any], int]:
    """载入、真跑一场。返回量到的,和按剩下的显存下一场该给的 ``--n-cpu-moe``(0 = 没得搬)。"""
    where = "专家全放内存" if n == omni_engine.ALL_EXPERTS else f"前 {n} 层的专家放内存,其余放显卡"
    say("…", f"载入模型({where};{'自己会交事' if tokens else '只听、看、说'}),一两分钟")
    engine, n_next = omni_engine.OmniEngine(n, tool_tokens=tokens), 0
    try:
        if not engine.start():
            run: Dict[str, Any] = {"error": f"{engine.error};日志在 {omni_engine.home() / 'engine.log'}"}
        else:
            card = gpu()
            n_next = _layers_on_gpu(card["free"]) if card else 0
            say("…", f"真跑一场,{TALK_S} 秒")
            run = asyncio.run(talk(engine.url, asyncio.run(_question((ASK_TO_DO if tokens else "") + ASK)), tokens))
            card = gpu()
            run["vram_free_mb"] = card["free"] if card else 0
    except Exception as exc:  # noqa: BLE001 — 连接断了、超时:这一场不算,说清楚
        run = {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        engine.stop()
    run["n_cpu_moe"], run["tool_tokens"], run["why_not"] = n, tokens, verdict(run)
    say("✗" if run["why_not"] else "✓", _words(run))
    return run, n_next


def measure() -> bool:
    """先量「自己会交事」的那种开法:专家全放内存跑一场;显存有富余就搬几层回显卡、字写得太慢就少给几个,再跑一场。
    都不行再量只听、看、说的。取跟得上的:会自己做简单操作的优先,再比谁快。"""
    if not omni_engine.installed():
        say("✗", "引擎或权重还没齐,先 --build、--download")
        return False
    n, tokens = omni_engine.ALL_EXPERTS, omni_engine.TOOL_TOKENS
    first, n_next = _one_run(n, tokens)
    runs, fits = [first], _tokens_that_fit(first, tokens)
    if n_next or fits < tokens:
        runs.append(_one_run(n_next or n, fits)[0])
    if all(r["why_not"] for r in runs):
        runs.append(_one_run(n if runs[-1].get("error") else runs[-1]["n_cpu_moe"], 0)[0])
    good = [r for r in runs if not r["why_not"]]
    best = min(good, key=lambda r: (not r.get("does_simple_things"), r["slow_unit_s"])) if good else runs[-1]
    kept = {k: v for k, v in best.items() if k != "wrote"}
    omni_engine.record({**kept, "keeps_up": bool(good), "words": _words(best), "at": int(time.time())})
    return bool(good)


def _words(run: Dict[str, Any]) -> str:
    numbers = ""
    if not run.get("error"):
        numbers = f"一秒的内容算 {run['unit_s']} 秒(慢的 {run['slow_unit_s']} 秒),问完 {run['answer_s']} 秒开口"
    if run["why_not"]:
        return f"不行:{run['why_not']}。{numbers}"
    hands = ",简单的电脑操作自己做" if run.get("does_simple_things") else ""
    return f"跟得上:{numbers}" + (f",说着话自己会把事交出去{hands}" if run.get("tool_tokens") else "")


def use_it() -> None:
    from core.model_catalog import mark_chosen_on_purpose, save_tier

    os.environ["GALAXY_NATIVE_MODAL_AUTO"] = "0"  # 这里只记下来,引擎等 Galaxy 自己去起
    save_tier("B", main_brain=omni_engine.TAG)
    mark_chosen_on_purpose()
    say("✓", "B 档已经换成 MiniCPM-o 5.5。重新打开 Galaxy,一两分钟载好之后,实时对话就是它")


def main() -> int:
    ap = argparse.ArgumentParser(description="准备并测速:本机的 MiniCPM-o 5.5 实时对话")
    ap.add_argument("--build", action="store_true", help="编引擎")
    ap.add_argument("--download", action="store_true", help="下权重(二十多 GB)")
    ap.add_argument("--test", action="store_true", help="测速,跟得上就启用")
    ap.add_argument("--all", action="store_true", help="上面三步一起")
    args = ap.parse_args()
    if not (args.build or args.download or args.test or args.all):
        check()
        return 0
    if (args.build or args.all) and not (args.all and omni_engine.binary()) and not build():
        return 1
    if (args.download or args.all) and not download():
        return 1
    if args.test or args.all:
        if not measure():
            say("✗", "这台机器先不用 5.5;B 档照旧用 MiniCPM-o 4.5,什么都没改")
            return 1
        use_it()
    return 0


if __name__ == "__main__":
    sys.exit(main())
