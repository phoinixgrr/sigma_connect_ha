"""Download diagnostics: settings and panel state, with credentials removed."""
from __future__ import annotations

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME

from .const import CONF_PARTITION_2_PIN, CONF_PIN, DOMAIN

TO_REDACT = {CONF_HOST, CONF_USERNAME, CONF_PASSWORD, CONF_PIN, CONF_PARTITION_2_PIN}


async def async_get_config_entry_diagnostics(hass, entry) -> dict:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    client = coordinator.client
    tcp = coordinator.tcp
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "panel": {
            "model": getattr(client, "panel_model", None),
            "firmware": coordinator.firmware,
            "module_version": getattr(client, "module_version", None),
        },
        "connection": {
            "transport": coordinator.transport,
            "partitions": list(coordinator.partition_ids),
            "update_interval_s": coordinator.update_interval.total_seconds()
            if coordinator.update_interval else None,
            "last_update_success": coordinator.last_update_success,
            "consecutive_failures": coordinator._consecutive_failures,
            "last_error": coordinator.last_error,
            "response_ms": coordinator.response_ms,
            "tcp_connected": tcp.connected if tcp is not None else None,
            "tcp_blocked": coordinator._tcp_blocked,
            "tcp_available": coordinator.tcp_available,
            "tcp_port_error": coordinator.tcp_port_error,
            "tcp_gaps_since_start": coordinator.tcp_gaps,
            "tcp_gap_seconds_since_start": round(coordinator.tcp_gap_seconds, 1),
            "tcp_longest_gap_s": round(coordinator.tcp_longest_gap, 1),
            "tcp_stats": coordinator.tcp_stats,
            "tcp_shared_state": coordinator._tcp_shared_state,
            "tcp_state_bytes": {f"0x{value:02x}": state
                                for value, state in sorted(coordinator._tcp_states.items())}
            if tcp is not None else None,
        },
        "data": coordinator.data,
    }
