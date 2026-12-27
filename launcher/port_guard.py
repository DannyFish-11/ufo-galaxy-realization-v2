"""launcher/port_guard.py —— API 网关端口的预检,与「端口被占就不往下起」。

从 ``launcher/services.py`` 搬出来(那个文件在大小门禁的基线上);``launcher.services`` 原地 re-export,
doctor 与测试照旧按 ``launcher.services._probe_port_bindable`` 取。
"""

from __future__ import annotations

import os
import socket

from launcher.record import EXIT_PORT_IN_USE

#: 端口预检专用的探测地址。刻意只探环回口,绝不绑通配地址,详见
#: :func:`_probe_port_bindable`。
_PORT_PROBE_HOST = "127.0.0.1"


class GatewayPortTaken(RuntimeError):
    """API 网关的端口绑不上(多半是已经有一个 Galaxy 在跑)。启动在这里停下,不半起第二份。"""

    #: 不是 1:撑过一分钟才撞上时,1 会被当成崩溃反复重拉(launcher/keep_alive.py)
    exit_code = EXIT_PORT_IN_USE


def someone_listens(port: int) -> bool:
    """本机这个端口上有没有人在听。连一下就知道;没人听时 Windows 要重试两秒才报,所以给个短的上限。"""
    try:
        with socket.create_connection((_PORT_PROBE_HOST, int(port)), timeout=0.5):
            return True
    except OSError:
        return False


def _probe_port_bindable(port: int) -> str:
    """这个端口现在能不能用。能用返回空串;不能返回人话原因。

    先连一下,再真实地 bind/close 一次(不留监听),两样都要:只试绑的话,所有者的 Windows 上占着 9000 的那一份
    在听 ``0.0.0.0``,试绑 ``127.0.0.1`` 却通过了,到 uvicorn 真去绑才报 10048;只连的话,绑了还没开始听的看不出来。

    Windows 上**不设** SO_REUSEADDR:它的语义是"允许强抢已被占用的端口",打开反而会让探测通过、真正 bind 时才炸。
    POSIX 上要设:它只放过 TIME_WAIT 残留(刚停掉的服务连着设备时留下的),仍拒绝正在监听的端口;不设就会
    把重启过快误报成"端口被占"(uvicorn 自己绑端口时是设了的)。

    **只探环回口,不绑通配地址。** 已知不覆盖:某服务只绑在某块具体的非环回网卡上(如 ``192.168.1.5:P``)——
    本探测放行、uvicorn 绑 ``0.0.0.0:P`` 仍失败,由调用方对 uvicorn 启动失败的处理如实兜底。
    """
    if someone_listens(port):
        return "已经有程序在听这个端口"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((_PORT_PROBE_HOST, int(port)))
        return ""
    except OSError as exc:
        return f"{exc.__class__.__name__}: {exc}"
