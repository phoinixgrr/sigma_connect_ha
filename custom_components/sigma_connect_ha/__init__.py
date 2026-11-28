"""Bootstrap for the Sigma Alarm integration."""
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers import config_validation as cv 

from .const import DOMAIN
from .coordinator import SigmaCoordinator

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

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "config": entry.data,
    }

    # ---- forward exactly once (duplicates hide the tile) ----
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Apply changed settings right away instead of asking for a restart.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)["coordinator"]
        await hass.async_add_executor_job(coordinator.stop)
    return unload_ok
