"""几个 Agent 之间怎么交东西:交什么、往下传什么、合的时候怎么掂量、用什么语言。

六种协作方式共用这一份(:mod:`core.agent_team`)。每一条都对着一种已经有人量过的丢法:

- 只交结论,只有一个人知道的事实就丢了(HiddenBench,arXiv 2505.11556:先亮出关键事实和疑点再下结论,三个模型的
  正确率从 4%–17% 到 73%–80%)→ :data:`HAND_OVER`、:data:`WEIGH`
- 一站一站转述,走样会越积越多(arXiv 2502.20258)→ :data:`PASS_ON`:关键事实由代码原样带给后面每一站,不靠转述
- 中间换一种语言会掉(arXiv 2609.15079:强制用英文交流,中文题的准确率掉约 28 个百分点)→ :data:`SPEAK`
- 审核者不记得自己上一轮要求过什么,就查不出漏改的 → :func:`review_again`
- 传得越多不等于越好(arXiv 2505.23352)→ 往下带的只有事实,不是每一站的全文
"""

from __future__ import annotations

import re
from typing import List, Tuple

#: 互相交流用什么语言。转述和翻译最容易丢的是名字、数字和原话。
SPEAK = "用原始任务里用户说的那种语言写,别换成别的语言;人名、数字、代码、链接、专有名词和关键原话照抄,不翻译、不改写。"

#: 交卷时要写清的几样。只交一句结论,综合的人看不出谁说得准。
HAND_OVER = (
    "交卷时写清:① 结论;② 最关键的一两条依据、从哪来的,尤其是只有你查到的;"
    f"③ 有什么可能说明这个结论不对;④ 没查到、没把握的。{SPEAK}"
)

#: 综合时怎么掂量。只数谁说的人多,会把只有一个人查到的关键事实丢掉。
WEIGH = (
    "先看每个人独有的事实:只有一个人提到的也可能是关键。说法冲突时看谁的依据硬,不看谁人多,并说明分歧。"
    f"依据不足、没人查到的照实说没把握,不要补。{SPEAK}"
)

_MARK = "【往下传】"
_MARK_RE = re.compile(r"^[ \t#*]*【往下传】[*: :]*", re.MULTILINE)
#: 某一站没按格式写时,带它原文的开头这么多字。
_CLIP = 1200

#: 流水线里不是最后一站的,交活时在末尾附上这一段。
PASS_ON = (
    f"写完后另起一行写「{_MARK}」,下面逐条列出后面几站一定用得到的:查到的事实和出处、用户的硬性要求、"
    f"还没把握的。只列事实,不超过 8 条。这一段会原样带给后面每一站。{SPEAK}"
)


def review_again(asked: List[str]) -> str:
    """复审时先交代自己前几轮提过什么(``asked`` 按轮次);第一轮为空。不带的话审核者每轮都像头一回看,漏改的查不出来。"""
    if not asked:
        return ""
    said = "\n\n".join(f"第 {i} 轮:\n{x}" for i, x in enumerate(asked, 1))
    return (
        f"你前几轮提过的意见:\n{said}\n\n先逐条核对改到位没有,前面改好的有没有又改坏;没改到位的写进 feedback。"
        "新问题只提真正影响结果的,不要每轮换一批小毛病。\n\n"
    )


def split_facts(text: str) -> Tuple[str, str]:
    """一站的产出 →(正文, 要往下传的事实)。没写那一段时事实为空。"""
    marks = list(_MARK_RE.finditer(text or ""))
    if not marks:
        return (text or "").strip(), ""
    return text[: marks[-1].start()].strip(), text[marks[-1].end() :].strip()


def facts_so_far(done: List[Tuple[str, str]]) -> str:
    """更早几站(名字, 产出)留下的事实。紧挨着的上一站不用放进来:它的产出本来就整份交过去。"""
    said = []
    for name, output in done:
        body, facts = split_facts(output)
        if not facts:
            facts = body[:_CLIP] + ("……" if len(body) > _CLIP else "")
        if facts:
            said.append(f"「{name}」:\n{facts}")
    return "更早几站留下的事实(原样):\n" + "\n\n".join(said) + "\n\n" if said else ""


__all__ = ["HAND_OVER", "PASS_ON", "SPEAK", "WEIGH", "facts_so_far", "review_again", "split_facts"]
