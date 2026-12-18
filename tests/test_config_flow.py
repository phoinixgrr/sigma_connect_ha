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
        """Create a config flow instance; native TCP detection finds no TCP (see test_tcp_auto_detect)."""
        flow = SigmaAlarmConfigFlow()
        flow.hass = MagicMock()
        flow._async_detect_transport = AsyncMock(return_value="http")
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
    async def test_both_rates_are_on_one_screen_with_their_defaults(self, options_flow, mock_config_entry):
        mock_config_entry.options = {}
        result = await options_flow.async_step_init(user_input=None)
        assert result["step_id"] == "init"
        keys = [str(k) for k in result["data_schema"].schema]
        assert "update_interval" in keys and "tcp_update_interval" in keys
        values = result["data_schema"]({})
        assert values["update_interval"] == 10.0
        assert values["tcp_update_interval"] == 0.5
        assert result["data_schema"]({"update_interval": 0.4})["update_interval"] == 0.4

    @pytest.mark.asyncio
    async def test_options_are_saved_in_one_step(self, options_flow):
        result = await options_flow.async_step_init(user_input={
            CONF_PIN: " 9999 ", "transport": "tcp", "update_interval": 10.0,
            "tcp_update_interval": 0.1, "enable_analytics": False})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_PIN] == "9999"
        assert result["data"]["tcp_update_interval"] == 0.1
        assert result["data"]["update_interval"] == 10.0

    @pytest.mark.asyncio
    async def test_two_pin_web_rate_has_a_60_second_floor(self, options_flow):
        result = await options_flow.async_step_init(user_input={
            CONF_PIN: "", "partition_2_pin": "5678", "transport": "http", "update_interval": 5.0})
        assert result["data"]["update_interval"] == 60.0

    @pytest.mark.asyncio
    async def test_two_pin_tcp_has_no_floor(self, options_flow):
        result = await options_flow.async_step_init(user_input={
            CONF_PIN: "", "partition_2_pin": "5678", "transport": "tcp",
            "update_interval": 5.0, "tcp_update_interval": 0.5})
        assert result["data"]["update_interval"] == 5.0
        assert result["data"]["tcp_update_interval"] == 0.5


class TestConfigFlowOptionsHandler:
    """Tests for async_get_options_flow static method."""

    def test_async_get_options_flow_returns_handler(self, mock_config_entry):
        """Test async_get_options_flow returns OptionsFlowHandler."""
        handler = SigmaAlarmConfigFlow.async_get_options_flow(mock_config_entry)

        assert isinstance(handler, OptionsFlowHandler)
