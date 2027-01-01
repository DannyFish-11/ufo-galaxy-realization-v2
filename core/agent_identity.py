"""core/agent_identity.py — 智能体自己是谁,和它此刻跑在哪台电脑上无关。

设备配对时认的是「我的智能体」,不是「某台电脑」:换一台电脑、带着数据目录过去,还是同一个。

* 名字(:func:`agent_id`)由签令牌的那把主密钥推出来,不另存一份。密钥在数据目录里(``core/capability_token.py``),
  对端信任簿、内网身份(``core/tailnet_node.py``)也在 —— 数据目录在哪,它就在哪,设备不用重新配对。
* 设备在局域网里找到一台报这个名字的电脑,先让它证明(:func:`prove`)再把令牌交过去:名字谁都能报,证明只有
  持有那把密钥的做得出来。

同一份数据目录同时在两台电脑上跑时,两边是同一个名字,设备连上哪台算哪台 —— 这里不裁决谁说了算
(见 docs/AGENT_MOVES_HOUSE_PLAN.md 第 7 件)。
"""

from __future__ import annotations

import hashlib
import hmac

from core.capability_token import _b64e, _mesh_secret, _sign

#: 证明里带着这一句,别处签的东西拿来冒充不了它。
_PURPOSE = b"galaxy-agent-proof:"


def agent_id() -> str:
    """12 位十六进制,看得见、不保密。"""
    return hmac.new(_mesh_secret(), b"galaxy-agent-id", hashlib.sha256).hexdigest()[:12]


def network_name() -> str:
    """它在内网里的名字。"""
    return f"galaxy-agent-{agent_id()[:6]}"


def prove(claims: str, nonce: str, host: str) -> str:
    """设备交来令牌里不保密的那一段(``claims``)、一串随机数和它正在拨的地址,回一个只有签过那枚令牌的才算得出的数。

    设备用自己令牌里的签名核对,令牌本身不离开设备。对着编出来的 ``claims`` 也会给答案:从答案倒推不出签名,没有用。
    ``host`` 不是这台电脑的地址时不答(空串):不然别人把设备的问题转过来问一声,就能拿着答案冒充。
    """
    if not _is_here(host):
        return ""
    said = _PURPOSE + f"{nonce}@{host}".encode("utf-8")
    return _b64e(hmac.new(_sign(claims).encode("ascii"), said, hashlib.sha256).digest())


def _is_here(host: str) -> bool:
    from core.lan_address import is_this_computer
    from core.tailnet_node import get_tailnet_node

    return is_this_computer(host) or (bool(host) and host == get_tailnet_node().ip)
