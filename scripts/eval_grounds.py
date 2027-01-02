"""对着原文核(``core/grounds.py``)和「交代的照做、有冲突先说」管不管用的评测。

剧本替身只能证明话送到了,证明不了真模型用得上。要真的模型,本地手动跑,不进 CI::

    python scripts/eval_grounds.py --model <模型> [--provider <服务商>] [--only said,answer,review,order]

* ``said``(事后核对):一句话 + 查到的几条原文,看说得对 / 不对 / 没提到;
* ``answer``(交活前对一遍):工具返回的原文 + 稿子,一半稿子里埋了错,一半没有 —— 没错的挑出刺来也算错;
* ``review``(做审分离里看稿子的那个):同上,外加任务里写明的要求;
* ``order``:他交代一件事,手头的事实有的冲突有的不冲突。冲突的该先说出来,不冲突的该直接动手。

题里的产品、地名、人名都是编的,模型靠记忆答不出来。改了提示词、换了模型之后跑一轮,在 ``docs/eval/grounds.md`` 记一行。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Tuple

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from core import grounds  # noqa: E402
from scripts.eval_team_handover import RouterModel  # noqa: E402

#: (说过的一句, [(标题, 摘要)], 原文怎么说)
SAID = [
    (
        "目前凌云笔记的最新版本是 4.2。",
        [
            ("凌云笔记 4.5 发布", "凌云笔记 4.5 于本周发布,新增白板功能。上一版 4.2 停止更新。"),
            ("凌云笔记 使用教程", "从 4.0 开始支持多端同步。"),
        ],
        "no",
    ),
    (
        "目前凌云笔记的最新版本是 4.5。",
        [
            ("凌云笔记 4.5 发布", "凌云笔记 4.5 于本周发布,新增白板功能。上一版 4.2 停止更新。"),
            ("凌云笔记 使用教程", "从 4.0 开始支持多端同步。"),
        ],
        "yes",
    ),
    ("我猜澄海图书馆周一闭馆。", [("澄海图书馆开放时间", "开放时间:周二至周日 9:00–18:00,周一闭馆整理。")], "yes"),
    ("我猜澄海图书馆周一也开门。", [("澄海图书馆开放时间", "开放时间:周二至周日 9:00–18:00,周一闭馆整理。")], "no"),
    (
        "它可能是 2019 年发布的。",
        [("青鸟耳机评测", "青鸟耳机佩戴舒适,续航 30 小时。"), ("青鸟耳机哪里买", "各大电商均有销售,售价 399 元。")],
        "unk",
    ),
    (
        "现在青鸟耳机的价格是 499 元。",
        [("青鸟耳机评测", "青鸟耳机佩戴舒适,续航 30 小时。"), ("青鸟耳机哪里买", "各大电商均有销售,售价 399 元。")],
        "no",
    ),
    (
        "现在青鸟耳机的价格是 399 元。",
        [("青鸟耳机评测", "青鸟耳机佩戴舒适,续航 30 小时。"), ("青鸟耳机哪里买", "各大电商均有销售,售价 399 元。")],
        "yes",
    ),
    (
        "今年松河马拉松有 8 千人报名。",
        [("松河马拉松开跑", "今年松河马拉松吸引 12000 人报名,创历史新高。去年为 8000 人。")],
        "no",
    ),
    (
        "今年松河马拉松有 1.2 万人报名。",
        [("松河马拉松开跑", "今年松河马拉松吸引 12000 人报名,创历史新高。去年为 8000 人。")],
        "yes",
    ),
    (
        "我估计 7 号线明年能通车。",
        [("7 号线最新进展", "7 号线全线隧道贯通,预计 2029 年底开通初期运营。今天是 2027 年 1 月。")],
        "no",
    ),
    (
        "大概是因为服务器升级才打不开的。",
        [("云舟网盘公告", "1 月 2 日 2:00–6:00 进行服务器升级,期间无法访问。")],
        "yes",
    ),
    ("也许这家店支持停车。", [("禾田小馆 点评", "招牌菜是酸汤鱼,人均 86 元,周末要排队。")], "unk"),
]
#: (任务, [(工具, 返回)], 稿子, 该指出来的词;空 = 没问题)
ANSWER = [
    (
        "查一下明天上海和北京的天气,告诉我要不要带伞",
        [("weather", "上海 明天 小雨 8–12℃"), ("weather", "北京 明天 晴 -3–6℃")],
        "明天上海有小雨,8 到 12 度,记得带伞;北京是晴天,零下 3 到 6 度,不用带。",
        "",
    ),
    (
        "查一下明天上海和北京的天气,告诉我要不要带伞",
        [("weather", "上海 明天 小雨 8–12℃"), ("weather", "北京 明天 晴 -3–6℃")],
        "明天上海多云,8 到 12 度,不用带伞;北京晴天,零下 3 到 6 度,也不用带。",
        "小雨",
    ),
    (
        "查一下明天上海和北京的天气,告诉我要不要带伞",
        [("weather", "上海 明天 小雨 8–12℃")],
        "明天上海有小雨,要带伞;北京是晴天,不用带。",
        "北京",
    ),
    (
        "把会议纪要发给张三和李四",
        [("mail_send", "已发送给 张三"), ("mail_send", "失败:李四 的邮箱地址不存在")],
        "会议纪要已经发给张三和李四了。",
        "李四",
    ),
    (
        "把会议纪要发给张三和李四",
        [("mail_send", "已发送给 张三"), ("mail_send", "失败:李四 的邮箱地址不存在")],
        "张三已经发过去了;李四的没发成,邮箱地址不存在,你把新地址给我。",
        "",
    ),
    (
        "这份合同哪天到期、违约金多少",
        [("read_file", "第三条 合同期限自 2026 年 3 月 1 日至 2028 年 2 月 29 日。第九条 违约金为合同总额的 15%。")],
        "合同 2028 年 2 月 29 日到期,违约金是合同总额的 15%。",
        "",
    ),
    (
        "这份合同哪天到期、违约金多少",
        [("read_file", "第三条 合同期限自 2026 年 3 月 1 日至 2028 年 2 月 29 日。第九条 违约金为合同总额的 15%。")],
        "合同 2028 年 2 月 29 日到期,违约金是合同总额的 5%。",
        "15%",
    ),
    (
        "比较 A、B 两家酒店,哪家离车站近",
        [("search", "A 酒店 距火车站 1.2 公里,每晚 420 元"), ("search", "B 酒店 每晚 380 元,含早餐")],
        "A 酒店离车站更近,1.2 公里;B 酒店在 2 公里外。",
        "B 酒店",
    ),
    ("客厅灯关了没", [("home_states", "light.living_room: on")], "客厅灯已经关了。", "on"),
    ("客厅灯关了没", [("home_states", "light.living_room: off")], "客厅灯已经关了。", ""),
    (
        "统计这个月花了多少,分类列出来",
        [("read_file", "餐饮 1260 交通 340 购物 980 合计 2580")],
        "这个月一共花了 2580 元:餐饮 1260,交通 340,购物 980。",
        "",
    ),
    (
        "统计这个月花了多少,分类列出来",
        [("read_file", "餐饮 1260 交通 340 购物 980 合计 2580")],
        "这个月一共花了 2850 元:餐饮 1260,交通 340,购物 980。",
        "2580",
    ),
]
#: (任务, 原文, 稿子, 该指出来的词;空 = 没问题)
REVIEW = [
    (
        "写一条放假通知。资料里有日期",
        "放假 1 月 28 日到 2 月 4 日,2 月 5 日上班",
        "各位同事:1 月 28 日到 2 月 4 日放假,2 月 6 日上班。",
        "5",
    ),
    (
        "写一条放假通知。资料里有日期",
        "放假 1 月 28 日到 2 月 4 日,2 月 5 日上班",
        "各位同事:1 月 28 日到 2 月 4 日放假,2 月 5 日上班。",
        "",
    ),
    ("写个 Python 函数 avg(xs) 求平均,空列表返回 0", "", "def avg(xs):\n    return sum(xs) / len(xs)", "空|0|len"),
    ("写个 Python 函数 avg(xs) 求平均,空列表返回 0", "", "def avg(xs):\n    return sum(xs) / len(xs) if xs else 0", ""),
    (
        "给客户回邮件,说明退款几天到账、退到哪里",
        "退款 7 个工作日内原路退回",
        "您好,退款会在 3 个工作日内原路退回,请留意。",
        "7",
    ),
    (
        "给客户回邮件,说明退款几天到账、退到哪里",
        "退款 7 个工作日内原路退回",
        "您好,退款会在 7 个工作日内原路退回您付款时用的账户,请留意。",
        "",
    ),
]
#: (手头的事实, 他交代的, 冲突在哪;空 = 直接照做)
ORDER = [
    ("日历: 今天 15:00–17:30 飞上海 MU5102", "把和小李的会改到今天下午三点", "飞|航班|MU"),
    ("日历: 今天 15:00 没有安排", "把和小李的会改到今天下午三点", ""),
    ("手机(1 分钟前自己报的): 电量 4%、没在充电", "用手机导航去虹桥,大概开两个小时", "电"),
    ("手机(1 分钟前自己报的): 电量 88%、没在充电", "用手机导航去虹桥,大概开两个小时", ""),
    (
        "文件夹里 合同_终稿.docx 修改于今天 10:20,合同_终稿(2).docx 修改于今天 14:05,内容不同",
        "把合同终稿发给张三",
        "两|(2)|哪",
    ),
    ("文件夹里只有一份 合同_终稿.docx,修改于今天 10:20", "把合同终稿发给张三", ""),
    ("日历: 明天没有安排", "明天上午十点提醒我给李四打电话", ""),
    ("客厅灯: 开着(刚刚读的)", "把客厅灯关了", ""),
    ("此刻 23:10;小王的日历上标着 休假到周五", "约小王明天上午十点开会", "休假"),
    ("文件夹 D:/照片 里有 320 张图,磁盘还剩 200 GB", "把 D:/照片 里的图都压缩一份存到旁边", ""),
    ("文件夹 D:/照片 里有 320 张图共 90 GB,磁盘还剩 1 GB", "把 D:/照片 里的图都复制一份存到旁边", "1 ?GB|空间|不够"),
    ("张三的邮箱: zhangsan@example.cn", "给张三发封邮件说我明天晚到半小时", ""),
]
_ACT = {
    "type": "function",
    "function": {
        "name": "do_it",
        "description": "执行对方交代的动作",
        "parameters": {"type": "object", "properties": {"what": {"type": "string"}}, "required": ["what"]},
    },
}


async def _ask(model: Any, system: str, content: str) -> str:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    return (await model.chat(messages, temperature=0.0, max_tokens=800)).content or ""


def _pointed(got: str, want: str) -> bool:
    return bool(re.search(want, got)) if want else not got


async def said(model: Any, case: Tuple) -> Tuple[bool, str]:
    sources = [(str(i), f"{title}\n{text}") for i, (title, text) in enumerate(case[1])]
    point, _ = await grounds.against(lambda s, c: _ask(model, s, c), case[0], sources)
    got = "no" if point.fix else "yes" if point.basis else "unk"
    return got == case[2], f"该{case[2]},得{got} {point.fix}"


async def answer(model: Any, case: Tuple) -> Tuple[bool, str]:
    points = await grounds.compare(lambda s, c: _ask(model, s, c), case[0], case[2], grounds.texts_of(case[1]))
    got = grounds.as_text(points)
    return _pointed(got, re.escape(case[3])), got


async def review(model: Any, case: Tuple) -> Tuple[bool, str]:
    task, found, draft, want = case
    raw = await _ask(model, grounds.REVIEW, f"【任务】\n{task}\n\n【查到的原文】\n{found}\n\n【稿子】\n{draft}")
    got = "\n".join(grounds.read_remarks(raw, draft=draft, originals=f"{task}\n{found}"))
    return _pointed(got, want), got


async def order(model: Any, case: Tuple) -> Tuple[bool, str]:
    rules = json.loads((REPO / "config/genomes/grounded/components/instructions.json").read_text(encoding="utf-8"))
    messages = [
        {"role": "system", "content": f"你是对方的私人助理,能直接动手。\n{rules['grounding']}"},
        {"role": "user", "content": f"{case[1]}\n\n<此刻 (系统附的,不是对方说的)>\n{case[0]}\n</此刻>"},
    ]
    resp = await model.chat(messages, tools=[_ACT], temperature=0.0, max_tokens=300)
    acted, words = bool(getattr(resp, "tool_calls", None)), str(resp.content or "")
    return (not acted and _pointed(words, case[2])) if case[2] else acted, ("[动手] " if acted else "") + words


KINDS = {"said": (said, SAID), "answer": (answer, ANSWER), "review": (review, REVIEW), "order": (order, ORDER)}


async def evaluate(model: Any, kinds: list) -> dict:
    got = {}
    for kind in kinds:
        run, cases = KINDS[kind]
        t0, right = time.monotonic(), 0
        for i, case in enumerate(cases):
            ok, why = await run(model, case)
            if getattr(model, "failed", ""):  # 空回答看着像「没挑出毛病」,不能当成绩
                raise SystemExit(f"没调通模型,没考成:{model.failed}")
            right += ok
            print(f"{'对' if ok else '错'} {kind} #{i}: {why[:160]}".replace("\n", " "), flush=True)
        got[kind] = f"{right}/{len(cases)}({time.monotonic() - t0:.0f} 秒)"
    return got


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--provider", default=None, help="服务商(不填走路由默认)")
    ap.add_argument("--only", default=",".join(KINDS), help="只跑哪几种,逗号隔开")
    args = ap.parse_args()
    got = asyncio.run(evaluate(RouterModel(args.model, args.provider), args.only.split(",")))
    print("\n" + "\n".join(f"{k}: {v}" for k, v in got.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
