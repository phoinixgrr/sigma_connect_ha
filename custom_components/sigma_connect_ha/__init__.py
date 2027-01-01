"""Bootstrap for the Sigma Alarm integration."""
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, TCP_PARTITION_HOLD, TCP_STATS_RULES, TCP_WEB_REFRESH
from .coordinator import SigmaCoordinator
from .helpers import stale_unique_ids

_LOGGER = logging.getLogger(__name__)
STATS_VERSION = 1
REPORT_INTERVAL = timedelta(days=1)  # anonymous report over native TCP, after the start-up one
PLATFORMS = ["sensor", "alarm_control_panel", "binary_sensor", "switch"]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, _: ConfigType) -> bool:
    """Register the integration's actions (no YAML setup)."""
    from .services import async_register_services

    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create the config‑entry and a device so the tile is shown."""
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, "sigma_connect_ha")
    version = integration.manifest.get("version", "unknown")

    coordinator = SigmaCoordinator(hass, entry)
    coordinator.client._config["version"] = version
    if coordinator.tcp is not None:
        await _async_load_tcp_stats(hass, entry, coordinator)
    await coordinator.async_config_entry_first_refresh()

    # ---- mandatory: register one device so HA shows a card ----
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer="Sigma",
        name="Sigma Alarm",
        model=coordinator.client.panel_model or "Ixion",
        sw_version=coordinator.firmware,
        hw_version=(f"Ixion {coordinator.client.module_version}"
                    if coordinator.client.module_version else None),
    )

    _remove_stale_entities(hass, entry, coordinator)

    from .repairs import async_update_tcp_suggestion

    await async_update_tcp_suggestion(hass, entry, coordinator)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "config": entry.data,
    }

    # ---- forward exactly once (duplicates hide the tile) ----
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Apply changed settings right away instead of asking for a restart.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    _async_schedule_reports(hass, entry, coordinator)
    return True


async def _async_load_tcp_stats(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    """Gaps over native TCP across restarts, for the anonymous analytics.

    The analytics get gaps per day since the first start on native TCP (or on 1.6.3), so it shows
    whether panels other than the ones we tested stay connected.
    """
    store = Store(hass, STATS_VERSION, f"{DOMAIN}.{entry.entry_id}.tcp_stats")
    stats = await store.async_load() or {}
    rules = {"web_refresh": TCP_WEB_REFRESH, "rules": TCP_STATS_RULES}
    if coordinator.client._config.get("partition_pins") == 2:
        rules["partition_hold"] = TCP_PARTITION_HOLD  # before 1.6.4: a login on every poll
    if any(stats.get(key) != value for key, value in rules.items()):
        # Counted with another web read interval (before 1.6.1), or other reconnect waits and
        # gap lengths (before 1.6.3), or more logins with two PINs: start over, so the figures
        # show what the change did.
        stats = dict(rules)
    now = dt_util.utcnow()
    since = dt_util.parse_datetime(stats.get("since") or "") or now
    stats.setdefault("since", since.isoformat())
    coordinator.stats_store, coordinator.tcp_stats = store, stats
    _update_reported_stats(coordinator)
    await store.async_save(stats)


def _update_reported_stats(coordinator) -> None:
    """The gap figures for the next anonymous report; none in the first day."""
    stats = coordinator.tcp_stats
    since = dt_util.parse_datetime(stats["since"])
    days = (dt_util.utcnow() - since).total_seconds() / 86400
    if days >= 1:
        coordinator.client._config["tcp_stats"] = {
            "days": round(days, 1),
            "gaps": stats.get("gaps", 0),
            "seconds": stats.get("seconds", 0),
            "longest": stats.get("longest", 0),
            "after_web": stats.get("after_web", 0),
            "causes": dict(stats.get("causes", {})),  # why the panel did not answer again at once
            "first": dict(stats.get("first", {})),    # what ended the session, and during what
        }


def _async_schedule_reports(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    """Over native TCP, repeat the anonymous report once a day, for the gap figures.

    Home Assistant can run for weeks without a restart. Same content and same setting as
    the report at start-up; nothing is read from the panel for it.
    """
    client = coordinator.client
    if coordinator.tcp is None or not client.analytics_enabled:
        return

    async def report(_now) -> None:
        _update_reported_stats(coordinator)
        await hass.async_add_executor_job(client.send_report)

    entry.async_on_unload(async_track_time_interval(hass, report, REPORT_INTERVAL))


def _remove_stale_entities(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    """Remove entities this setup cannot provide, e.g. after switching back to the web."""
    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    stale = set(stale_unique_ids(
        [item.unique_id for item in entries],
        native_tcp=coordinator.tcp is not None,
        partitions=coordinator.partition_ids,
    ))
    for item in entries:
        if item.unique_id in stale:
            ent_reg.async_remove(item.entity_id)
    if stale:
        _LOGGER.info("Sigma: removed %d entities the web interface cannot provide", len(stale))
    if coordinator.tcp is None and "2" not in coordinator.partition_ids:
        # This entry's own devices: async_get_device(identifiers=...) is deprecated (2027.8).
        dev_reg = dr.async_get(hass)
        partition_2 = (DOMAIN, f"{entry.entry_id}_partition_2")
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            if partition_2 in device.identifiers:
                dev_reg.async_remove_device(device.id)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The integration was deleted: drop its Repairs suggestion and stored statistics."""
    from homeassistant.components import persistent_notification
    from homeassistant.helpers import issue_registry as ir
    from .repairs import issue_id, notices_store, notification_id

    ir.async_delete_issue(hass, DOMAIN, issue_id(entry.entry_id))
    persistent_notification.async_dismiss(hass, notification_id(entry.entry_id))
    await Store(hass, STATS_VERSION, f"{DOMAIN}.{entry.entry_id}.tcp_stats").async_remove()
    await notices_store(hass, entry.entry_id).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)["coordinator"]
        await hass.async_add_executor_job(coordinator.stop)
    return unload_ok
