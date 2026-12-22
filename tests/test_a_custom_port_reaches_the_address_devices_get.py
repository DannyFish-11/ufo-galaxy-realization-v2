"""``python main.py --port 19000`` 启动后,发给手机、手表的地址也得是 19000。

原来只改了网关自己监听的端口,配对地址仍按环境变量算成 9000:扫码成功,却连到没人听的端口。
"""

from __future__ import annotations

import ast
from pathlib import Path

from core.electron_launch_guard import resolve_gateway_port

MAIN = Path(__file__).resolve().parents[1] / "main.py"


def test_the_address_follows_the_variable(monkeypatch):
    monkeypatch.setenv("GALAXY_GATEWAY_PORT", "19000")
    assert resolve_gateway_port() == 19000


def test_the_port_flag_sets_that_variable():
    """``if args.port:`` 那一段里,监听端口与给设备的端口一起设。"""
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    blocks = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.If) and ast.unparse(n.test) == "args.port"]
    assert len(blocks) == 1
    assert "lumiv.config.web_ui_port = args.port" in blocks[0]
    assert "os.environ['GALAXY_GATEWAY_PORT'] = str(args.port)" in blocks[0]
