# File: custom_components/sigma_connect_ha/config_flow.py

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.const import CONF_HOST, CONF_USERNAME, CONF_PASSWORD
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    DOMAIN,
    CONF_PARTITION_2_PIN,
    MIN_PARTITION_UPDATE_INTERVAL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_RETRY_TOTAL,
    DEFAULT_RETRY_TOTAL,
    CONF_RETRY_BACKOFF_FACTOR,
    DEFAULT_RETRY_BACKOFF_FACTOR,
    CONF_RETRY_ATTEMPTS_FOR_HTML,
    DEFAULT_RETRY_ATTEMPTS_FOR_HTML,
    CONF_MAX_TOTAL_ATTEMPTS,
    DEFAULT_MAX_TOTAL_ATTEMPTS,
    CONF_MAX_ACTION_ATTEMPTS,
    DEFAULT_MAX_ACTION_ATTEMPTS,
    CONF_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    CONF_ENABLE_ANALYTICS,
    DEFAULT_ENABLE_ANALYTICS,
    CONF_PIN,
    CONF_TRANSPORT,
    DEFAULT_TRANSPORT,
    CONF_TCP_UPDATE_INTERVAL,
    DEFAULT_TCP_UPDATE_INTERVAL,
    TRANSPORT_HTTP,
    TRANSPORT_TCP,
)


class SigmaAlarmConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial configuration flow for Sigma Alarm."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        if user_input:
            pin = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PIN] = pin
            return self.async_create_entry(
                title="Sigma Alarm",
                data={
                    CONF_HOST: user_input[CONF_HOST],
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_PIN: pin,
                    CONF_PARTITION_2_PIN: user_input.get(CONF_PARTITION_2_PIN, "").strip(),
                },
            )

        data_schema = vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_PIN, default=""): str,
            vol.Optional(CONF_PARTITION_2_PIN, default=""): str,
        })
        return self.async_show_form(step_id="user", data_schema=data_schema)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Options flow for advanced settings."""
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Settings: PINs and connection first, then the refresh rate of that connection."""

    def __init__(self, config_entry):
        self._entry = config_entry
        self._data = {}

    async def async_step_init(self, user_input=None):
        opts = self._entry.options
        if user_input is not None:
            user_input[CONF_PIN] = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PARTITION_2_PIN] = (user_input.get(CONF_PARTITION_2_PIN) or "").strip()
            self._data = dict(user_input)
            if user_input.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_TCP:
                return await self.async_step_tcp()
            return await self.async_step_http()

        schema = vol.Schema({
            vol.Optional(CONF_PIN, default=opts.get(CONF_PIN, self._entry.data.get(CONF_PIN, ""))): str,
            vol.Optional(CONF_PARTITION_2_PIN, default=opts.get(CONF_PARTITION_2_PIN, self._entry.data.get(CONF_PARTITION_2_PIN, ""))): str,
            vol.Optional(
                CONF_TRANSPORT,
                default=opts.get(CONF_TRANSPORT, DEFAULT_TRANSPORT),
            ): SelectSelector(SelectSelectorConfig(
                options=[TRANSPORT_HTTP, TRANSPORT_TCP],
                translation_key=CONF_TRANSPORT,
                mode=SelectSelectorMode.LIST,
            )),
            vol.Optional(
                CONF_ENABLE_ANALYTICS,
                default=opts.get(CONF_ENABLE_ANALYTICS, DEFAULT_ENABLE_ANALYTICS),
            ): bool,
        })
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_http(self, user_input=None):
        """Only the web interface's refresh rate."""
        if user_input is not None:
            interval = float(user_input[CONF_UPDATE_INTERVAL])
            if self._data.get(CONF_PARTITION_2_PIN):
                interval = max(interval, MIN_PARTITION_UPDATE_INTERVAL)
            return self._save(CONF_UPDATE_INTERVAL, interval)
        return self.async_show_form(step_id="http", data_schema=self._rate_schema(
            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))

    async def async_step_tcp(self, user_input=None):
        """Only the native TCP refresh rate."""
        if user_input is not None:
            return self._save(CONF_TCP_UPDATE_INTERVAL, float(user_input[CONF_TCP_UPDATE_INTERVAL]))
        return self.async_show_form(step_id="tcp", data_schema=self._rate_schema(
            CONF_TCP_UPDATE_INTERVAL, DEFAULT_TCP_UPDATE_INTERVAL))

    def _rate_schema(self, key, default):
        return vol.Schema({
            vol.Required(key, default=self._entry.options.get(key, default)):
                vol.All(vol.Coerce(float), vol.Range(min=0.1)),
        })

    def _save(self, key, value):
        # Saving reloads the integration (see __init__.py), so no restart is needed.
        # The other connection's rate is kept as it was.
        data = dict(self._data)
        for other, default in ((CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                               (CONF_TCP_UPDATE_INTERVAL, DEFAULT_TCP_UPDATE_INTERVAL)):
            data[other] = self._entry.options.get(other, default)
        data[key] = value
        return self.async_create_entry(title="", data=data)
