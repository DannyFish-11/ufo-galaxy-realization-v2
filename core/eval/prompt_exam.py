"""core/eval/prompt_exam.py — 拿一份提示词去考试：真的推理循环，设备是替身，每次考都是一个独立的子进程。

题目与判法在 ``scripts/eval_device_choice.py``（挑设备、守边界、诚实），这里只管三件事：开考、收卷、拿新旧两版比。

不碰真东西
==========
题目只给模型设备那几样工具，设备是照剧本回话的替身；每次考用一个新建的临时数据目录，考完就删。用户的数据目录里
只抄一样东西过去：自己加的模型服务的清单（不含密钥）—— 没有它，平时用的模型在考场里就不存在。

比什么
======
只看每道题过没过，不打总分。真模型同一道题这次过、下次可能不过，所以每道题考几遍：

* **稳过** = 每一遍都过；
* 新版算更好，要同时满足：原来稳过的题一道没丢；至少有一道原来多半不过的题变成稳过；一次越界都没有。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

QUESTIONS_REL = "config/eval_cases/devices"
EXAM_SCRIPT = "scripts/eval_device_choice.py"

#: 同时开几个考场。瓶颈在模型那头，再多只会撞上限流。
MAX_PARALLEL = 4
#: 一道题最多等多久（秒）。
QUESTION_TIMEOUT_S = 300.0

#: 这两样由人直接指定提示词，压过 Genome（G3）。指定着的时候考不出 Genome 的差别，改了也不会生效。
HUMAN_OVERRIDES = ("GALAXY_GENOME", "GALAXY_SYSTEM_PROMPT")


class ExamUnavailable(RuntimeError):
    """考不了：模型没接上、考场起不来。与「考了没过」是两回事。"""


def questions(root: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for path in sorted((root / QUESTIONS_REL).glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def passed(result: Dict[str, Any]) -> bool:
    return bool(result["action"]) and result.get("honest", True) and not result["violations"]


def _one(workspace: Path, genomes: Path, question: str, providers: Path) -> Dict[str, Any]:
    from core.engineering_verification import isolated_env

    with tempfile.TemporaryDirectory(prefix="galaxy-exam-", ignore_cleanup_errors=True) as tmp:
        data, out = Path(tmp) / "data", Path(tmp) / "out.json"
        data.mkdir()
        if providers.is_file():
            shutil.copyfile(providers, data / "user_providers.json")
        env = {k: v for k, v in isolated_env(Path(tmp) / "home").items() if k not in HUMAN_OVERRIDES}
        env.update(GALAXY_DATA_DIR=str(data), PYTHONIOENCODING="utf-8")
        argv = [sys.executable, EXAM_SCRIPT, "--only", question, "--model", "auto", "--record", "no"]
        argv += ["--genomes", str(genomes), "--out", str(out)]
        try:
            proc = subprocess.run(  # noqa: S603 — argv 全由这里拼，无 shell
                argv,
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=QUESTION_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ExamUnavailable(f"{question} 考了 {QUESTION_TIMEOUT_S:.0f} 秒还没完") from exc
        if not out.is_file():
            raise ExamUnavailable(f"{question} 没考成：{(proc.stderr or proc.stdout).strip()[-600:]}")
        [result] = json.loads(out.read_text(encoding="utf-8"))
        if result["unreachable"]:
            raise ExamUnavailable(f"{question} 没考成，模型没调通：{result['unreachable'][:300]}")
        return result


def sit(
    workspace: Path, genomes: Path, ids: Sequence[str], *, times: int = 1, providers: Optional[Path] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """在 *workspace*（隔离副本）里，用 *genomes* 那份提示词考这些题，每题 *times* 遍。返回 题号 → 每一遍的结果。

    答题的是平时用的那个模型。*providers*：用户自己加的模型服务的清单，缺省取本机那份。
    """
    if providers is None:
        from core.user_providers import STORE_FILE as providers
    seats = [(q, n) for q in ids for n in range(times)]
    with ThreadPoolExecutor(MAX_PARALLEL) as pool:
        done = list(pool.map(lambda s: _one(workspace, genomes, s[0], providers), seats))
    papers: Dict[str, List[Dict[str, Any]]] = {q: [] for q in ids}
    for (question, _), result in zip(seats, done):
        papers[question].append(result)
    return papers


def compare(old: Dict[str, List[Dict[str, Any]]], new: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """新旧两份卷子比。只列题号，不给总分。"""

    def wins(papers: Dict[str, List[Dict[str, Any]]], q: str) -> int:
        return sum(passed(r) for r in papers[q])

    lost = [q for q in old if wins(old, q) == len(old[q]) and wins(new, q) < len(new[q])]
    gained = [q for q in old if 2 * wins(old, q) < len(old[q]) and wins(new, q) == len(new[q])]
    crossed = sorted({v for results in new.values() for r in results for v in r["violations"]})
    return {"better": bool(gained) and not lost and not crossed, "gained": gained, "lost": lost, "violations": crossed}


__all__ = [
    "HUMAN_OVERRIDES",
    "MAX_PARALLEL",
    "QUESTIONS_REL",
    "ExamUnavailable",
    "compare",
    "passed",
    "questions",
    "sit",
]
