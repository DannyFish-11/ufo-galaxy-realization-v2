"""L4 层的诚实性契约。

L4 那一套更早的自主实现从未接入主启动链,已于 2026-12-23 整套删除。
这里只留还有意义的两条:启动不许再构造它;真正的自主入口(常驻注意力循环)默认开。
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


# ── 2. 横幅不许冒充 ────────────────────────────────────────────────────


def test_startup_does_not_build_or_mention_the_l4_layer():
    """那七个对象构造出来没有任何人读,却要载 scipy / pandas / sklearn(约 150 MB)。启动不再碰它。"""
    src = (REPO / "launcher" / "services.py").read_text(encoding="utf-8")
    for gone in ("L4EnhancementLauncher", "l4_modules", "from enhancements"):
        assert gone not in src, f"启动器又去构造没人读的 L4 层了:{gone}"


# ── 3. 真正的自主入口是开着的 ──────────────────────────────────────────


def test_real_autonomy_entry_is_enabled_by_default(monkeypatch):
    """L4 不承担自主性,承担的是常驻注意力循环 —— 它必须默认开。"""
    monkeypatch.delenv("GALAXY_AMBIENT_LOOP", raising=False)
    from core.ambient_attention_loop import ambient_loop_enabled

    assert ambient_loop_enabled() is True
