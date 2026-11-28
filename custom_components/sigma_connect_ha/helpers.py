"""Helper functions for Sigma Alarm integration."""
from typing import Dict, Any
from homeassistant.config_entries import ConfigEntry
from .const import DOMAIN


def get_device_info(entry: ConfigEntry) -> Dict[str, Any]:
    """Get standardized device info for Sigma Alarm entities."""
    return {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "Sigma Alarm",
        "manufacturer": "Sigma",
    }


def partition_device_info(entry: ConfigEntry, partition: str) -> Dict[str, Any]:
    """Partition 1 stays on the panel's device; partition 2 gets its own device under it."""
    if str(partition) == "1":
        return get_device_info(entry)
    return {
        "identifiers": {(DOMAIN, f"{entry.entry_id}_partition_{partition}")},
        "name": f"Sigma Alarm Partition {partition}",
        "manufacturer": "Sigma",
        "model": "Alarm partition",
        "via_device": (DOMAIN, entry.entry_id),
    }


def partition_data(data, partition: str) -> dict | None:
    """The coordinator data of one partition (partition 2 sits under 'partition_2')."""
    data = data or {}
    return data if str(partition) == "1" else data.get("partition_2")


def zone_reading(data, partition: str, zone: str) -> dict | None:
    part = partition_data(data, partition) or {}
    return next((z for z in part.get("zones", []) if z.get("zone") == zone), None)


def zones_available(data, partition: str) -> bool:
    part = partition_data(data, partition)
    return part is not None and part.get("available", True) and part.get("zones_available", True)


def stale_unique_ids(unique_ids, *, native_tcp: bool, partitions) -> list:
    """Unique IDs of entities a previous setup created that this one cannot provide.

    Over the web interface there are no bypass switches or history sensors (native TCP
    only), and no partition 2 unless a second PIN is set (native TCP can also find it
    with one PIN). Over native TCP nothing is removed: a panel that did not answer at
    start-up must not lose the user's entities.
    """
    if native_tcp:
        return []
    two = "2" in partitions
    return [
        uid for uid in unique_ids
        if uid.endswith("_bypass_switch") or "_history_" in uid or (not two and "partition_2" in uid)
    ]
