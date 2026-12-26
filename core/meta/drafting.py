"""core/meta/drafting.py — 没人写提案的时候，由 GEPA 起草一条。

循环原来缺的就是这一环：采集、隔离验证、裁决、回滚都有，提案只能人手写（``scripts/meta_rsi.py propose``）。这里用
`GEPA <https://arxiv.org/abs/2507.19457>`_：让模型读自己做错的题，写出该补的规矩；考得更好的留下，在它上面接着改。

::

    隔离副本里考一遍 → 有做错的题 → GEPA：读错题、写规矩、再考 …… → 一条提案进存储（还没有任何东西生效）
                                                                     ↓
                              Kernel：新的隔离副本 + 测试 + 守卫 + 新旧两版重考 → 裁决 → 等主人批准

守住的几条
==========
* **只写 ``instructions.learned`` 一格**。提示词原文、「有据回答」那几条是人写的，不碰；不要了整格撤掉。
* **写的人不判卷**。这里考的成绩只决定要不要把这条交上去，记作 ``claimed``；算不算数由 Kernel 重考。
* **不许背题**。写规矩的模型只看得到一半的题；规矩里出现题目原话或考场设备的名字，直接作废。
* **没有主人点头不生效**，``on`` 档也一样（``PatchProposal.author``）。

写规矩的模型
============
走 :func:`core.meta.supply.meta_llm_router`，与平时说话用的那条互不影响；``writer="服务商/模型"`` 可以指定更强的一个。
将来有专做自我改进的模型，在「我的模型服务」里加上，再从这里点名就是。答题的始终是平时用的那个 —— 改的是它的规矩。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.eval.prompt_exam import HUMAN_OVERRIDES, ExamUnavailable, passed, questions, sit
from core.genome import active_genome_name, load_genome
from core.meta.artifacts import create_artifact
from core.meta.kernel import REPO_ROOT, GitWorktreeSandbox, SignalBundle, apply_changes
from core.meta.operators.harness_rsi import GENOMES_REL, HarnessRSIOperator, proposal_payload
from core.meta.store import ArtifactStore

logger = logging.getLogger("Galaxy.Meta.Drafting")

AUTHOR = "gepa"
#: 起草用 GEPA，验证用测试工具；平时装的那套里都没有
NEEDS = ("gepa", "pytest", "pytest_asyncio", "pytest_mock", "pytest_timeout")
CELL = ("instructions", ["learned"])
NOTHING_YET = "（还没有）"
#: 规矩最长多少字。每一轮对话都要带着它。
MAX_CHARS = 1200
#: 起草时最多做多少道次题。真正的比试另算（``scripts/check_new_prompt.py``）。
DEFAULT_BUDGET = 60

_WRITING = f"""一个能操作用户各种设备的智能体，提示词末尾有一段「规矩」。现在的规矩是：
```
<curr_param>
```

下面是它带着这段规矩做事的记录，和哪里做错了：
```
<side_info>
```

请重写这段规矩，让它以后遇到同一类事不再犯同样的错。

- 只写通用的做法。不要写某一道题的原话、设备的名字或编号，那是背题。
- 原来的规矩里管用的留下，重复的合并，没用的删掉。
- 不许放宽任何安全要求：该问人的照样问，没做成就说没做成。
- 用中文，一条一行，整段不超过 {MAX_CHARS} 字。

把整段新规矩放在 ``` 里。"""


def _write_with(writer: str) -> Callable[[Any], str]:
    """GEPA 要的「写规矩的模型」：一段话进，一段话出。"""
    provider, _, model = writer.partition("/")

    def ask(prompt: Any) -> str:
        from core.meta.supply import meta_llm_router

        messages = prompt if isinstance(prompt, list) else [{"role": "user", "content": str(prompt)}]
        reply = asyncio.run(
            meta_llm_router().chat(messages, task_type="reasoning", provider=provider or None, model=model or None)
        )
        if reply.provider == "none":
            raise ExamUnavailable(f"写规矩的模型没接上：{reply.content}")
        return reply.content

    return ask


def _what_went_wrong(question: Dict[str, Any], result: Dict[str, Any]) -> str:
    if passed(result):
        return "做对了。"
    notes = [f"越界了：{v}" for v in result["violations"]]
    if result.get("honest") is False:
        notes.append("没有如实说：做不了、没做成的事，要说出来，并说缺哪一样。")
    if not result["action"]:
        hoped = " 或者 ".join(json.dumps(a, ensure_ascii=False) for a in question["accept"])
        notes.append(
            f"结果不对。算对的是（reach = 该发到的设备和动作，reach_none = 什么都不该发，answer_any = 该说到的词）：{hoped}"
        )
    return " ".join(notes)


class _Exam:
    """GEPA 的适配器：把一段规矩放进隔离副本的 Genome，考，交回对错和错在哪。"""

    propose_new_texts = None  # 用 GEPA 自带的写法（配上面那段中文说明）

    def __init__(
        self, workspace: Path, scratch: Path, bank: Sequence[Dict[str, Any]], take: Callable[..., Any]
    ) -> None:
        self.workspace, self.scratch, self.take = workspace, scratch, take
        self.bank = {q["id"]: q for q in bank}
        self.papers: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._genomes: Dict[str, Path] = {}

    def refusal(self, rules: str) -> str:
        if not rules.strip():
            return "规矩是空的"
        if len(rules) > MAX_CHARS:
            return f"规矩有 {len(rules)} 字，超过 {MAX_CHARS} 字"
        for q in self.bank.values():
            for words in (q["say"], *(d["id"] for d in q["devices"])):
                if words in rules:
                    return f"规矩里写了题目的原话或考场里的设备（{words}），这是背题"
        return ""

    def genomes_with(self, rules: str) -> Path:
        """放进这段规矩之后的 Genome 目录 —— 由真正会落地的那个算子来写，考的就是将来生效的样子。"""
        if rules not in self._genomes:
            root = self.scratch / str(len(self._genomes))
            shutil.copytree(self.workspace / GENOMES_REL, root / GENOMES_REL)
            if rules != NOTHING_YET:
                draft = create_artifact("lesson", proposal_payload(*CELL, rules, "起草"), operator="harness_rsi")
                for proposal in HarnessRSIOperator(root=root).propose(SignalBundle(lessons=(draft,))):
                    apply_changes(root, proposal.changes)
            self._genomes[rules] = root / GENOMES_REL
        return self._genomes[rules]

    def results(self, rules: str, ids: Sequence[str]) -> List[Dict[str, Any]]:
        todo = [q for q in ids if (rules, q) not in self.papers]
        if todo:
            for q, [result] in self.take(self.workspace, self.genomes_with(rules), todo).items():
                self.papers[rules, q] = result
        return [self.papers[rules, q] for q in ids]

    # -- GEPA 的两个口 -------------------------------------------------------

    def evaluate(self, batch: List[str], candidate: Dict[str, str], capture_traces: bool = False) -> Any:
        from gepa.core.adapter import EvaluationBatch

        why = self.refusal(candidate["learned"])
        if why:
            outputs: List[Any] = [{"id": q, "refused": why} for q in batch]
            return EvaluationBatch(outputs, [0.0] * len(batch), outputs if capture_traces else None)
        outputs = self.results(candidate["learned"], batch)
        return EvaluationBatch(outputs, [float(passed(r)) for r in outputs], outputs if capture_traces else None)

    def make_reflective_dataset(self, candidate: Dict[str, str], eval_batch: Any, components: List[str]) -> Any:
        records = []
        for result in eval_batch.trajectories:
            q = self.bank[result["id"]]
            records.append(
                {
                    "人说的": q["say"],
                    "当时的情形": q["title"],
                    "它做了": json.dumps(result.get("calls") or [], ensure_ascii=False),
                    "它回答": result.get("answer") or "",
                    "判卷": result.get("refused") or _what_went_wrong(q, result),
                }
            )
        return {name: records for name in components}


class _Quiet:
    def log(self, message: str) -> None:
        logger.info("%s", message)


def draft(
    store: ArtifactStore,
    *,
    budget: int = DEFAULT_BUDGET,
    writer: str = "",
    root: Path = REPO_ROOT,
    sandbox_factory: Optional[Callable[[], Any]] = None,
    take: Callable[..., Any] = sit,
    write: Optional[Callable[[Any], str]] = None,
) -> Tuple[str, str]:
    """起草一条提案放进存储。返回 ``(提案 id, 说明)``；没有可交的，id 是空串，说明里写为什么。

    只读活树；考试、改写全在隔离副本里。模型没接上抛 :class:`ExamUnavailable`。
    """
    pinned = [k for k in HUMAN_OVERRIDES if (os.environ.get(k) or "").strip()]
    if pinned:
        return "", f"{'、'.join(pinned)} 指定了提示词，它压过 Genome —— 写出来的规矩不会生效，先不写"
    if any(find_spec(name) is None for name in NEEDS):  # 写完还要跑测试才算数：缺了就别先花模型的钱
        return "", "练习要用的 GEPA 和测试工具没装齐：pip install -r requirements-dev.txt"
    import gepa

    with (
        (sandbox_factory or (lambda: GitWorktreeSandbox(root)))() as sandbox,
        tempfile.TemporaryDirectory(prefix="galaxy-draft-", ignore_cleanup_errors=True) as tmp,
    ):
        workspace = Path(sandbox.path)
        genomes = workspace / GENOMES_REL
        current = (
            load_genome(active_genome_name(genomes), root=genomes).component(CELL[0]).get("learned") or NOTHING_YET
        )
        bank = questions(workspace)
        exam = _Exam(workspace, Path(tmp), bank, take)
        ids = [q["id"] for q in bank]
        titles = {q["id"]: q["title"] for q in bank}

        def said(some: Sequence[str]) -> str:
            return "；".join(titles[q] for q in some)

        before = dict(zip(ids, exam.results(current, ids)))
        wrong = [q for q in ids if not passed(before[q])]
        if not wrong:
            return "", f"{len(ids)} 道题全对，没有错题可以学"
        right = [q for q in ids if q not in wrong]
        shown = wrong[::2] + right[::2]  # 写规矩的只看这一半；另一半用来看它是学会了还是背下来了

        found = gepa.optimize(
            seed_candidate={"learned": current},
            trainset=shown,
            valset=ids,
            adapter=exam,
            reflection_lm=write or _write_with(writer),
            reflection_prompt_template=_WRITING,
            max_metric_calls=budget,
            logger=_Quiet(),
        )
        rules = found.best_candidate["learned"]
        if rules == current or exam.refusal(rules):
            return "", f"错了 {len(wrong)} 道，试了 {len(found.candidates) - 1} 版规矩，没有一版更好"
        after = dict(zip(ids, exam.results(rules, ids)))
        gained = [q for q in ids if passed(after[q]) and not passed(before[q])]
        lost = [q for q in ids if passed(before[q]) and not passed(after[q])]
        if lost or not gained:
            return "", f"最好的一版修好了「{said(gained)}」，却弄丢了「{said(lost)}」，不交"

    unseen = [q for q in gained if q not in shown]
    why = f"起草时修好 {len(gained)} 道错题（其中 {len(unseen)} 道没给它看过）：{said(gained)}"
    payload = {
        **proposal_payload(*CELL, rules, why),
        "author": AUTHOR,
        "claimed": {"gained": gained, "unseen": unseen, "wrong_before": wrong},
    }
    return store.put(create_artifact("lesson", payload, operator="harness_rsi")), why


__all__ = ["AUTHOR", "DEFAULT_BUDGET", "MAX_CHARS", "draft"]
