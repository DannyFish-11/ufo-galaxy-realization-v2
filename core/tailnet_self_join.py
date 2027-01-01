"""core/tailnet_self_join.py — 这台电脑自己加入 tailnet,不用人去敲 ``tailscale up``。

为什么默认自动加入
==================
智能体和网关都跑在这台电脑上,它是整个 tailnet 的中心:手表出门直连连的就是它的
100.x 地址。配好了 headscale 却忘了让电脑自己加入,结果是"钥匙发了、手表进网了、
却找不到电脑"—— 而这一步本来就不需要人做任何判断。

所以:配了 headscale(``GALAXY_HEADSCALE_URL`` + ``GALAXY_HEADSCALE_API_KEY``)、
又还没加入时,网关启动时给自己签一把一次性钥匙,
起自带的内网节点;没有自带程序的系统执行 ``tailscale up --login-server=<headscale> --authkey=<钥匙>``。
``GALAXY_HEADSCALE_AUTOJOIN=0`` 可以关掉。

没有自己的服务器:用 Tailscale 官方账号
======================================
没配 headscale 时会合点用 Tailscale 官方的(个人免费)。没有钥匙可签,要人在浏览器里登录一次,之后凭存下的身份:
邀请手机、或者有人明确要时才去要登录(:func:`ensure_joined` 的 ``sign_in``),登录页由这台电脑打开,网址也说在对话里。
登录过的,启动时自己连上;登录过期了(官方默认 180 天)再说一次。设备那边见 :func:`way_in_for`。

不替你做的事
============
* **已经登录到别的控制服务器**(比如官方 Tailscale)时不动它 —— 那是你自己的选择,
  改掉它会把这台机器从另一个网里拿出来。如实报 ``joined_elsewhere``。
* **没装 Tailscale 客户端**时不去装,用仓库自带的内网节点(``core/tailnet_node.py``):不要管理员权限,
  客户端登录在别处也不用动它。这个系统没有自带程序时才报 ``no_tailscale`` 并给出安装地址。
* **权限不够**(Linux 上 ``tailscale up`` 通常要 root)时不提权,给出一条可以直接
  复制去执行的命令(钥匙 10 分钟内有效)。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import webbrowser
from typing import Any, Callable, Dict, List, Optional

from core import tailnet_node
from core.headscale_join import (
    OFFICIAL_URL,
    JoinUnavailable,
    issue_join_key,
    join_status,
    uses_official_account,
)

logger = logging.getLogger("Galaxy.TailnetSelfJoin")

Runner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]

#: Tailscale 官方的登录页。设备请这台电脑代开网页时只认这个。
SIGN_IN_PAGE = "https://login.tailscale.com/"

#: ``tailscale up`` 最多等多久。加入本身几秒;超过这个时间多半是卡在交互式登录上。
UP_TIMEOUT_S = 60

#: 启动时最多等自带的节点多久。没等到它也接着连,连上了 ``TailscaleManager`` 会看到 —— 不拖慢启动。
STARTUP_WAIT_S = 3

#: 还没登录 Tailscale 时告诉人怎么办。
HOW_TO_SIGN_IN = "在对话里说「我要让手机、手表出门也能连」,登录页会自己打开"

#: 电脑刚开、自带的节点还在连时就有设备来配对:等它这么久,免得那台设备配成了只能在家用。
GATE_WAIT_S = 8


def autojoin_enabled() -> bool:
    return os.getenv("GALAXY_HEADSCALE_AUTOJOIN", "1").strip().lower() not in ("0", "false", "no", "off")


def _run(cmd: List[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(  # noqa: S603
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=UP_TIMEOUT_S
    )


def this_hostname() -> str:
    """在 tailnet 里的名字:是智能体的,不是这台电脑的 —— 内网身份跟着数据目录走,换了电脑还是这个名字、这个地址。"""
    from core.agent_identity import network_name

    return network_name()


def _norm(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def current_state(run: Runner = _run) -> Dict[str, Any]:
    """这台电脑此刻在不在 tailnet 里、在谁的 tailnet 里。不改任何东西。"""
    node = tailnet_node.get_tailnet_node()
    if node.running:
        ips = [node.ip] if node.ip else []
        return {"state": "running" if ips else "logged_out", "ips": ips, "control_url": node.control_url}
    if shutil.which("tailscale") is None:
        return {"state": "no_tailscale"}
    try:
        st = json.loads(run(["tailscale", "status", "--json"]).stdout or "{}")
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"state": "unknown"}
    backend = str(st.get("BackendState", ""))
    ips = list((st.get("Self") or {}).get("TailscaleIPs") or [])
    control = ""
    try:
        prefs = json.loads(run(["tailscale", "debug", "prefs"]).stdout or "{}")
        control = str(prefs.get("ControlURL", ""))
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return {"state": "running" if backend == "Running" else "logged_out", "ips": ips, "control_url": control}


def _upstream() -> str:
    from core.electron_launch_guard import resolve_gateway_port
    from core.gateway_tls import tls_paths

    return f"{'https' if tls_paths() else 'http'}://127.0.0.1:{resolve_gateway_port()}"


def _join_by_ourselves(url: str, issue: Callable[..., Any], wait_s: float) -> Dict[str, Any]:
    """用自带的节点加入,钥匙自己签。"""

    def key() -> str:
        try:
            return issue().auth_key
        except JoinUnavailable as exc:
            raise RuntimeError(f"签不出加入钥匙:{exc.reason}。{exc.how_to_fix}") from exc

    node = tailnet_node.get_tailnet_node()
    node.start(url, _upstream(), this_hostname(), wait_s, key=key)
    return _outcome(url)


def _outcome(url: str) -> Dict[str, Any]:
    """自带的节点此刻怎么样。"""
    node = tailnet_node.get_tailnet_node()
    if node.ip:
        return {"state": "joined", "detail": "已在内网里(自带节点)", "ips": [node.ip], "how_to_fix": ""}
    if node.login_url:
        return {
            "state": "needs_login",
            "detail": "等人在浏览器里登录 Tailscale",
            "how_to_fix": f"在浏览器里打开 {node.login_url} 登录 Tailscale",
            "login_url": node.login_url,
        }
    if node.error:
        return {
            "state": "failed",
            "detail": f"自带的内网节点没连上:{node.error}",
            "how_to_fix": f"确认这台电脑能访问 {url};它会自己接着试",
        }
    return {"state": "joining", "detail": "自带的内网节点正在连", "how_to_fix": "不用管,连上就能用"}


def _ask_to_sign_in(url: str, open_page: bool) -> None:
    """请人登录 Tailscale;``url`` 为空是登录好了。"""
    from core.device_onboarding.conversation import announce_soon

    if not url:
        announce_soon(
            "这台电脑登录好 Tailscale 了。手机连着这台电脑时,在它的「跨设备」页点「去登录」,用同一个账号,出门也能连;手表在「设置」里点「出门也能连」。"
        )
        return
    opened = open_page and webbrowser.open(url)
    announce_soon(
        f"想让手机、手表出门也连得上,这台电脑要登录一次 Tailscale(免费)。{'登录页已经在浏览器里打开,没看到就打开' if opened else '请在浏览器里打开'}"
        f"这个网址:{url}"
    )


def _join_official(run: Runner, issue: Callable[..., Any], wait_s: float, sign_in: bool) -> Dict[str, Any]:
    """用 Tailscale 官方账号。``sign_in``:没登录过就去请人登录(平时启动不请)。填了管理密钥就自己签钥匙进去,不用登录。"""
    node = tailnet_node.get_tailnet_node()
    has_key = join_status()["configured"]
    if not node.running:
        cur = current_state(run)
        if cur["state"] == "running":
            return {"state": "joined", "detail": "装的 Tailscale 客户端在线", "ips": cur["ips"], "how_to_fix": ""}
        if not tailnet_node.available():
            return {
                "state": "not_configured",
                "detail": "这个系统没有自带的内网节点",
                "how_to_fix": "安装 Tailscale 客户端并登录:https://tailscale.com/download",
            }
        if not sign_in and not has_key and not node.has_identity(OFFICIAL_URL):
            return {"state": "not_configured", "detail": "这台电脑没登录 Tailscale", "how_to_fix": HOW_TO_SIGN_IN}
        if has_key:
            return _join_by_ourselves(OFFICIAL_URL, issue, wait_s)
    waiting = node.login_url
    node.start(OFFICIAL_URL, _upstream(), this_hostname(), wait_s, on_login=lambda url: _ask_to_sign_in(url, sign_in))
    if sign_in and waiting:  # 早就在等登录了,又问一次:再把登录页打开一遍
        _ask_to_sign_in(waiting, True)
    return _outcome(OFFICIAL_URL)


def ensure_joined(
    *,
    run: Runner = _run,
    issue: Callable[..., Any] = issue_join_key,
    wait_s: float = UP_TIMEOUT_S,
    sign_in: bool = False,
) -> Dict[str, Any]:
    """确保这台电脑在内网里。返回 ``{state, detail, how_to_fix, ...}``。"""
    status = join_status()
    if uses_official_account():
        return _join_official(run, issue, wait_s, sign_in)
    if not status["configured"]:
        return {"state": "not_configured", "detail": "没配 headscale", "how_to_fix": status["how_to_fix"]}
    url = status["control_url"]

    cur = current_state(run)
    in_ours = cur["state"] == "running" and _norm(cur.get("control_url", "")) in ("", _norm(url))
    if not in_ours and tailnet_node.available():
        return _join_by_ourselves(url, issue, wait_s)
    if cur["state"] == "no_tailscale":
        return {
            "state": "no_tailscale",
            "detail": "这台电脑没装 Tailscale 客户端",
            "how_to_fix": "安装 Tailscale 客户端:https://tailscale.com/download(装完重启网关即可自动加入)",
        }
    if cur["state"] == "running":
        if in_ours:
            return {"state": "joined", "detail": "已在自建 tailnet 里", "ips": cur.get("ips", []), "how_to_fix": ""}
        return {
            "state": "joined_elsewhere",
            "detail": f"这台电脑已登录到另一个控制服务器({cur.get('control_url')}),不去动它",
            "how_to_fix": f"确实要换到自建的:tailscale logout 后重启网关,或手动 tailscale up --login-server={url}",
            "ips": cur.get("ips", []),
        }

    try:
        grant = issue()
    except JoinUnavailable as exc:
        return {"state": "failed", "detail": f"签不出加入钥匙:{exc.reason}", "how_to_fix": exc.how_to_fix}

    cmd = [
        "tailscale",
        "up",
        f"--login-server={url}",
        f"--authkey={grant.auth_key}",
        f"--hostname={this_hostname()}",
    ]
    try:
        res = run(cmd)
    except subprocess.TimeoutExpired:
        return {
            "state": "failed",
            "detail": f"tailscale up 超过 {UP_TIMEOUT_S} 秒没有完成",
            "how_to_fix": f"确认这台电脑能访问 {url}",
        }
    if res.returncode == 0:
        after = current_state(run)
        logger.info("这台电脑已加入自建 tailnet:%s", after.get("ips"))
        return {"state": "joined", "detail": "已自动加入自建 tailnet", "ips": after.get("ips", []), "how_to_fix": ""}

    err = (res.stderr or res.stdout or "").strip()
    manual = " ".join(cmd)
    if re.search(r"permission|access denied|operation not permitted|must be root|sudo|elevat", err, re.I):
        return {
            "state": "needs_admin",
            "detail": "tailscale up 需要管理员权限",
            "how_to_fix": f"用管理员身份执行(钥匙 10 分钟内有效,一次性):sudo {manual}",
        }
    return {"state": "failed", "detail": f"tailscale up 失败:{err[:300]}", "how_to_fix": f"手动执行:{manual}"}


async def autojoin_at_startup(
    *, run: Runner = _run, issue: Callable[..., Any] = issue_join_key
) -> Optional[Dict[str, Any]]:
    """启动时让这台电脑自己入网。网关 lifespan 与桌面启动器共用这一处。

    为什么要两个入口都调
    ====================
    桌面版由启动器自己建 FastAPI 应用并挂上 ``/ws/device/{id}``,**不跑**网关的 lifespan
    —— 只写在 lifespan 里的自动入网,桌面版永远等不到。结果是「钥匙发了、手表进网了、
    电脑不在网里」。

    返回 ``ensure_joined`` 的结果;开关关着(``GALAXY_HEADSCALE_AUTOJOIN=0``)返回 ``None``。
    没入成不抛异常、不挡启动,只留一条带处置的告警。
    """
    if not autojoin_enabled():
        return None
    result = await asyncio.to_thread(ensure_joined, run=run, issue=issue, wait_s=STARTUP_WAIT_S)
    if result["state"] not in ("joined", "joining", "needs_login", "not_configured"):
        logger.warning("这台电脑没能加入内网:%s 处置:%s", result["detail"], result["how_to_fix"])
    return result


def desktop_gate(*, run: Runner = _run) -> Optional[Dict[str, str]]:
    """配对要给设备发 tailnet 钥匙之前:这台电脑自己在不在那张网里。

    在 → 返回 ``None``(放行)。不在 → 返回 ``{reason, how_to_fix}``,形状与
    ``JoinUnavailable.to_dict()`` 相同,配对响应原样放进 ``tailnet_join_unavailable``。

    为什么要拦
    ==========
    钥匙只管「进网」。电脑自己不在网里时,手表拿着钥匙进了一张**空网**:headscale 里多了一个
    节点,手表却出门连不上中心 —— 而配对界面还显示成功。不发钥匙、直接说清「电脑还没入网」,
    比发一把没用的钥匙诚实,也少留一个没人用却能进网的凭证。

    查不出来(``tailscale status`` 没给出可解析的结果)时**放行**:拿不准就不替人拒绝,
    钥匙是一次性、10 分钟内有效的。
    """
    tailnet_node.get_tailnet_node().settle(GATE_WAIT_S)
    cur = current_state(run)
    state = cur["state"]
    if state == "unknown":
        return None
    url = join_status().get("control_url", "")
    if state == "running":
        if _norm(cur.get("control_url", "")) in ("", _norm(url)):
            return None
        why = f"智能体所在的电脑登录在另一个控制服务器({cur.get('control_url')}),不是手表要加入的那张网"
        fix = f"在电脑上换到自建的:tailscale logout 后重启网关,或 tailscale up --login-server={url}"
    elif state == "no_tailscale":
        why = "智能体所在的电脑没装 Tailscale 客户端"
        fix = (
            "重启网关让自带的内网节点加入;这个系统没有自带程序时安装 Tailscale 客户端:"
            "https://tailscale.com/download ,装完重启网关会自动加入"
        )
    elif tailnet_node.get_tailnet_node().running:
        why = "智能体所在的电脑还没连上自建 tailnet"
        fix = f"它在自己接着试,确认这台电脑能访问 {url}({tailnet_node.get_tailnet_node().error or '正在连'})"
    else:
        why = "智能体所在的电脑还没登录到自建 tailnet"
        fix = "网关启动时会自动加入(GALAXY_HEADSCALE_AUTOJOIN=1);现在可调 POST /api/v1/tailnet/join-this-computer 立刻加入"
    return {"reason": "desktop_not_on_tailnet", "how_to_fix": f"{why}。{fix}"}


def way_in_for(device_id: str) -> Dict[str, Any]:
    """App 里自带内网的设备,这台电脑现在怎么连:每条路的地址,和要不要用官方账号登录。随心跳回执给它。

    配对那一刻给的地址会过时:电脑可能后来才登录,也可能换了地址。别的设备用不着,返回空。
    """
    from core.agent_card import build_candidates, local_device_id
    from core.agent_identity import agent_id
    from core.electron_launch_guard import resolve_gateway_port

    if not _brings_its_own_node(device_id):
        return {}
    out: Dict[str, Any] = {
        "candidates": build_candidates(local_device_id(), resolve_gateway_port()),
        "agent_id": agent_id(),
    }
    if uses_official_account():
        out["sign_in"] = OFFICIAL_URL
    return {"payload": out}


def _brings_its_own_node(device_id: str) -> bool:
    from core.device_self import described
    from core.unified.device_manager import get_unified_device_manager

    device = get_unified_device_manager().get_device(device_id)
    return device is not None and (described(device.metadata).get("declares") or {}).get("tailnet") == "embedded"


def _name_of(device_id: str) -> str:
    from core.unified.device_manager import get_unified_device_manager

    device = get_unified_device_manager().get_device(device_id)
    return getattr(device, "device_name", "") or device_id


def sign_in_for(device_id: str, url: str) -> bool:
    """设备上没有浏览器(手表),请这台电脑替它打开登录页;人在页面上点一下确认才算数。"""
    from core.device_onboarding.conversation import announce_soon

    if not url.startswith(SIGN_IN_PAGE) or not _brings_its_own_node(device_id):
        logger.warning("没有替 %s 打开网页:不是登录页,或它没说自己带着内网", device_id)
        return False
    opened = webbrowser.open(url)
    announce_soon(
        f"「{_name_of(device_id)}」要登录 Tailscale,出门才连得上这台电脑。{'登录页已经在浏览器里打开,没看到就打开' if opened else '请在浏览器里打开'}"
        f"这个网址,用和电脑一样的账号点一下确认:{url}"
    )
    return True


def join_command_for(device_kind: str, grant: Any) -> Dict[str, str]:
    """给要加入的另一台设备的说明:能直接执行的命令,或者在 App 里怎么填。"""
    url = grant.control_url
    key = grant.auth_key
    if device_kind in ("android", "ios", "phone"):
        return {
            "how": "app",
            "steps": (
                "打开 Tailscale App → 右上角账户 → 使用自定义控制服务器/Use an alternate server → "
                f"填 {url} → 选择用 auth key 登录 → 粘贴下面的钥匙"
            ),
            "control_url": url,
            "auth_key": key,
        }
    cmd = f"tailscale up --login-server={url} --authkey={key}"
    return {"how": "command", "command": cmd if device_kind == "windows" else f"sudo {cmd}"}
