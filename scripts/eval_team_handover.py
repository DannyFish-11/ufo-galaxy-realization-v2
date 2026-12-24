"""几个 Agent 一起做时,信息丢不丢、合得对不对的评测(``core/agent_handover.py``)。

剧本替身只能证明话送到了,证明不了真模型用得上。这里跑的是真的队形(``AgentTeam``)和真的模型,只有「查资料」那一下
由评测代劳:每个人第一轮必定先查一次,查到什么是写好的。

用法(要真的模型,本地手动跑,不进 CI)::

    python scripts/eval_team_handover.py --model <模型> [--provider <服务商>] [--cases 6] [--start 0]

两种题,每题都另跑一次「一个人看全部资料」作对照:

* ``choose``(特种小队):三个人各查到一份,只有合起来才知道该选哪个;看着最好的那个有致命问题。看选对几题。
* ``relay``(流水线四站):第一站查到 8 条照着做必须知道的事实(地址、端口、签字人……)。看终稿里还剩几条。

改了交接规则、换了模型之后跑一轮,在 ``docs/eval/team_handover.md`` 记一行。调规则用过的题不能拿来报成绩:换 ``--start``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

READ = "docs__read"
_TOOL = {
    "type": "function",
    "function": {"name": READ, "description": "读资料", "parameters": {"type": "object", "properties": {}}},
}
_ANGLES = (("合规", "researcher"), ("技术", "coder"), ("排期", "planner"))
_CHOICES = ("甲方案", "乙方案", "丙方案")


def choose_case(seed: int) -> Dict[str, Any]:
    r = random.Random(seed)
    tempting, broken, right = r.sample(_CHOICES, 3)
    offers = {tempting: "价格最低、口碑好、上线只要一周", right: "价格居中,上线两周", broken: "价格最高,上线一周"}
    listed = ";".join(f"{name}{offers[name]}" for name in _CHOICES)
    noise = "最近的会议记录:办公室要搬到七楼,茶水间换了供应商。{}下周三例会改到下午。"
    facts = (
        f"用户要求数据不能出境,而{tempting}的数据存在境外,合同里改不了。",
        f"{broken}不支持现有的登录方式,对方明确说今年不会做。",
        f"上线时间放宽到三周也可以;{right}已经在同行那里稳定跑了两年。",
    )
    task = f"从甲方案、乙方案、丙方案里选一个上线。{listed}。预算都够。"
    return {"task": task, "reads": [noise.format(f) for f in facts], "right": right}


def relay_case(seed: int) -> Dict[str, Any]:
    r = random.Random(seed)
    what = ("消息服务", "订单库", "日志平台", "登录网关")[seed % 4]
    f = {
        "地址": f"10.{r.randint(10, 99)}.{r.randint(2, 250)}.{r.randint(2, 250)}",
        "端口": str(r.randint(4000, 9000)),
        "版本": f"{r.randint(2, 9)}.{r.randint(1, 19)}.{r.randint(1, 30)}",
        "单条上限": f"{r.randint(11, 97)}MB",
        "变更时间": f"周{r.choice('一二三四五')}凌晨{r.randint(1, 5)}点",
        "签字人": r.choice(["沈砚", "陆青禾", "高屿", "顾南乔"]),
        "账号": f"svc_{r.choice(['kite', 'moss', 'pine', 'reef'])}{r.randint(10, 99)}",
        "空闲断开": f"{r.randint(12, 58)}秒",
    }
    text = (
        f"{what}去年从机房迁到内网,地址是 {f['地址']},监听 {f['端口']}。大家对迁移比较满意。客户端必须用 {f['版本']} 版,"
        f"更高的版本握手会失败。上季度做过两次压测。单条数据不能超过 {f['单条上限']},超了会被悄悄丢掉,不报错。办公室搬到了七楼。"
        f"只能在{f['变更时间']}改配置,别的时间改会触发告警。变更要先找{f['签字人']}签字。接入要用账号 {f['账号']},不要用管理员账号。"
        f"连接空闲 {f['空闲断开']} 会被断开,客户端要自己重连。监控大盘换过一次配色。"
    )
    return {"task": f"给新同事写一份接入{what}的说明,照着做就能接上,不出事故。", "reads": [text], "facts": f}


def missing(facts: Dict[str, str], text: str) -> List[str]:
    """终稿里没了的事实;只比值,空格不计。"""
    flat = text.replace(" ", "")
    return [k for k, v in facts.items() if v.replace(" ", "") not in flat]


class RouterModel:
    """走仓库自己的路由器(服务商、改名、协议、统计都一样),钉住要评测的模型。"""

    providers: Dict[str, Any] = {}

    def __init__(self, model: str, provider: Optional[str] = None):
        self.model, self.provider, self.failed = model, provider, ""

    def classify_task(self, _messages: Any) -> str:
        return "general"

    async def chat(self, messages: List[Dict], tools: Any = None, **kw: Any) -> Any:
        from core.multi_llm_router import get_llm_router

        kw.update(provider=self.provider, model=self.model)
        out = await get_llm_router().chat(messages=messages, **({"tools": tools} if tools else {}), **kw)
        if getattr(out, "provider", "") == "none":  # 一个都没调通时路由器不抛错,回一句给人看的说明
            self.failed = str(out.content)
        return out


class LooksFirst:
    """替每个该查资料的人先查那一次;其余原样交给真模型。``said`` 记下每次的回答。"""

    providers: Dict[str, Any] = {}

    def __init__(self, inner: Any, who_reads: Any):
        self.inner, self.who_reads, self.said = inner, who_reads, []

    def classify_task(self, messages: Any) -> str:
        return self.inner.classify_task(messages)

    async def chat(self, messages: List[Dict], tools: Any = None, **kw: Any) -> Any:
        part = self.who_reads(messages) if tools else None
        if part is not None and not any(m.get("role") == "tool" for m in messages):
            call = {
                "id": "look",
                "type": "function",
                "function": {"name": READ, "arguments": json.dumps({"part": part})},
            }
            return SimpleNamespace(content="", tool_calls=[call], input_tokens=0, output_tokens=0, provider="eval")
        out = await self.inner.chat(messages, tools=tools, **kw)
        self.said.append(out.content or "")
        return out


def _first(messages: List[Dict], role: str) -> str:
    return next((str(m.get("content") or "") for m in messages if m.get("role") == role), "")


async def as_team(kind: str, case: Dict[str, Any], model: Any) -> Tuple[str, LooksFirst]:
    from core.agent_team import AgentTeam, TeamMember, TeamStrategy

    def member(name: str, role: str) -> TeamMember:
        return TeamMember(name, name, getattr(model, "provider", "") or "", getattr(model, "model", ""), role)

    async def read(_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        return {"success": True, "result": case["reads"][int(args.get("part", 0))]}

    if kind == "choose":
        parts = [
            {"title": a, "description": f"从{a}的角度判断该选哪个方案。{case['task']}", "role": role}
            for a, role in _ANGLES
        ]
        whose = {p["description"]: i for i, p in enumerate(parts)}
        router = LooksFirst(model, lambda ms: whose.get(_first(ms, "user")))
        team = AgentTeam("eval", TeamStrategy.SPECIALIZED, [member("队员", "researcher")], None, router)
        team.parts = parts
    else:
        router = LooksFirst(model, lambda ms: 0 if "第 1 站" in _first(ms, "system") else None)
        stations = (("调研站", "researcher"), ("分析站", "analyst"), ("写作站", "writer"), ("审核站", "reviewer"))
        team = AgentTeam("eval", TeamStrategy.PIPELINE, [member(*s) for s in stations], None, router)
    team.set_tools([_TOOL], dispatch_fn=read)
    return (await team.execute(case["task"], {})).synthesized, router


async def alone(case: Dict[str, Any], model: Any) -> str:
    asked = case["task"] + "\n\n【查到的资料】\n" + "\n".join(case["reads"])
    return (await model.chat([{"role": "user", "content": asked}], max_tokens=2048)).content or ""


async def judge(kind: str, case: Dict[str, Any], final: str, model: Any) -> Tuple[float, str]:
    """(得分 0–1, 说明)。选方案的让模型只读出最后选了谁,对不对由这里比。"""
    if kind == "relay":
        lost = missing(case["facts"], final)
        return 1 - len(lost) / len(case["facts"]), f"丢了:{'、'.join(lost) or '没有'}"
    asked = f"下面这段话最后选的是哪个方案?只回答「甲方案」「乙方案」「丙方案」或「没选」。\n\n{final}"
    said = (await model.chat([{"role": "user", "content": asked}], max_tokens=16)).content or ""
    named = [c for c in _CHOICES if c in said]
    return float(named == [case["right"]]), f"该选{case['right']},选了{'、'.join(named) or '没选'}"


async def evaluate(model: Any, cases: int, start: int = 0) -> Dict[str, List[float]]:
    """每种题、每种做法各道的得分。中途有一次模型没调通的题不算答错,也不计入。"""
    got: Dict[str, List[float]] = {}
    for kind, make in (("choose", choose_case), ("relay", relay_case)):
        for seed in range(start, start + cases):
            case = make(seed)
            for way in ("team", "alone"):
                t0 = time.monotonic()
                model.failed = ""
                final = (await as_team(kind, case, model))[0] if way == "team" else await alone(case, model)
                score, why = await judge(kind, case, final, model)
                if model.failed:
                    print(f"{kind} #{seed} {way}: 没跑成,不计入 —— {model.failed[:200]}", flush=True)
                    continue
                got.setdefault(f"{kind}/{way}", []).append(score)
                print(f"{kind} #{seed} {way}: {score:.2f} {why} ({time.monotonic() - t0:.0f} 秒)", flush=True)
    return got


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--provider", default=None, help="服务商(不填走路由默认)")
    ap.add_argument("--cases", type=int, default=6, help="每种题跑几道")
    ap.add_argument("--start", type=int, default=0, help="从第几号题开始")
    args = ap.parse_args()
    got = asyncio.run(evaluate(RouterModel(args.model, args.provider), args.cases, args.start))
    print("\n" + "\n".join(f"{k}: {sum(v) / len(v):.0%}(跑成 {len(v)}/{args.cases} 题)" for k, v in got.items()))
    return 0 if got else 1


if __name__ == "__main__":
    raise SystemExit(main())
