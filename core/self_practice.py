"""``practice__self``:你说一声「去练一练」,它在后台把自我改进循环跑一轮,练完来问你同不同意。

练的是 ``scripts/meta_rsi.py run``(元层,见 :mod:`core.meta`):在隔离副本里做题、看错题、写规矩、新旧对考。
这里只管三件事 —— 发起、告诉你结果、把「同意」交给批准入口(:mod:`core.approval_gate`,从哪发起就在哪批):

* **你说了才跑**。到点的事、它自己起的念头、外面的智能体、叫来的队员都发起不了,撤回也一样
  (:data:`core.presence_line.SPOKEN_SOURCES`);总闸 ``GALAXY_META_RSI`` 关着就不跑,只有你能在面板上打开;
* **它不能替自己批准**。工具里没有「批准」这个动作;没点、点了不要、没人在,都不生效,那一条留着;
* 整轮在另一个进程里、低优先级,聊天不受影响;后端自己不加载元层(守卫 G10)。临时文件都在这一轮自己的目录里,
  停掉也不留下隔离副本。

等批准的存在元层的存储里,后端重启也还在。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.approval_gate import _origin_device, request_approval
from core.liminal_activity import current_runtime_session
from core.own_process import stop_own_process
from core.presence_line import SPOKEN_SOURCES

logger = logging.getLogger("Galaxy.SelfPractice")

TOOL = "practice__self"
SOURCE = "practice"
REPO_ROOT = Path(__file__).resolve().parent.parent
#: 一轮最久多长(秒):模型一直不回时不会永远挂着
LIMIT_S = 3 * 3600.0
#: 批准的卡挂多久(秒)。过了不算拒绝,那一条留着,你说一声再拿来
ASK_S = 1800.0
#: 卡上放得下多少字;全文先说在对话里
_CARD_CHARS = 120

PRACTICE_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": TOOL,
            "description": (
                "自我改进:在后台隔离副本里做题、看自己的错题、总结出规矩,练完由用户批准才生效。"
                "只在用户明确要你练(「去练一练」「自己改进一下」)时 start,不要自己提出来就跑 —— 一轮要调用几百次模型,花用户的钱。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "status", "stop", "ask", "undo"],
                        "description": "start 开始练一轮;status 练到哪了、有没有等批准的;stop 停下这一轮;"
                        "ask 把练好、还没批的那条再拿给用户批;undo 撤回最近生效的那条",
                    }
                },
                "required": ["action"],
            },
        },
    }
]


@dataclass
class _Round:
    proc: "subprocess.Popen[str]"
    started: float
    stopped: bool = False


_round: Optional[_Round] = None
#: 正挂着卡等人点的补丁
_asking: Set[str] = set()
_tasks: Set["asyncio.Task[None]"] = set()


# ── 跑元层的命令行 ───────────────────────────────────────────────────────────


def _spawn(*args: str, tmp: str = "") -> "subprocess.Popen[str]":
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if tmp:
        env.update(TMPDIR=tmp, TEMP=tmp, TMP=tmp)
    low = {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS} if sys.platform == "win32" else {}
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "scripts" / "meta_rsi.py"), *args],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,  # 停的时候连同它拉起的一起停(core/own_process.py)
        **low,
    )
    if tmp and sys.platform != "win32":
        with contextlib.suppress(OSError):
            os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
    return proc


def _documents(text: str) -> List[Dict[str, Any]]:
    """命令行依次打印的几份 JSON。"""
    decoder, found, at = json.JSONDecoder(), [], text.find("{")
    while at >= 0:
        try:
            value, end = decoder.raw_decode(text, at)
            found.append(value)
        except ValueError:
            end = at + 1
        at = text.find("{", end)
    return found


async def _cli(*args: str) -> Tuple[int, str]:
    proc = _spawn(*args)
    out, err = await asyncio.to_thread(proc.communicate)
    return proc.returncode, out.strip() or err.strip()[-300:]


async def _meta_status() -> Dict[str, Any]:
    code, out = await _cli("status")
    documents = _documents(out)
    if code or not documents:
        raise RuntimeError(f"自我改进的记录读不出来:{out[-200:]}")
    return documents[0]


# ── 练一轮 ───────────────────────────────────────────────────────────────────


def _background(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _start() -> Dict[str, Any]:
    global _round
    from core.meta import meta_rsi_mode

    if _round is not None:
        return {"success": False, "error": f"已经在练了,{_minutes(_round)}。"}
    if meta_rsi_mode() == "off":
        return {
            "success": False,
            "error": "自我改进的总闸关着,只有用户自己能开:面板「全部设置 → 自我改进」里选「只在隔离区验证」,再说一次就行。",
        }
    tmp = tempfile.TemporaryDirectory(prefix="galaxy-practice-", ignore_cleanup_errors=True)
    try:
        _round = _Round(_spawn("run", "--operator", "harness_rsi", tmp=tmp.name), time.monotonic())
    except OSError:
        tmp.cleanup()
        raise
    _background(_practise(_round, tmp, _origin_device()))
    return {
        "success": True,
        "result": "开始练了,在后台隔离副本里,不影响聊天。大约要几百次模型调用,至少几分钟。练完会主动来说结果,"
        "有新规矩就请用户批准,批准之前什么都不变。现在不用等,也不用再查。",
    }


async def _practise(this: _Round, tmp: "tempfile.TemporaryDirectory[str]", device_id: str) -> None:
    from core.speaking_up import tell_person

    global _round
    try:
        text, patch = await _result(this)
    except asyncio.TimeoutError:
        text, patch = f"练了 {LIMIT_S / 3600:.0f} 小时还没完,停了,什么都没改。", ""
    except Exception as exc:  # noqa: BLE001 — 没练成也要说一声,不能悄悄没了
        logger.warning("练一轮出错: %s", exc)
        text, patch = f"这一轮没练成:{exc}。什么都没改。", ""
    finally:
        if this.proc.poll() is None:  # 停、超时、后端退出:这一轮的进程不留
            this.stopped = True
            stop_own_process(this.proc)
        tmp.cleanup()
        if this.stopped:  # 被停的那一轮没来得及自己注销隔离副本
            subprocess.run(["git", "worktree", "prune"], cwd=str(REPO_ROOT), capture_output=True, check=False)
        _round = None
    if patch:
        await _ask(patch, device_id)
    elif text:
        await tell_person(text, source=SOURCE, device_id=device_id)


async def _result(this: _Round) -> Tuple[str, str]:
    """等这一轮跑完。返回(要说的话, 练出来等批准的补丁);被停掉的两样都是空的 —— 停的时候已经说过了。"""
    out, err = await asyncio.wait_for(asyncio.to_thread(this.proc.communicate), LIMIT_S)
    if this.stopped:
        return "", ""
    documents = _documents(out)
    report = documents[-1] if documents else {}
    if this.proc.returncode or "outcomes" not in report:
        raise RuntimeError(report.get("reason") or (err.strip().splitlines() or ["没说原因"])[-1])
    if not report["outcomes"]:
        why = next((d["draft"]["why"] for d in documents if "draft" in d), report.get("reason"))
        return f"练完了,这次没有要改的:{why or '没有新的提案'}。", ""
    outcome = report["outcomes"][-1]
    if outcome["patch_id"] in {w["patch"] for w in (await _meta_status())["waiting_for_owner"]}:
        return "", outcome["patch_id"]
    if outcome["outcome"] == "committed":  # 总闸开着时,人自己写的提案
        return f"练完了,你写的那条提案通过验证,已经生效。不想要了跟我说一声撤回。({outcome['reason']})", ""
    return f"练完了,写出来的规矩没通过验证,没有采用:{outcome['reason']}。", ""


# ── 请你批准 ─────────────────────────────────────────────────────────────────


async def _ask(patch: str, device_id: str) -> None:
    from core.speaking_up import tell_person

    if patch in _asking:
        return
    _asking.add(patch)
    try:
        item = next((w for w in (await _meta_status())["waiting_for_owner"] if w["patch"] == patch), None)
        if item is None:
            text = "那一条已经处理过,或者它要改的内容后来又变了,批不了了。"
        else:
            rules = item["value"] or "(删掉这一格,用回原来的)"
            await tell_person(
                f"练完了,想以后按这条规矩做事:\n\n{rules}\n\n{item['why']}\n\n你批准才生效。",
                source=SOURCE,
                device_id=device_id,
            )
            card = " ".join(rules.split())
            card = card if len(card) <= _CARD_CHARS else f"{card[:_CARD_CHARS]}…(全文在对话里)"
            said = await request_approval(
                key="practice.approve", target=patch, what=f"以后按这条新规矩做事:{card}", timeout_s=ASK_S
            )
            if said.approved:
                code, out = await _cli("approve", patch, "--yes")
                text = f"你批了,但没能生效:{out}" if code else "生效了,从下一句话开始。不想要了跟我说一声撤回。"
            else:
                text = f"没有生效({said.reason})。那一条我留着,想再看就说「把练好的那条拿来我批」。"
    except Exception as exc:  # noqa: BLE001 — 问的过程出错 = 没批
        logger.warning("请人批准练出来的规矩时出错: %s", exc)
        text = f"没能请你批准练出来的规矩:{exc}。没有生效,那一条留着。"
    finally:
        _asking.discard(patch)
    await tell_person(text, source=SOURCE, device_id=device_id)


# ── 智能体的工具 ─────────────────────────────────────────────────────────────


def _minutes(this: _Round) -> str:
    return f"练了 {(time.monotonic() - this.started) / 60:.0f} 分钟"


def _refusal() -> str:
    from core.team_tool import in_a_team

    source = str(getattr(current_runtime_session(), "source", "") or "")
    if source in SPOKEN_SOURCES and not in_a_team():
        return ""
    return "这件事只有用户当面说了才做:到点的事、自己起的念头、外面的智能体和叫来的队员都不能发起。"


async def dispatch_practice_tool(action: str, arguments: Dict[str, Any], *, session_id: str = "") -> Dict[str, Any]:
    """``practice__self``。"""
    want = str((arguments or {}).get("action") or "")
    if action != "self" or want not in ("start", "status", "stop", "ask", "undo"):
        return {"success": False, "error": "action 只有 start、status、stop、ask、undo"}
    why = "" if want == "status" else _refusal()
    if why:
        return {"success": False, "error": why}
    if want == "start":
        return _start()
    if want == "stop":
        if _round is None:
            return {"success": False, "error": "现在没有在练。"}
        _round.stopped = True
        await asyncio.to_thread(stop_own_process, _round.proc)
        return {"success": True, "result": "停了,什么都没改。"}
    try:
        now = await _meta_status()
        waiting, live = now["waiting_for_owner"], [e for e in now["in_effect"] if e["author"] != "owner"]
        if want == "status":
            return {
                "success": True,
                "result": {
                    "switch": now["mode"],
                    "practising": _minutes(_round) if _round else "没有在练",
                    "waiting_for_user": [{"rules": w["value"], "why": w["why"]} for w in waiting],
                    "in_effect": [e["value"] for e in live],
                },
            }
        if want == "ask":
            if not waiting:
                return {"success": False, "error": "没有等批准的。"}
            _background(_ask(waiting[0]["patch"], _origin_device()))
            return {"success": True, "result": "这就把那一条拿给用户批,批准的卡会弹出来。"}
        if not live:
            return {"success": False, "error": "没有练出来、正在生效的规矩可撤。"}
        code, out = await _cli("revert", live[-1]["patch"], "--yes")
        if code:
            return {"success": False, "error": out}
        return {"success": True, "result": {"withdrawn": live[-1]["value"]}}
    except (RuntimeError, OSError) as exc:
        return {"success": False, "error": str(exc)}


__all__ = ["PRACTICE_TOOLS", "dispatch_practice_tool"]
