"""Zone binary sensors (open/closed) and the panel connection sensor."""
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .helpers import get_device_info, partition_device_info, zone_reading, zones_available


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    data = coordinator.data or {}
    entities = [SigmaConnectionSensor(coordinator, entry)]
    for partition in getattr(coordinator, "partition_ids", ("1",)):
        part = data if partition == "1" else (data.get("partition_2") or {})
        entities.extend(
            SigmaZoneSensor(coordinator, entry, partition, zone) for zone in part.get("zones", [])
        )
    async_add_entities(entities)


class SigmaZoneSensor(CoordinatorEntity, BinarySensorEntity):
    """On while the zone is open, whatever the arming or bypass state."""

    _attr_device_class = BinarySensorDeviceClass.OPENING

    def __init__(self, coordinator, entry, partition, zone):
        super().__init__(coordinator)
        self.entry = entry
        self.partition = partition
        self.zone = zone["zone"]
        prefix = "Sigma" if partition == "1" else f"Sigma Partition {partition}"
        self._attr_name = f"{prefix} Zone {self.zone} - {zone['description']}"
        scope = "" if partition == "1" else f"_partition_{partition}"
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}{scope}_zone_{self.zone}_open"

    @property
    def available(self):
        return (super().available and zones_available(self.coordinator.data, self.partition)
                and zone_reading(self.coordinator.data, self.partition, self.zone) is not None)

    @property
    def is_on(self):
        reading = zone_reading(self.coordinator.data, self.partition, self.zone) or {}
        return {"Open": True, "Closed": False}.get(reading.get("status"))

    @property
    def extra_state_attributes(self):
        reading = zone_reading(self.coordinator.data, self.partition, self.zone) or {}
        return {"zone": self.zone, "partition": int(self.partition), "bypassed": reading.get("bypass")}

    @property
    def device_info(self):
        return partition_device_info(self.entry, self.partition)


class SigmaConnectionSensor(CoordinatorEntity, BinarySensorEntity):
    """On while the integration reaches the panel; stays available to show 'off'."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self.entry = entry
        self._attr_name = "Sigma Panel Connection"
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_connection"

    @property
    def available(self):
        return True

    @property
    def is_on(self):
        return bool(self.coordinator.last_update_success) and not getattr(
            self.coordinator, "last_error", None
        )

    @property
    def extra_state_attributes(self):
        transport = getattr(self.coordinator, "transport", None)
        attributes = {
            "transport": "native TCP" if transport == "tcp" else "web interface",
            "last_error": getattr(self.coordinator, "last_error", None),
        }
        if transport == "tcp":
            # Short gaps (the panel busy or silent) keep the last state; count them here.
            attributes["gaps_since_start"] = getattr(self.coordinator, "tcp_gaps", 0)
            attributes["longest_gap_s"] = round(getattr(self.coordinator, "tcp_longest_gap", 0.0))
        return attributes

    @property
    def device_info(self):
        return get_device_info(self.entry)
