from __future__ import annotations

import inspect


def test_pr4_board_consumes_canonical_backend_authority_input():
    import core.pr4_operator_action_governance as pr4

    source = inspect.getsource(pr4.build_operator_board_projection)
    assert "build_control_plane_backend_authority_input" in source
    assert "core.routes.projection" not in source
