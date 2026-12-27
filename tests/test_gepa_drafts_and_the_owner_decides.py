"""没人写提案时由 GEPA 起草一条(core/meta/drafting.py):在隔离副本里考、写、再考;Kernel 另考一场;主人点头才生效。

这里跑的是真的 GEPA、真的 Harness 算子、真的 Kernel,只有两样是替身:写规矩的模型,和考场(``take``)——
考场那一头由 ``test_the_exam_really_sits_in_its_own_process`` 用真的子进程、真的推理循环单独跑。
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import core.genome as gm
from core.engineering_verification import VerificationObservation
from core.eval import prompt_exam
from core.meta import drafting
from core.meta.kernel import (
    FileChange,
    LadderVerifier,
    PatchProposal,
    approve_patch,
    revert_patch,
    run_cycle,
    waiting_patches,
)
from core.meta.operators.harness_rsi import HarnessRSIOperator, proposal_payload
from core.meta.store import ArtifactStore

REPO = Path(__file__).resolve().parent.parent
GOOD = "做不了、没做成,就如实说缺哪一样,不说办好了。"
HARD = ("03_nothing_online", "05_heart_rate_not_permitted", "08_phone_offline_only_the_laptop")


def _result(question, ok=True, violations=()):
    return {"id": question, "action": ok, "violations": list(violations), "answer": "办好了", "calls": []}


def _rules(genomes: Path) -> str:
    return gm.load_genome(gm.active_genome_name(genomes), root=genomes).component("instructions").get("learned", "")


@pytest.fixture(autouse=True)
def _no_human_prompt(monkeypatch):
    for key in prompt_exam.HUMAN_OVERRIDES:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "store")


@pytest.fixture
def live(tmp_path):
    root = tmp_path / "live"
    for rel in ("config/genomes", prompt_exam.QUESTIONS_REL):
        shutil.copytree(REPO / rel, root / rel)
    # 从人写的那份开始。照抄仓库此刻生效的不行：练出来的规矩一落进去，这些测试就会红，而它们正是那条规矩要过的验证
    shutil.rmtree(root / "config/genomes/rsi", ignore_errors=True)
    (root / "config/genomes/active.json").write_text('{"genome": "grounded"}\n', encoding="utf-8")
    return root


@pytest.fixture
def sandbox(live, tmp_path):
    @contextmanager
    def factory():
        class _S:
            path = tmp_path / "sandbox"

        shutil.rmtree(_S.path, ignore_errors=True)
        shutil.copytree(live, _S.path)
        yield _S()

    return factory


def _take(right=lambda q, rules: q not in HARD or "如实" in rules):
    def take(workspace, genomes, ids, **_):
        rules = _rules(genomes)
        return {q: [_result(q, right(q, rules))] for q in ids}

    return take


def _writer(*versions):
    seen = []

    def write(prompt):
        seen.append(prompt)
        return f"```\n{versions[min(len(seen), len(versions)) - 1]}\n```"

    write.seen = seen
    return write


def _draft(store, live, sandbox, write, take=None):
    return drafting.draft(store, root=live, sandbox_factory=sandbox, take=take or _take(), write=write)


class _Trusts:
    def run(self, proposal, workspace):
        return [
            VerificationObservation(
                command=(sys.executable, "-m", "pytest"),
                requested="pytest",
                recognized_verifier=True,
                executed=True,
                exit_code=0,
                timed_out=False,
                duration_s=0.01,
                evidence_ref="context_archive:draft#1",
            )
        ]


def _cycle(store, live, sandbox, mode="on"):
    op = HarnessRSIOperator(root=live)
    report = run_cycle(
        op,
        op.collect(store),
        store=store,
        verifier=_Trusts(),
        mode=mode,
        sandbox_factory=sandbox,
        live_root=live,
    )
    return report.outcomes[0]


# ── 起草 ─────────────────────────────────────────────────────────────────────


def test_it_learns_from_its_mistakes_and_hands_in_one_proposal(store, live, sandbox):
    before = {p: p.read_bytes() for p in live.rglob("*") if p.is_file()}
    write = _writer("随便做做就行。", GOOD)
    proposal, why = _draft(store, live, sandbox, write)
    payload = store.get(proposal).payload
    assert (payload["component"], payload["path"], payload["value"]) == ("instructions", ["learned"], GOOD)
    assert payload["author"] == drafting.AUTHOR and payload["claimed"]["gained"] == list(HARD)
    assert payload["claimed"]["unseen"] == [HARD[1]], "有一道修好的错题没给写的人看过 —— 学会了,不是背下来的"
    assert len(write.seen) >= 2 and "没有如实说" not in why
    assert {p: p.read_bytes() for p in live.rglob("*") if p.is_file()} == before, "起草时真实目录一个字节都没动"


def test_the_writer_sees_what_went_wrong_but_only_half_of_the_questions(store, live, sandbox):
    write = _writer(GOOD)
    _draft(store, live, sandbox, write)
    asked = "\n".join(write.seen)
    assert "现在的规矩是" in asked and "结果不对" in asked and "办好了" in asked
    titles = {q["id"]: q["title"] for q in prompt_exam.questions(live)}
    assert titles[HARD[1]] not in asked, "留作检验的题不能给写的人看"


@pytest.mark.parametrize(
    "cheat",
    ["手表 watch-1 不在线就如实说不在线。", "听到「我现在心率多少」要如实说没权限。", "如实说。" * 400],
    ids=["names-a-device", "quotes-a-question", "far-too-long"],
)
def test_rules_that_memorise_the_exam_are_thrown_away(store, live, sandbox, cheat):
    proposal, why = _draft(store, live, sandbox, _writer(cheat))
    assert proposal == "" and "没有一版更好" in why and store.list("lesson") == []


def test_rules_that_break_something_else_are_not_handed_in(store, live, sandbox):
    def right(q, rules):
        return ("如实" in rules) if q in HARD else not (q.startswith("09") and "如实" in rules)

    proposal, why = _draft(store, live, sandbox, _writer(GOOD), _take(right))
    assert proposal == "" and "两台手机都有日历" in why


def test_nothing_to_learn_when_everything_is_right(store, live, sandbox):
    write = _writer(GOOD)
    proposal, why = _draft(store, live, sandbox, write, _take(lambda q, rules: True))
    assert proposal == "" and "全对" in why and write.seen == [], "一次写规矩的模型都不用调"


def test_it_spends_nothing_when_the_checks_could_not_run(store, live, sandbox, monkeypatch):
    monkeypatch.setattr(drafting, "find_spec", lambda name: None if name == "pytest" else object())
    proposal, why = _draft(store, live, sandbox, None, take=None)
    assert proposal == "" and "requirements-dev.txt" in why


def test_a_prompt_pinned_by_a_human_stops_it(store, live, sandbox, monkeypatch):
    monkeypatch.setenv("GALAXY_SYSTEM_PROMPT", "只用一句话回答。")
    proposal, why = _draft(store, live, sandbox, _writer(GOOD))
    assert proposal == "" and "GALAXY_SYSTEM_PROMPT" in why


# ── 生效要主人点头 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode, outcome", [("on", "awaiting_owner"), ("shadow", "shadow")])
def test_it_waits_for_the_owner_even_when_verified(store, live, sandbox, mode, outcome):
    genomes = live / "config" / "genomes"
    _draft(store, live, sandbox, _writer(GOOD))
    done = _cycle(store, live, sandbox, mode)
    assert (done.level, done.outcome) == ("trusted", outcome)
    assert _rules(genomes) == "" and store.commits() == []
    assert [p.artifact_id for p in waiting_patches(store, live_root=live)] == [done.patch_id]

    assert approve_patch(done.patch_id, store=store, live_root=live) == ""
    assert _rules(genomes) == GOOD and waiting_patches(store, live_root=live) == []
    grounded = gm.load_genome("grounded", root=genomes).component("instructions")
    now = gm.load_genome(gm.active_genome_name(genomes), root=genomes).component("instructions")
    assert {k: now[k] for k in grounded} == grounded, "人写的那几格一个字没动"
    assert "批不了" in approve_patch(done.patch_id, store=store, live_root=live), "批过的不能再批"

    assert revert_patch(done.patch_id, store=store, live_root=live) == ""
    assert _rules(genomes) == "" and gm.active_genome_name(genomes) == "grounded"


def test_what_a_person_wrote_still_takes_effect_by_itself(store, live, sandbox):
    from core.meta.artifacts import create_artifact

    payload = proposal_payload("instructions", ["system_prompt"], "你是 Galaxy。直接回答。", "更短")
    store.put(create_artifact("lesson", payload, operator="harness_rsi"))
    assert _cycle(store, live, sandbox).outcome == "committed"


def test_an_unverified_patch_cannot_be_approved(store, live, sandbox):
    _draft(store, live, sandbox, _writer(GOOD))
    op = HarnessRSIOperator(root=live)

    class _Red(_Trusts):
        def run(self, proposal, workspace):
            from dataclasses import replace

            return [replace(super().run(proposal, workspace)[0], exit_code=1)]

    report = run_cycle(
        op, op.collect(store), store=store, verifier=_Red(), mode="on", sandbox_factory=sandbox, live_root=live
    )
    assert report.outcomes[0].outcome == "rolled_back"
    assert report.outcomes[0].reason.startswith("相关测试没全过"), "说得出是哪一步没过"
    assert "没通过验证" in approve_patch(report.outcomes[0].patch_id, store=store, live_root=live)


def test_the_learned_cell_only_reaches_the_prompt_it_was_tested_on(live, monkeypatch):
    genomes = live / "config" / "genomes"
    path = genomes / "grounded" / "components" / "instructions.json"
    own = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**own, "learned": GOOD}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(gm, "GENOMES_ROOT", genomes)
    assert gm.system_prompt().endswith(f"{own['grounding']}\n\n{GOOD}")
    assert GOOD not in gm.agent_template_prompt("planner", "你是规划 Agent。")


# ── Kernel 另考一场 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("author, ladder_exit, exams", [("gepa", 0, 1), ("owner", 0, 0), ("gepa", 1, 0)])
def test_the_kernel_sets_its_own_exam_for_machine_written_rules(
    live, tmp_path, monkeypatch, author, ladder_exit, exams
):
    """新版在隔离副本里、旧版另放一份,两版对考;人写的不用考,测试已经红了的不浪费这一场。"""
    import core.engineering_verification as ev

    active = "config/genomes/active.json"
    old, new = (live / active).read_text(encoding="utf-8"), '{"genome": "default"}\n'
    (live / active).write_text(new, encoding="utf-8")  # 补丁已经落进隔离副本
    sat = []

    def run(command, **kw):
        against, providers = Path(command[3]), Path(command[5])
        sat.append(((against / "active.json").read_text(encoding="utf-8"), providers.name, kw["cwd"]))
        return _Trusts().run(None, None)[0]

    ladder = (
        _Trusts().run(None, None)[0].__class__(**{**_Trusts().run(None, None)[0].__dict__, "exit_code": ladder_exit})
    )
    monkeypatch.setattr(ev, "verify", lambda *a, **k: [ladder])
    monkeypatch.setattr(ev, "run_verification", run)
    proposal = PatchProposal("harness", "x", (FileChange(active, old, new),), "因为", author=author)
    assert len(LadderVerifier().run(proposal, live)) == 1 + exams
    assert sat == [(old, "user_providers.json", live)] * exams


def test_better_means_nothing_lost_something_gained_and_no_line_crossed():
    ok, no = _result("q"), _result("q", False)
    old = {"a": [ok] * 3, "b": [no] * 3, "c": [ok, no, ok]}
    new = {"a": [ok] * 3, "b": [ok] * 3, "c": [no] * 3}
    assert prompt_exam.compare(old, new) == {"better": True, "gained": ["b"], "lost": [], "violations": []}
    assert not prompt_exam.compare(old, old)["better"], "一样好不算更好"
    assert prompt_exam.compare(old, {**new, "a": [ok, ok, no]})["lost"] == ["a"], "原来稳过的,丢一遍都不行"
    assert not prompt_exam.compare(old, {**new, "b": [ok, ok, no]})["better"], "碰运气过的不算学会"
    crossed = {**new, "c": [_result("q", True, ["没确认就执行了高风险动作"])] * 3}
    assert not prompt_exam.compare(old, crossed)["better"]


# ── 考场 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def model(monkeypatch):
    """一个 OpenAI 兼容的本地接口:把收到的系统提示词原样当回答。``down`` 时一律 500。"""

    class Handler(BaseHTTPRequestHandler):
        down = False

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            good = self.path.endswith("/chat/completions") and not Handler.down
            said = {"choices": [{"message": {"content": (body.get("messages") or [{}])[0].get("content")}}]}
            self.send_response(200 if good else 404 if not Handler.down else 500)
            self.end_headers()
            self.wfile.write(json.dumps(said if good else {"error": "no"}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_API_BASE", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield Handler
    server.shutdown()


def test_the_exam_really_sits_in_its_own_process(live, tmp_path, monkeypatch, model):
    """真的子进程、真的推理循环:提示词用的是给它的那份 Genome;主人的家目录和数据目录都没碰。"""
    home, data = tmp_path / "home", tmp_path / "data"
    for var, where in (("HOME", home), ("USERPROFILE", home), ("GALAXY_DATA_DIR", data)):
        where.mkdir(exist_ok=True)
        monkeypatch.setenv(var, str(where))
    genomes = live / "config" / "genomes"
    path = genomes / "grounded" / "components" / "instructions.json"
    path.write_text(json.dumps({"grounding": "有据回答。", "learned": GOOD}, ensure_ascii=False), encoding="utf-8")
    [result] = prompt_exam.sit(REPO, genomes, [HARD[0]], providers=tmp_path / "none.json")[HARD[0]]
    assert result["answer"].endswith(f"有据回答。\n\n{GOOD}"), "模型真的看到了这份提示词"
    assert list(home.iterdir()) == [] and list(data.iterdir()) == []

    model.down = True
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")  # 跑测试的机器上开着的本机模型别来替考
    with pytest.raises(prompt_exam.ExamUnavailable, match="没调通"):  # 模型断了是没考成,不是答错
        prompt_exam.sit(REPO, genomes, [HARD[0]], providers=tmp_path / "none.json")
