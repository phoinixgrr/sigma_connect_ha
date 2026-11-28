"""Zone bypass switches (native TCP only)."""
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .helpers import partition_device_info, zone_reading, zones_available


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if getattr(coordinator, "tcp", None) is None:
        return  # the web interface has no bypass command the integration can use
    data = coordinator.data or {}
    entities = []
    for partition in coordinator.partition_ids:
        part = data if partition == "1" else (data.get("partition_2") or {})
        entities.extend(
            SigmaBypassSwitch(coordinator, entry, partition, zone) for zone in part.get("zones", [])
        )
    async_add_entities(entities)


class SigmaBypassSwitch(CoordinatorEntity, SwitchEntity):
    """On while the zone is bypassed.

    A configuration entity: Home Assistant does not expose it to voice assistants unless
    the user does so, since bypassing a zone weakens the alarm.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:shield-off-outline"

    def __init__(self, coordinator, entry, partition, zone):
        super().__init__(coordinator)
        self.entry = entry
        self.partition = partition
        self.zone = zone["zone"]
        prefix = "Sigma" if partition == "1" else f"Sigma Partition {partition}"
        self._attr_name = f"{prefix} Zone {self.zone} - {zone['description']} Bypass"
        scope = "" if partition == "1" else f"_partition_{partition}"
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}{scope}_zone_{self.zone}_bypass_switch"

    @property
    def available(self):
        return (super().available and not getattr(self.coordinator, "_tcp_blocked", None)
                and zones_available(self.coordinator.data, self.partition)
                and zone_reading(self.coordinator.data, self.partition, self.zone) is not None)

    @property
    def is_on(self):
        reading = zone_reading(self.coordinator.data, self.partition, self.zone) or {}
        return reading.get("bypass")

    @property
    def device_info(self):
        return partition_device_info(self.entry, self.partition)

    async def _set(self, bypassed):
        try:
            await self.hass.async_add_executor_job(
                self.coordinator.perform_bypass, self.partition, self.zone, bypassed
            )
        finally:
            self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_on(self, **kwargs):
        await self._set(True)

    async def async_turn_off(self, **kwargs):
        await self._set(False)
