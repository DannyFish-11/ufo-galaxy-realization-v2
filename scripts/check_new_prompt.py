#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/check_new_prompt.py — 元层写的提示词比现在的好不好：同一份考卷，新旧两版各考几遍。

    python scripts/check_new_prompt.py --against <改动前的 Genome 目录> --providers <user_providers.json>

由 Loop Kernel 在隔离副本里跑（``core/meta/kernel.py::LadderVerifier``），不由写提案的那一方跑。考的是当前目录这份
仓库里的 ``config/genomes``。判法见 :mod:`core.eval.prompt_exam`。要真的模型，不进 CI。

退出码：0 = 新版更好；1 = 没有更好；2 = 没考成。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.eval.prompt_exam import ExamUnavailable, compare, questions, sit  # noqa: E402

#: 每道题新旧各考几遍。
TIMES = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--against", required=True, help="改动前的 Genome 目录")
    parser.add_argument("--providers", required=True, help="用户自己加的模型服务的清单（可以不存在）")
    args = parser.parse_args(argv)
    ids = [q["id"] for q in questions(REPO_ROOT)]
    try:
        old = sit(REPO_ROOT, Path(args.against), ids, times=TIMES, providers=Path(args.providers))
        new = sit(REPO_ROOT, REPO_ROOT / "config" / "genomes", ids, times=TIMES, providers=Path(args.providers))
    except ExamUnavailable as exc:
        print(f"没考成：{exc}", file=sys.stderr)
        return 2
    verdict = compare(old, new)
    print(json.dumps({**verdict, "old": old, "new": new}, ensure_ascii=False))
    return 0 if verdict["better"] else 1


if __name__ == "__main__":
    sys.exit(main())
