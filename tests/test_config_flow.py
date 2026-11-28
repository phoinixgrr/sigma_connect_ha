"""Tests for config_flow.py."""
from unittest.mock import MagicMock, patch, AsyncMock
import pytest

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_USERNAME, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType

from custom_components.sigma_connect_ha.config_flow import (
    SigmaAlarmConfigFlow,
    OptionsFlowHandler,
)
from custom_components.sigma_connect_ha.const import DOMAIN, CONF_PIN


class TestUserConfigFlow:
    """Tests for the user configuration flow."""

    @pytest.fixture
    def config_flow(self):
        """Create a config flow instance."""
        flow = SigmaAlarmConfigFlow()
        flow.hass = MagicMock()
        return flow

    @pytest.mark.asyncio
    async def test_user_step_shows_form(self, config_flow):
        """Test user step shows form when no input provided."""
        result = await config_flow.async_step_user(user_input=None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "user"
        assert "data_schema" in result

    @pytest.mark.asyncio
    async def test_user_step_creates_entry(self, config_flow):
        """Test user step creates entry with valid input."""
        user_input = {
            CONF_HOST: "192.168.1.100",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "password123",
            CONF_PIN: "1234",
        }

        result = await config_flow.async_step_user(user_input=user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["title"] == "Sigma Alarm"
        assert result["data"][CONF_HOST] == "192.168.1.100"
        assert result["data"][CONF_USERNAME] == "admin"
        assert result["data"][CONF_PASSWORD] == "password123"
        assert result["data"][CONF_PIN] == "1234"

    @pytest.mark.asyncio
    async def test_user_step_sanitizes_pin(self, config_flow):
        """Test user step strips whitespace from PIN."""
        user_input = {
            CONF_HOST: "192.168.1.100",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "password123",
            CONF_PIN: "  1234  ",
        }

        result = await config_flow.async_step_user(user_input=user_input)

        assert result["data"][CONF_PIN] == "1234"

    @pytest.mark.asyncio
    async def test_user_step_handles_empty_pin(self, config_flow):
        """Test user step handles empty PIN."""
        user_input = {
            CONF_HOST: "192.168.1.100",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "password123",
            CONF_PIN: "",
        }

        result = await config_flow.async_step_user(user_input=user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_PIN] == ""

    @pytest.mark.asyncio
    async def test_user_step_handles_none_pin(self, config_flow):
        """Test user step handles None PIN."""
        user_input = {
            CONF_HOST: "192.168.1.100",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "password123",
            CONF_PIN: None,
        }

        result = await config_flow.async_step_user(user_input=user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_PIN] == ""


class TestOptionsFlow:
    """Tests for the options flow."""

    @pytest.fixture
    def options_flow(self, mock_config_entry):
        """Create an options flow instance."""
        flow = OptionsFlowHandler(mock_config_entry)
        flow.hass = MagicMock()
        flow.hass.async_create_task = MagicMock()
        # Set the config_entry property that the flow accesses
        flow._entry = mock_config_entry
        type(flow).config_entry = property(lambda self: self._entry)
        return flow

    @pytest.mark.asyncio
    async def test_options_init_shows_form(self, options_flow, mock_config_entry):
        """Test options init step shows form."""
        # Ensure config_entry is accessible
        options_flow._entry = mock_config_entry
        result = await options_flow.async_step_init(user_input=None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "init"
        assert "data_schema" in result

    @pytest.mark.asyncio
    async def test_web_interface_asks_only_for_the_http_rate(self, options_flow, mock_config_entry):
        mock_config_entry.options = {"update_interval": 10.0, "tcp_update_interval": 0.3}
        result = await options_flow.async_step_init(user_input={
            CONF_PIN: " 9999 ", "transport": "http", "enable_analytics": False})
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "http"
        assert list(result["data_schema"].schema) == ["update_interval"]

        result = await options_flow.async_step_http(user_input={"update_interval": 20.0})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"]["update_interval"] == 20.0
        assert result["data"]["tcp_update_interval"] == 0.3  # kept
        assert result["data"][CONF_PIN] == "9999"
        assert result["data"]["enable_analytics"] is False

    @pytest.mark.asyncio
    async def test_native_tcp_asks_only_for_the_tcp_rate(self, options_flow, mock_config_entry):
        mock_config_entry.options = {"update_interval": 10.0}
        result = await options_flow.async_step_init(user_input={CONF_PIN: "", "transport": "tcp"})
        assert result["step_id"] == "tcp"
        assert list(result["data_schema"].schema) == ["tcp_update_interval"]
        assert result["data_schema"]({})["tcp_update_interval"] == 0.5  # the default

        result = await options_flow.async_step_tcp(user_input={"tcp_update_interval": 0.1})
        assert result["data"]["tcp_update_interval"] == 0.1
        assert result["data"]["update_interval"] == 10.0  # kept

    @pytest.mark.asyncio
    async def test_http_rate_defaults_to_10_and_accepts_sub_second(self, options_flow, mock_config_entry):
        mock_config_entry.options = {}
        await options_flow.async_step_init(user_input={CONF_PIN: "", "transport": "http"})
        schema = (await options_flow.async_step_http())["data_schema"]
        assert schema({})["update_interval"] == 10.0
        assert schema({"update_interval": 0.4})["update_interval"] == 0.4

    @pytest.mark.asyncio
    async def test_two_pin_web_rate_has_a_60_second_floor(self, options_flow, mock_config_entry):
        mock_config_entry.options = {}
        await options_flow.async_step_init(user_input={
            CONF_PIN: "", "partition_2_pin": "5678", "transport": "http"})
        result = await options_flow.async_step_http(user_input={"update_interval": 5.0})
        assert result["data"]["update_interval"] == 60.0


class TestConfigFlowOptionsHandler:
    """Tests for async_get_options_flow static method."""

    def test_async_get_options_flow_returns_handler(self, mock_config_entry):
        """Test async_get_options_flow returns OptionsFlowHandler."""
        handler = SigmaAlarmConfigFlow.async_get_options_flow(mock_config_entry)

        assert isinstance(handler, OptionsFlowHandler)
