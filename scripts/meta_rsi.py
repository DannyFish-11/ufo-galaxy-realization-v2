#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/meta_rsi.py — 元层的命令行入口。

用法
====
    python scripts/meta_rsi.py status                      # 档位、存储、各型数量、生效记录
    python scripts/meta_rsi.py artifacts --type verdict    # 列 artifact
    python scripts/meta_rsi.py show verdict:0123456789abcdef   # 一件 artifact 及其祖先
    python scripts/meta_rsi.py propose --component instructions --path system_prompt \
        --value-file new_prompt.txt --rationale "……"      # 登记一条 Harness 提案（不生效）
    python scripts/meta_rsi.py run --operator harness_rsi  # 跑一轮（受 GALAXY_META_RSI 约束）
    python scripts/meta_rsi.py run --operator auto         # 由 Curriculum 选下一轮跑哪个算子
    python scripts/meta_rsi.py approve patch:0123456789abcdef        # 看机器写的那一条改了什么
    python scripts/meta_rsi.py approve patch:0123456789abcdef --yes  # 批准，生效
    python scripts/meta_rsi.py curriculum --history        # 统计表、纵轴条件、历次选择及理由
    python scripts/meta_rsi.py revert patch:0123456789abcdef --yes  # 整包回退一个已生效的补丁

``run`` 在 ``GALAXY_META_RSI=off``（默认）时什么都不做。

没有人写的提案在等时，``run`` 让 GEPA 起草一条（:mod:`core.meta.drafting`）：全程在隔离副本里，要真的模型，
``--budget`` 管起草时最多做多少道次题，``--writer 服务商/模型`` 指定写规矩的模型。写出来的不会自己生效，等 ``approve``。
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from main import load_env_files_into_environ  # noqa: E402

if __name__ == "__main__":  # 与后端读同一份密钥；要赶在 core 的模块读环境变量之前
    load_env_files_into_environ()

from core.meta import META_MODE_ENV, meta_rsi_mode  # noqa: E402
from core.meta.artifacts import ARTIFACT_TYPES  # noqa: E402
from core.meta.operators.harness_rsi import PROPOSAL_KIND  # noqa: E402
from core.meta.store import ArtifactStore  # noqa: E402


def _described(store: ArtifactStore, patch) -> dict:
    """一个补丁说给人听的样子：写了什么、为什么、谁写的。"""
    parents = [store.get(i) for i in patch.lineage.parents]
    said = next((a.payload for a in parents if a is not None and a.payload.get("kind") == PROPOSAL_KIND), None)
    if said is None:
        value = "改动文件：" + "、".join(c["path"] for c in patch.payload["changes"])
    elif said["value"] is None:
        value = f"删掉 {said['component']} 的 {'.'.join(said['path'])}，用回原来的"
    else:
        value = said["value"] if isinstance(said["value"], str) else json.dumps(said["value"], ensure_ascii=False)
    return {
        "patch": patch.artifact_id,
        "value": value,
        "why": patch.payload["rationale"],
        "author": patch.payload.get("author", "owner"),
    }


def _in_effect(store: ArtifactStore) -> List[dict]:
    """生效了、还没撤回的，最近的在最后。"""
    live: List[str] = []
    for commit in store.commits():
        live = [p for p in live if p != commit["patch_id"]]
        if not commit["verdict_id"].startswith("revert:"):
            live.append(commit["patch_id"])
    return [_described(store, p) for p in map(store.get, live) if p is not None]


def _status(store: ArtifactStore) -> int:
    from core.meta.kernel import waiting_patches
    from core.meta.operators import registered_operators
    from core.meta.supply import meta_supply_status

    counts = {t: len(store.list(t)) for t in ARTIFACT_TYPES}
    payload = {
        "mode": meta_rsi_mode(),
        "mode_env": META_MODE_ENV,
        "store": str(store.root),
        "artifacts": counts,
        "commits": store.commits()[-10:],
        "waiting_for_owner": [_described(store, p) for p in waiting_patches(store)],
        "in_effect": _in_effect(store),
        "operators": registered_operators(),
        "recent_lessons": [a.payload for a in store.list("lesson", limit=5)],
        "meta_supply": meta_supply_status(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _run(store: ArtifactStore, operator_name: str, budget: int, writer: str) -> int:
    from core.meta.kernel import CycleReport, SignalBundle, run_cycle
    from core.meta.operators import build_operator

    if operator_name == "auto":
        from core.meta import meta_rsi_mode
        from core.meta.curriculum import HORIZONTAL_ARMS, choose_next

        if meta_rsi_mode() == "off":
            print(json.dumps({"status": "disabled", "reason": f"{META_MODE_ENV}=off：元层不运行"}, ensure_ascii=False))
            return 0
        operators = {name: build_operator(name) for name in HORIZONTAL_ARMS}
        choice, collected = choose_next(store, operators)
        print(json.dumps({"curriculum": choice.to_dict()}, ensure_ascii=False, indent=2))
        name = choice.operator or "harness_rsi"
        operator, signals = operators[name], collected[name]
    else:
        operator = build_operator(operator_name)
        signals = operator.collect(store) if hasattr(operator, "collect") else SignalBundle()
    report = run_cycle(operator, signals, store=store)
    if report.status == "ok" and not report.outcomes and operator_name in ("auto", "harness_rsi"):
        # 手头没有可做的：让 GEPA 起草一条，照常走 Harness 那一轮
        report = _drafted(store, budget, writer) or CycleReport(report.mode, "harness_rsi", "ok")
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.status in ("ok", "disabled") else 1


def _drafted(store: ArtifactStore, budget: int, writer: str):
    from core.eval.prompt_exam import ExamUnavailable
    from core.meta.drafting import draft
    from core.meta.kernel import SandboxUnavailable, run_cycle
    from core.meta.operators import build_operator

    try:
        proposal, why = draft(store, budget=budget, writer=writer)
    except (ExamUnavailable, SandboxUnavailable) as exc:
        proposal, why = "", str(exc)
    print(json.dumps({"draft": {"proposal": proposal, "why": why}}, ensure_ascii=False, indent=2))
    if not proposal:
        return None
    operator = build_operator("harness_rsi")
    return run_cycle(operator, operator.collect(store), store=store)


def _approve(store: ArtifactStore, patch_id: str, yes: bool) -> int:
    from core.meta.kernel import approve_patch, waiting_patches

    if yes:
        reason = approve_patch(patch_id, store=store)
        print(reason or f"已生效 {patch_id}；不想要了：revert {patch_id} --yes")
        return 1 if reason else 0
    patch = next((p for p in waiting_patches(store) if p.artifact_id == patch_id), None)
    if patch is None:
        print(f"{patch_id} 不在等批准的里面", file=sys.stderr)
        return 1
    print(patch.payload["rationale"])
    for change in patch.payload["changes"]:
        before = patch.payload["rollback"]["files"][change["path"]] or ""
        names = (f"现在 {change['path']}", f"批准后 {change['path']}")
        print("\n".join(difflib.unified_diff(before.splitlines(), change["after"].splitlines(), *names, lineterm="")))
    print("这会改真实目录里的文件；同意请加 --yes")
    return 2


def _curriculum(store: ArtifactStore, history: bool) -> int:
    from core.meta.curriculum import arm_table, choice_history, vertical_axis_readiness

    payload: dict = {
        "arms": {name: stats.to_dict() for name, stats in arm_table(store).items()},
        "vertical_axis": vertical_axis_readiness(store),
    }
    if history:
        payload["history"] = choice_history(store)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--store", help="存储根目录（默认 runtime/meta）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    arts = sub.add_parser("artifacts")
    arts.add_argument("--type", choices=ARTIFACT_TYPES)
    arts.add_argument("--limit", type=int, default=20)
    show = sub.add_parser("show")
    show.add_argument("artifact_id")
    run = sub.add_parser("run")
    run.add_argument("--operator", required=True, help="算子名；auto = 由 Curriculum 选（见 core/meta/curriculum.py）")
    run.add_argument("--budget", type=int, default=60, help="没有现成提案、由 GEPA 起草时，最多做多少道次题")
    run.add_argument("--writer", default="", help="写规矩用哪个模型：服务商 或 服务商/模型（默认由路由选）")
    app = sub.add_parser("approve", help="看 / 批准一个验证过、等主人点头的补丁")
    app.add_argument("patch_id")
    app.add_argument("--yes", action="store_true", help="同意，让它生效")
    cur = sub.add_parser("curriculum", help="各算子的统计表、纵轴启动条件；--history 列出历次选择及理由")
    cur.add_argument("--history", action="store_true")
    prop = sub.add_parser("propose", help="登记一条 Harness 提案：只进存储，由下一轮 run 验证、裁决")
    prop.add_argument("--component", required=True)
    prop.add_argument("--path", required=True, help="组件内的点号路径，如 system_prompt 或 agent_templates.planner")
    value = prop.add_mutually_exclusive_group(required=True)
    value.add_argument("--value-file", help="新值（UTF-8 文本文件，原样作为字符串）")
    value.add_argument("--delete", action="store_true", help="删除该键，交还继承值（写 null）")
    prop.add_argument("--rationale", required=True, help="为什么这样改会更好 —— 带前置条件的操作性假设")
    rev = sub.add_parser("revert")
    rev.add_argument("patch_id")
    rev.add_argument("--yes", action="store_true", help="确认回退（会改真实目录里的文件）")
    args = parser.parse_args(argv)

    store = ArtifactStore(Path(args.store)) if args.store else ArtifactStore()
    if args.command == "status":
        return _status(store)
    if args.command == "artifacts":
        for a in store.list(args.type, limit=args.limit):
            print(f"{a.artifact_id}  {a.created_at}  {a.lineage.operator or '-'}")
        return 0
    if args.command == "show":
        artifact = store.get(args.artifact_id)
        if artifact is None:
            print(f"找不到 {args.artifact_id}", file=sys.stderr)
            return 1
        print(json.dumps(artifact.to_dict(), ensure_ascii=False, indent=2))
        for ancestor in store.ancestry(args.artifact_id):
            print(f"  ← {ancestor.artifact_id} ({ancestor.lineage.operator or '-'})")
        return 0
    if args.command == "run":
        return _run(store, args.operator, args.budget, args.writer)
    if args.command == "approve":
        return _approve(store, args.patch_id, args.yes)
    if args.command == "curriculum":
        return _curriculum(store, args.history)
    if args.command == "propose":
        from core.meta.artifacts import create_artifact
        from core.meta.operators.harness_rsi import proposal_payload

        text = None if args.delete else Path(args.value_file).read_text(encoding="utf-8")
        lesson = create_artifact(
            "lesson",
            proposal_payload(args.component, args.path.split("."), text, args.rationale),
            operator="harness_rsi",
        )
        print(store.put(lesson))
        return 0
    if args.command == "revert":
        if not args.yes:
            print("回退会改真实目录里的文件；确认请加 --yes", file=sys.stderr)
            return 2
        from core.meta.kernel import revert_patch

        reason = revert_patch(args.patch_id, store=store)
        print(reason or f"已回退 {args.patch_id}")
        return 1 if reason else 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
