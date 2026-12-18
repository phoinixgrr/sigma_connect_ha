"""Repairs: offer native TCP to setups on the web interface whose panel supports it."""
from __future__ import annotations

from homeassistant import data_entry_flow
from homeassistant.components import persistent_notification
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .config_flow import tcp_login_works
from .const import (
    CONF_PARTITION_2_PIN,
    CONF_PIN,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_TCP,
)

ISSUE_TCP_AVAILABLE = "tcp_available"
NOTICES_VERSION = 1

# Shown once per entry, the first time the suggestion applies, so that it is noticed;
# the Repairs item stays until it is used or ignored. Notifications can't be translated
# through the translation files, hence the two languages here.
NOTIFICATION = {
    "en": (
        "Sigma Alarm: native TCP is available",
        "{panel} supports native TCP, the protocol of Sigma's S-Mobile app. It makes the "
        "integration much faster (a check every 0.5 s instead of every 10 s) and adds zone "
        "bypass switches and the alarm history. Entity IDs don't change.\n\n"
        "[Switch in Settings → Repairs](/config/repairs)",
    ),
    "el": (
        "Sigma Alarm: το native TCP είναι διαθέσιμο",
        "Ο πίνακας ({panel}) υποστηρίζει native TCP, το πρωτόκολλο της εφαρμογής S-Mobile της "
        "Sigma. Κάνει την ενσωμάτωση πολύ πιο γρήγορη (έλεγχος κάθε 0,5 s αντί για κάθε 10 s) και "
        "προσθέτει διακόπτες bypass ζωνών και το ιστορικό συναγερμού. Τα entity ID δεν αλλάζουν.\n\n"
        "[Μετάβαση από Ρυθμίσεις → Επισκευές](/config/repairs)",
    ),
}


def issue_id(entry_id: str) -> str:
    return f"{ISSUE_TCP_AVAILABLE}_{entry_id}"


def notification_id(entry_id: str) -> str:
    return f"{DOMAIN}_{ISSUE_TCP_AVAILABLE}_{entry_id}"


def notices_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, NOTICES_VERSION, f"{DOMAIN}.{entry_id}.notices")


def _panel_name(coordinator) -> str:
    client = coordinator.client
    return " ".join(filter(None, [client.panel_model, client.panel_firmware])) or ""


def entry_pins(entry) -> list[str]:
    """The PINs the integration uses, as the coordinator picks them."""
    opts, data = entry.options, entry.data
    pin = (opts.get(CONF_PIN) or data.get(CONF_PIN) or data.get("password") or "").strip()
    second = (opts.get(CONF_PARTITION_2_PIN, data.get(CONF_PARTITION_2_PIN, "")) or "").strip()
    return [pin] + ([second] if second else [])


def update_tcp_issue(hass: HomeAssistant, entry, coordinator) -> None:
    """Show the suggestion while it applies; remove it once it no longer does.

    It applies on the web interface when the panel answered on its TCP port at start-up
    and the PINs are numeric (native TCP needs that). Dismissed, it stays dismissed.
    Returns whether it applies.
    """
    from .tcp_client import SigmaTcpClient

    offer = (
        coordinator.tcp is None
        and coordinator.tcp_available
        and all(SigmaTcpClient.pin_usable(pin) for pin in entry_pins(entry))
    )
    if not offer:
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry.entry_id))
        persistent_notification.async_dismiss(hass, notification_id(entry.entry_id))
        return False
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry.entry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_TCP_AVAILABLE,
        translation_placeholders={"panel": _panel_name(coordinator) or "Your panel"},
        data={"entry_id": entry.entry_id},
    )
    return True


async def async_update_tcp_suggestion(hass: HomeAssistant, entry, coordinator) -> None:
    """The Repairs suggestion, plus a notification the first time it applies."""
    if not update_tcp_issue(hass, entry, coordinator):
        return
    store = notices_store(hass, entry.entry_id)
    notices = await store.async_load() or {}
    if notices.get("tcp_suggested"):
        return
    language = "el" if (hass.config.language or "").startswith("el") else "en"
    title, message = NOTIFICATION[language]
    panel = _panel_name(coordinator) or ("ο πίνακάς σας" if language == "el" else "Your panel")
    persistent_notification.async_create(
        hass, message.format(panel=panel), title=title, notification_id=notification_id(entry.entry_id)
    )
    notices["tcp_suggested"] = True
    await store.async_save(notices)


class TcpAvailableRepairFlow(RepairsFlow):
    """One step: switch to native TCP after checking that the panel accepts the PIN(s)."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input=None) -> data_entry_flow.FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None) -> data_entry_flow.FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        errors = {}
        if user_input is not None:
            coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("coordinator")
            host, port = coordinator.tcp_address if coordinator else (entry.data["host"], None)
            if await self.hass.async_add_executor_job(tcp_login_works, host, entry_pins(entry), port):
                # Saving the options reloads the integration on native TCP.
                persistent_notification.async_dismiss(self.hass, notification_id(entry.entry_id))
                self.hass.config_entries.async_update_entry(
                    entry, options={**entry.options, CONF_TRANSPORT: TRANSPORT_TCP}
                )
                return self.async_create_entry(data={})
            errors["base"] = "tcp_failed"
        return self.async_show_form(step_id="confirm", errors=errors)


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict | None) -> RepairsFlow:
    return TcpAvailableRepairFlow((data or {})["entry_id"])
