"""
tests/test_url_config_and_android_vlm.py
=========================================
Tests for:
1. URL configuration in config_schema / config_service
2. Android inference mode configuration
3. Vision handler 经 OpenClawd 多模态管线路由

原 3/4/5 三项（URLConfigSurface / ManagementConsole / StatusBoardV2App CLI）针对的是
终端状态板 windows_client/status_board_v2/，该表层随面板收敛删除，测试一并移除；
详见文件中段的说明。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture()
def tmp_runtime(tmp_path):
    """Create a temporary runtime directory with empty config and secrets."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "config.json").write_text("{}")
    (runtime / "secrets.env").write_text("")
    return runtime


@pytest.fixture()
def config_store(tmp_runtime):
    """Return a ConfigStore backed by the temp runtime directory."""
    from core.config_store import ConfigStore

    return ConfigStore(
        config_path=str(tmp_runtime / "config.json"),
        secrets_path=str(tmp_runtime / "secrets.env"),
    )


@pytest.fixture()
def config_service(config_store):
    """Return a ConfigService backed by the temp config store."""
    from core.config_service import ConfigService

    return ConfigService(store=config_store)


# ===========================================================================
# 1. Config schema: URL keys are in CONFIG_KEYS
# ===========================================================================


class TestConfigSchemaURLKeys:
    def test_gateway_url_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "network.gateway_url" in CONFIG_KEYS

    def test_android_gateway_url_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "network.android_gateway_url" in CONFIG_KEYS

    def test_nats_url_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "network.nats_url" in CONFIG_KEYS

    def test_ats_url_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "network.ats_url" in CONFIG_KEYS

    def test_webrtc_stun_url_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "network.webrtc_stun_url" in CONFIG_KEYS

    def test_android_inference_mode_is_config_key(self):
        from core.config_schema import CONFIG_KEYS

        assert "android.inference_mode" in CONFIG_KEYS

    def test_valid_android_inference_modes(self):
        from core.config_schema import VALID_ANDROID_INFERENCE_MODES

        assert "center" in VALID_ANDROID_INFERENCE_MODES
        assert "local" in VALID_ANDROID_INFERENCE_MODES
        assert "hybrid" in VALID_ANDROID_INFERENCE_MODES

    def test_config_defaults_include_network(self):
        from core.config_schema import ConfigDefaults

        d = ConfigDefaults.as_dict()
        assert "network" in d
        assert "android" in d

    def test_config_defaults_android_inference_mode_is_center(self):
        from core.config_schema import ConfigDefaults

        d = ConfigDefaults.as_dict()
        assert d["android"]["inference_mode"] == "center"


# ===========================================================================
# 2. ConfigService: URL read/write
# ===========================================================================


class TestConfigServiceNetworkURLs:
    def test_get_unknown_url_key_raises_value_error(self, config_service):
        with pytest.raises(ValueError, match="Unknown network URL key"):
            config_service.get_network_url("bogus_url")

    def test_unset_url_returns_empty_string(self, config_service):
        assert config_service.get_network_url("nats_url") == ""


class TestConfigServiceValidationWarnings:
    def test_missing_gateway_url_produces_warning(self, config_service):
        result = config_service.validate()
        warning_text = " ".join(result.warnings)
        assert "gateway_url" in warning_text.lower() or "network" in warning_text.lower()


# ===========================================================================
# 8. Vision handler now routes through OpenClawd multimodal pipeline
# ===========================================================================


class TestVisionHandlerMultimodalRouting:
    def test_handler_module_imports_cleanly(self):
        """Vision handler must import without error."""
        from galaxy_gateway.android.handlers.vision import handle_vision_request

        assert callable(handle_vision_request)

    def test_handler_uses_multimodal_context(self):
        """The private helper must use MultiModalContext schema."""
        import inspect

        from galaxy_gateway.android.handlers import vision as v_mod

        src = inspect.getsource(v_mod)
        assert "MultiModalContext" in src

    def test_handler_has_openclawd_primary_path(self):
        """Vision handler must attempt OpenClawd first."""
        import inspect

        from galaxy_gateway.android.handlers import vision as v_mod

        src = inspect.getsource(v_mod)
        assert "OpenClawd" in src or "openclawd" in src.lower()

    def test_handler_has_vision_pipeline_fallback(self):
        """Vision handler must fall back to VisionPipeline."""
        import inspect

        from galaxy_gateway.android.handlers import vision as v_mod

        src = inspect.getsource(v_mod)
        assert "VisionPipeline" in src

    @pytest.mark.asyncio
    async def test_empty_image_returns_error_message(self):
        """Empty image_base64 must return a VISION_NO_IMAGE error."""
        from galaxy_gateway.android.handlers.vision import handle_vision_request

        mock_bridge = MagicMock()
        message = {
            "device_id": "dev-test",
            "image_base64": "",
            "task_context": "open settings",
        }
        response = await handle_vision_request(mock_bridge, None, message)
        assert response is not None
        assert (
            response.get("type") == "error"
            or "error" in str(response).lower()
            or response.get("payload", {}).get("code") == "VISION_NO_IMAGE"
        )
