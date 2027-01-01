"""core/tailnet_node.py — 这台电脑自带的内网节点:不装 Tailscale 也能进自建内网。

程序在 ``tailnet/``(Tailscale 官方的用户态实现 tsnet):WireGuard 和 TCP/IP 都在它自己进程里,不用管理员权限,
不加网卡,和已经开着的 VPN 不打架。手机、手表 App 里带的是同一个核心。它只在内网那一侧监听网关的端口,进来的请求
带上对方的内网地址转给本机网关(``X-Forwarded-For``,uvicorn 默认认本机转来的),所以网关照样分得清本机和别的设备。

程序随仓库带着(``tailnet/bin/``,Windows x64);别的系统自己编一份放进去,见 ``tailnet/README.md``。
没有程序时照旧用系统里装的 Tailscale 客户端(``core/tailnet_self_join.py``)。

网关没了它就退(握着它的 stdin);它自己退了隔一会儿重起,节点身份存在数据目录,重起不用再要钥匙。
"""

from __future__ import annotations

import hashlib
import json
import logging
import lzma
import os
import platform
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("Galaxy.TailnetNode")

BIN_DIR = Path(__file__).resolve().parents[1] / "tailnet" / "bin"
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
FIRST_RETRY_S = 2.0
LAST_RETRY_S = 60.0


def _home() -> Path:
    return Path(os.getenv("GALAXY_DATA_DIR", "").strip() or os.path.join(os.getcwd(), "data")) / "tailnet"


#: 身份目录里的记号:这份身份真的进去过(登录到一半没登完也会留下身份文件)。
JOINED = "joined"


def _identity(control_url: str) -> Path:
    """每个会合服务器一份身份:换了服务器,旧的那份在新的上面不认。"""
    return _home() / f"node-{hashlib.sha256(control_url.encode()).hexdigest()[:8]}"


def _packed() -> Optional[Path]:
    machine = platform.machine().lower()
    name = f"galaxy-tailnet-{platform.system().lower()}-{_ARCH.get(machine, machine)}"
    return next((p for p in (BIN_DIR / name, BIN_DIR / f"{name}.xz") if p.is_file()), None)


def available() -> bool:
    """这台电脑有没有能用的自带程序。"""
    return _packed() is not None


def _program() -> Path:
    """能执行的那一份。压缩着带的先解开;文件名带内容摘要,换了版本就用新的,正在跑的旧文件也不碍事。"""
    packed = _packed()
    if packed is None:
        raise FileNotFoundError(f"{BIN_DIR} 里没有这个系统能用的程序")
    if packed.suffix != ".xz":
        return packed
    blob = packed.read_bytes()
    out = _home() / f"galaxy-tailnet-{hashlib.sha256(blob).hexdigest()[:12]}{'.exe' if os.name == 'nt' else ''}"
    if not out.is_file():
        for old in out.parent.glob("galaxy-tailnet-*"):
            try:
                old.unlink()
            except OSError:
                pass  # 旧的还在跑
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(out.name + ".part")
        part.write_bytes(lzma.decompress(blob))
        part.chmod(0o755)
        os.replace(part, out)
    return out


class TailnetNode:
    """那个子进程。:attr:`ip` 是它在内网里的地址,没连上时为 ``None``。"""

    def __init__(self) -> None:
        self.ip: Optional[str] = None
        self.control_url = ""
        self.error = ""
        #: 等人在浏览器里打开登录的网址;不用登录时为空
        self.login_url = ""
        #: 内网里的其它设备(它报上来的原样);还没报过时为 ``None``
        self.peers: Optional[List[Dict[str, Any]]] = None
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()
        self._told = threading.Event()
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def has_identity(self, control_url: str) -> bool:
        """以前加入过这个会合服务器的内网(再连不用钥匙)。"""
        return (_identity(control_url) / JOINED).is_file()

    def start(
        self,
        control_url: str,
        upstream: str,
        hostname: str,
        wait_s: float,
        *,
        key: Optional[Callable[[], str]] = None,
        on_login: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """起来并等到连上、要登录或报错,最多 ``wait_s`` 秒;返回连上没有。没连上也留着接着试。

        第一次怎么进:``key`` 签一把一次性钥匙(自建的会合服务器),或者 ``on_login`` 收到登录网址去请人登录
        (Tailscale 官方账号);登录好了再以空字符串叫它一次。
        """
        with self._lock:
            if not self.running:
                self.control_url, self.error = control_url, ""
                self._stopped.clear()
                self._told.clear()
                self._thread = threading.Thread(
                    target=self._keep,
                    args=(control_url, upstream, hostname, key, on_login),
                    name="tailnet-node",
                    daemon=True,
                )
                self._thread.start()
        return self.settle(wait_s)

    def settle(self, wait_s: float) -> bool:
        """正在连的话等出个结果(连上、要登录或报错),最多 ``wait_s`` 秒;返回连上没有。"""
        if self.running:
            self._told.wait(wait_s)
        return self.ip is not None

    def stop(self) -> None:
        self._stopped.set()
        process, thread = self._process, self._thread
        if process is not None:
            process.stdin.close()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
        if thread is not None:
            thread.join(5)

    def _keep(
        self,
        control_url: str,
        upstream: str,
        hostname: str,
        key: Optional[Callable[[], str]],
        on_login: Optional[Callable[[str], None]],
    ) -> None:
        pause = FIRST_RETRY_S
        known = self.has_identity(control_url)
        while not self._stopped.is_set():
            try:
                # 凭身份没连上过:可能节点在 headscale 上被删了,下一次带把新钥匙
                worked = self._run(control_url, upstream, hostname, "" if known or key is None else key(), on_login)
            except Exception as exc:  # noqa: BLE001 — 签不出钥匙、程序起不来:说清楚,过会儿再试
                self.error, worked = str(exc), False
            self.ip = self.peers = None
            known = worked
            self._told.set()
            if self._stopped.is_set():
                return
            logger.warning("自带的内网节点停了,%.0f 秒后再试:%s", FIRST_RETRY_S if worked else pause, self.error)
            pause = FIRST_RETRY_S if worked else min(pause * 2, LAST_RETRY_S)
            self._stopped.wait(pause)

    def _run(
        self,
        control_url: str,
        upstream: str,
        hostname: str,
        auth_key: str,
        on_login: Optional[Callable[[str], None]],
    ) -> bool:
        """跑一次直到它退出;返回这一次有没有连上过。"""
        home = _identity(control_url)
        home.mkdir(parents=True, exist_ok=True)
        env = dict(
            os.environ,
            GALAXY_TAILNET_DIR=str(home),
            GALAXY_TAILNET_CONTROL=control_url,
            GALAXY_TAILNET_NAME=hostname,
            GALAXY_TAILNET_UPSTREAM=upstream,
        )
        env.pop("TS_AUTHKEY", None)
        if auth_key:
            env["TS_AUTHKEY"] = auth_key
        if on_login:
            env["GALAXY_TAILNET_SIGN_IN"] = "1"
        connected, self.error = False, ""
        with open(_home() / "node.log", "wb") as log:
            self._process = process = subprocess.Popen(  # noqa: S603 — 仓库自带的程序
                [str(_program())],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("state") == "ready":
                connected, self.ip, self.error = True, event["ip"], ""
                asked, self.login_url = self.login_url, ""
                (home / JOINED).touch()
                logger.info("这台电脑已在内网里:%s", self.ip)
                self._told.set()
                if asked and on_login:
                    on_login("")
            elif event.get("state") == "peers":
                self.peers = event["peers"]
            elif event.get("state") == "login":
                asked, self.login_url = self.login_url, str(event["url"])
                self._told.set()
                if on_login and not asked:  # 网址隔一阵会换,只请人一次
                    on_login(self.login_url)
            elif event.get("state") == "error":
                self.error = str(event.get("message", ""))
        code = process.wait()
        self.error = self.error or f"程序退出了(退出码 {code}),详见数据目录 tailnet/node.log"
        return connected


_node = TailnetNode()


def get_tailnet_node() -> TailnetNode:
    return _node
