# File: custom_components/sigma_connect_ha/config_flow.py

import logging
import time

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
from .tcp_client import SigmaTcpClient, TcpError

_LOGGER = logging.getLogger(__name__)
SETTLE_AFTER_TCP = 1.0  # seconds the panel needs between a TCP session and the web login


def tcp_login_works(host: str, pins: list[str], port: int | None = None) -> bool:
    """True when the panel accepts every PIN over native TCP. Read-only; runs in the executor.

    One login per PIN, reading the status the panel sends after it; nothing is sent
    that could arm, disarm or bypass. A PIN that is not numeric can't be used over TCP.
    """
    from .coordinator import sanitize_host

    if not pins or not all(SigmaTcpClient.pin_usable(pin) for pin in pins):
        return False
    host = sanitize_host(host)
    for pin in pins:
        client = SigmaTcpClient(host, pin) if port is None else SigmaTcpClient(host, pin, port)
        try:
            client.connect()
        except (TcpError, OSError) as err:
            _LOGGER.debug("Sigma: native TCP is not used (%s)", err)
            return False
        finally:
            client.stop()
        time.sleep(SETTLE_AFTER_TCP)
    return True


class SigmaAlarmConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial configuration flow for Sigma Alarm."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        if user_input:
            pin = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PIN] = pin
            second_pin = user_input.get(CONF_PARTITION_2_PIN, "").strip()
            # Native TCP when the panel accepts the PIN(s) on it, else the web interface.
            # The web interface still needs the password; a panel without TCP loses nothing.
            pins = [pin or user_input[CONF_PASSWORD].strip()] + ([second_pin] if second_pin else [])
            transport = await self._async_detect_transport(user_input[CONF_HOST], pins)
            return self.async_create_entry(
                title="Sigma Alarm",
                data={
                    CONF_HOST: user_input[CONF_HOST],
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_PIN: pin,
                    CONF_PARTITION_2_PIN: second_pin,
                },
                options={CONF_TRANSPORT: transport},
                description=transport,
            )

        data_schema = vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_PIN, default=""): str,
            vol.Optional(CONF_PARTITION_2_PIN, default=""): str,
        })
        return self.async_show_form(step_id="user", data_schema=data_schema)

    async def _async_detect_transport(self, host, pins):
        works = await self.hass.async_add_executor_job(tcp_login_works, host, pins)
        return TRANSPORT_TCP if works else TRANSPORT_HTTP

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Options flow for advanced settings."""
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Settings. Saving reloads the integration (see __init__.py), so no restart is needed."""

    def __init__(self, config_entry):
        self._entry = config_entry

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            user_input[CONF_PIN] = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PARTITION_2_PIN] = (user_input.get(CONF_PARTITION_2_PIN) or "").strip()
            web = user_input.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) != TRANSPORT_TCP
            if user_input[CONF_PARTITION_2_PIN] and web:
                # Each web PIN switch is a full login.
                user_input[CONF_UPDATE_INTERVAL] = max(
                    float(user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)),
                    MIN_PARTITION_UPDATE_INTERVAL,
                )
            return self.async_create_entry(title="", data=user_input)

        opts = self._entry.options
        rate = vol.All(vol.Coerce(float), vol.Range(min=0.1))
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
            # Only the rate of the selected connection is used.
            vol.Optional(CONF_UPDATE_INTERVAL,
                         default=opts.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)): rate,
            vol.Optional(CONF_TCP_UPDATE_INTERVAL,
                         default=opts.get(CONF_TCP_UPDATE_INTERVAL, DEFAULT_TCP_UPDATE_INTERVAL)): rate,
            vol.Optional(
                CONF_ENABLE_ANALYTICS,
                default=opts.get(CONF_ENABLE_ANALYTICS, DEFAULT_ENABLE_ANALYTICS),
            ): bool,
        })
        return self.async_show_form(step_id="init", data_schema=schema)
