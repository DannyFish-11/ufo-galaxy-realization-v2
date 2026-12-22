"""PR1189 剩余系统体收口过渡文档与代码约束测试。"""

from __future__ import annotations

from pathlib import Path

DOC_PATH = Path("audit/PR1189_REMAINING_GAP_CLOSEOUT_CN_2026.md")


def _read_doc() -> str:
    assert DOC_PATH.exists(), f"missing document: {DOC_PATH}"
    return DOC_PATH.read_text(encoding="utf-8")


# ── 文档完整性约束 ─────────────────────────────────────────────────────────────


class TestDocumentCompleteness:
    """文档必须覆盖六大主题，且使用真实代码锚点。"""

    def test_doc_exists(self) -> None:
        assert DOC_PATH.exists()

    def test_doc_covers_native_three_state_closeout(self) -> None:
        content = _read_doc()
        assert "静态" in content
        assert "阈限态" in content
        assert "呈现态" in content
        assert "SILENT" in content
        assert "LIMINAL" in content
        assert "MANIFEST" in content

    def test_doc_maps_zh_to_code_values(self) -> None:
        content = _read_doc()
        # 每个中文术语必须有代码值映射
        assert "TriState.SILENT" in content
        assert "TriState.LIMINAL" in content
        assert "TriState.MANIFEST" in content
        assert "core.desktop_presence_runtime.TriState" in content

    def test_doc_distinguishes_still_absent_and_masked(self) -> None:
        content = _read_doc()
        assert "仍然缺失" in content
        assert "工程近似" in content
        assert "遮蔽" in content or "ClosureState" in content

    def test_doc_has_local_cross_multi_whole_model(self) -> None:
        content = _read_doc()
        assert "local" in content
        assert "cross-device" in content
        assert "multi-device" in content
        # 必须说明各层角色，不只是标签
        assert "任务起源" in content
        assert "委托" in content
        assert "结果回流" in content

    def test_doc_has_task_system_body_structural_analysis(self) -> None:
        content = _read_doc()
        # 六个切块必须都出现
        required_blocks = [
            "任务起源",
            "计划",
            "委托",
            "协作",
            "结果聚合",
            "真值更新",
        ]
        for block in required_blocks:
            assert block in content, f"task body block missing: {block}"

    def test_doc_classifies_central_agent_concretely(self) -> None:
        content = _read_doc()
        assert "中心智能体" in content
        assert "协调基础设施" in content
        assert "任务理解" in content
        assert "意图解析" in content
        assert "统一计划" in content

    def test_doc_improves_board_operator_usefulness(self) -> None:
        content = _read_doc()
        assert "board" in content or "operator" in content or "Board" in content
        assert "实用性" in content or "有用" in content

    def test_doc_has_remaining_work_split_by_layer(self) -> None:
        content = _read_doc()
        assert "V2" in content
        assert "Android" in content
        assert "panel" in content or "Panel" in content
        assert "desktop" in content or "Desktop" in content
        assert "多模态" in content or "multimodal" in content
        assert "外部依赖" in content or "external" in content

    def test_doc_names_three_new_functions(self) -> None:
        content = _read_doc()
        assert "_build_native_three_state_closeout" in content
        assert "_build_central_agent_body_classification" in content
        assert "_build_remaining_work_split" in content

    def test_doc_names_three_new_snapshot_fields(self) -> None:
        content = _read_doc()
        assert "native_three_state_closeout" in content
        assert "central_agent_body_classification" in content
        assert "remaining_work_split" in content

    def test_doc_has_honest_remaining_boundary(self) -> None:
        content = _read_doc()
        assert "仍然缺失" in content
        assert "诚实" in content or "尚未" in content


# ── 代码结构约束 ─────────────────────────────────────────────────────────────


# ── 投影层约束 ────────────────────────────────────────────────────────────────
