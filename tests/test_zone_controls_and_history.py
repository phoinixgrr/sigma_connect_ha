"""Zone binary sensors, bypass switches, triggered state, partition discovery, history
and diagnostics, against the simulated panel."""
from datetime import date
from unittest.mock import MagicMock

import pytest
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from custom_components.sigma_connect_ha import coordinator as coordinator_module
from custom_components.sigma_connect_ha import diagnostics, services
from custom_components.sigma_connect_ha.const import DOMAIN
from custom_components.sigma_connect_ha.tcp_client import decode_part_byte, parse_history
from tests.simulator.integration import start_integration
from tests.simulator.panel import ARMED, DISARMED, PERIMETER

STATE_BYTES = {DISARMED: 0x00, ARMED: 0x08, PERIMETER: 0x0A}


def _zones(sim):
    return {e.name: e for e in sim.binary_sensors if e.device_class == "opening"}


def _switches(sim):
    return {e.name: e for e in sim.switches}


# ---------------------------------------------------------------------- zone binary sensors


@pytest.mark.parametrize("use_tcp", [False, True])
async def test_zone_binary_sensors(sim_panel, sim_tcp_factory, use_tcp):
    tcp = sim_tcp_factory(sim_panel) if use_tcp else None
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    zones = _zones(sim)
    assert sorted(zones) == ["Sigma Zone 1 - Front Door", "Sigma Zone 2 - Back Door",
                             "Sigma Zone 3 - Window"]
    assert [zones[n].is_on for n in sorted(zones)] == [False, True, False]
    assert zones["Sigma Zone 3 - Window"].extra_state_attributes == {
        "zone": "3", "partition": 1, "bypassed": True}
    assert zones["Sigma Zone 1 - Front Door"].unique_id == "sigma_connect_ha_simulated_zone_1_open"
    assert zones["Sigma Zone 1 - Front Door"].device_info["identifiers"] == {(DOMAIN, "simulated")}

    sim_panel.partitions["1"].zones[0].open = True
    await sim.refresh()
    assert zones["Sigma Zone 1 - Front Door"].is_on is True


async def test_zone_binary_sensors_follow_the_zone_list_availability(sim_panel):
    sim = await start_integration(sim_panel)
    zone = _zones(sim)["Sigma Zone 1 - Front Door"]
    sim_panel.remove_zone("1", "1")
    await sim.refresh()
    assert zone.available is False


async def test_two_pin_partition_2_has_its_own_device(sim_panel_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    sim = await start_integration(panel, options={"partition_2_pin": "5678"})
    await sim.refresh()

    zones = _zones(sim)
    garage = zones["Sigma Partition 2 Zone 5 - Garage"]
    assert garage.unique_id == "sigma_connect_ha_simulated_partition_2_zone_5_open"
    assert garage.device_info["identifiers"] == {(DOMAIN, "simulated_partition_2")}
    assert garage.device_info["via_device"] == (DOMAIN, "simulated")
    second_alarm = sim.alarm_panels[1]
    assert second_alarm.device_info["identifiers"] == {(DOMAIN, "simulated_partition_2")}
    # Partition 1 stays on the panel's device, with unchanged unique IDs.
    assert sim.alarm.device_info["identifiers"] == {(DOMAIN, "simulated")}
    assert sim.entity("Sigma Partition 2 Alarm Status").device_info["identifiers"] == {
        (DOMAIN, "simulated_partition_2")}
    assert sim.entity("Sigma Alarm Status").device_info["identifiers"] == {(DOMAIN, "simulated")}


# ---------------------------------------------------------------------- connection sensor


async def test_connection_sensor(sim_panel, monkeypatch):
    from custom_components.sigma_connect_ha import sigma_client

    monkeypatch.setattr(sigma_client, "RETRY_BACKOFF_FACTOR", 0)
    sim = await start_integration(sim_panel)
    connection = sim.entity("Sigma Panel Connection")
    assert connection.entity_category == EntityCategory.DIAGNOSTIC
    assert connection.is_on is True
    assert connection.extra_state_attributes == {"transport": "web interface", "last_error": None}

    sim_panel.empty_zones.add("1")
    await sim.refresh()  # returns the last data, but the panel was not read
    assert connection.available is True
    assert connection.is_on is False
    assert connection.extra_state_attributes["last_error"]

    sim_panel.empty_zones.clear()
    await sim.refresh()
    assert connection.is_on is True


async def test_response_time_sensor_is_disabled_by_default(sim_panel, sim_tcp_factory):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    await sim.refresh()
    response = sim.entity("Sigma Response Time")
    assert response.entity_registry_enabled_default is False
    assert response.entity_category == EntityCategory.DIAGNOSTIC
    assert isinstance(response.native_value, int)


# ---------------------------------------------------------------------- triggered


def test_triggered_bit_decodes_as_triggered():
    assert decode_part_byte(0x28) == "Triggered"
    assert decode_part_byte(0x08) == "Armed"


async def test_triggered_alarm_over_tcp(sim_panel, sim_tcp_factory, monkeypatch):
    tcp = sim_tcp_factory(sim_panel, state_bytes=STATE_BYTES)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim_panel.set_state("1", ARMED)
    tcp.triggered.add("1")
    await sim.refresh()
    assert sim.alarm.alarm_state.value == "triggered"
    assert sim.entity("Sigma Alarm Status").native_value == "Triggered"

    # The web page has no wording for an alarm, so the minute's web read changes nothing.
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    await sim.refresh()
    assert sim.alarm.alarm_state.value == "triggered"
    assert 0x28 not in sim.coordinator._tcp_states

    await sim.alarm.async_alarm_disarm()
    await sim.settle()
    assert tcp.commands == ["disarm=1"]
    assert sim.alarm.alarm_state.value == "disarmed"


# ---------------------------------------------------------------------- bypass


async def test_no_bypass_switches_over_the_web(sim_panel):
    sim = await start_integration(sim_panel)
    assert sim.switches == []


async def test_bypass_switches(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel, state_bytes=STATE_BYTES)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    switches = _switches(sim)
    assert sorted(switches) == ["Sigma Zone 1 - Front Door Bypass", "Sigma Zone 2 - Back Door Bypass",
                                "Sigma Zone 3 - Window Bypass"]
    front = switches["Sigma Zone 1 - Front Door Bypass"]
    assert front.entity_category == EntityCategory.CONFIG  # not exposed to voice assistants
    assert front.is_on is False
    assert switches["Sigma Zone 3 - Window Bypass"].is_on is True

    await front.async_turn_on()
    await sim.settle()
    assert tcp.commands == ["bypass_on=1"]
    assert sim_panel.partitions["1"].zones[0].bypassed is True
    assert front.is_on is True
    assert sim.entity("Sigma Zone 1 - Front Door Bypass").native_value is True  # the sensor

    await front.async_turn_off()
    await sim.settle()
    assert tcp.commands == ["bypass_on=1", "bypass_off=1"]
    assert front.is_on is False
    assert sim_panel.commands == []  # nothing over the web interface


async def test_bypass_already_in_state_sends_nothing(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    await _switches(sim)["Sigma Zone 3 - Window Bypass"].async_turn_on()
    await sim.settle()
    assert tcp.commands == []


async def test_refused_bypass_is_reported_and_sent_once(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    tcp.refuse_commands = "Partition armed"
    with pytest.raises(HomeAssistantError, match="Partition armed"):
        await _switches(sim)["Sigma Zone 1 - Front Door Bypass"].async_turn_on()
    await sim.settle()
    assert tcp.commands == ["bypass_on=1"]
    assert sim_panel.partitions["1"].zones[0].bypassed is False


async def test_bypass_is_never_resent_when_the_outcome_is_unknown(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    # The connection drops right after the command went out.
    sim.coordinator.tcp.bypass = MagicMock(side_effect=coordinator_module.TcpError("closed"))
    result = await sim.hass.async_add_executor_job(sim.coordinator.perform_bypass, "1", "1", True)
    assert result is False  # logged as unknown, never sent again
    sim.coordinator.tcp.bypass.assert_called_once()


async def test_two_pin_bypass_uses_partition_2s_pin(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel, state_bytes=STATE_BYTES)
    sim = await start_integration(panel, tcp=tcp, options={"partition_2_pin": "5678"})
    await sim.refresh()
    garage = _switches(sim)["Sigma Partition 2 Zone 5 - Garage Bypass"]
    assert garage.device_info["identifiers"] == {(DOMAIN, "simulated_partition_2")}
    await garage.async_turn_on()
    await sim.settle()
    assert tcp.commands == ["bypass_on=5"]
    assert panel.partitions["2"].zones[0].bypassed is True
    assert garage.is_on is True


# ---------------------------------------------------------------------- partition discovery


async def test_unused_advertised_partition_is_not_discovered(sim_panel, sim_tcp_factory, caplog):
    # Like the real firmware 12.0 panel: PARMASK=03, one partition, partition=2 answers for 1.
    tcp = sim_tcp_factory(sim_panel, parmask=0x03)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    assert sim.coordinator.partition_ids == ("1",)
    assert len(sim.alarm_panels) == 1
    assert "could not check" not in caplog.text


async def test_shared_pin_discovers_partition_2(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(partitions=2)  # classic: PIN 1234 reaches both partitions
    tcp = sim_tcp_factory(panel, state_bytes=STATE_BYTES)
    sim = await start_integration(panel, tcp=tcp)
    assert sim.coordinator.partition_ids == ("1", "2")
    await sim.refresh()

    second = sim.alarm_panels[1]
    assert second.name == "Sigma Alarm Partition 2"
    assert sim.alarm.unique_id == "sigma_connect_ha_simulated_panel"  # unchanged
    assert sorted(_zones(sim)) == [
        "Sigma Partition 2 Zone 5 - Garage", "Sigma Partition 2 Zone 6 - Shed",
        "Sigma Zone 1 - Front Door", "Sigma Zone 2 - Back Door", "Sigma Zone 3 - Window"]

    await second.async_alarm_arm_away()
    await sim.settle()
    assert tcp.commands == ["arm=2"]
    assert panel.state("2") == ARMED and panel.state("1") == DISARMED
    assert second.alarm_state.value == "armed_away"
    assert sim.alarm.alarm_state.value == "disarmed"


async def test_pin_for_one_partition_does_not_discover(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel)
    sim = await start_integration(panel, tcp=tcp)
    assert sim.coordinator.partition_ids == ("1",)


async def test_web_mode_never_discovers(sim_panel_factory):
    panel = sim_panel_factory(partitions=2)
    sim = await start_integration(panel)
    assert sim.coordinator.partition_ids == ("1",)


# ---------------------------------------------------------------------- history


def test_parse_history():
    page = parse_history([
        "#EventsStart#",
        "12 27-11-2026 21:05 1 3 Συναγερμός ζώνη 2",
        "something else",
        "#EventsMore#",
    ])
    assert page.has_more is True
    assert page.records == [
        {"index": 12, "date": "27-11-2026", "time": "21:05", "partition": 1, "icon": 3,
         "description": "Συναγερμός ζώνη 2"},
        {"raw": "something else"},
    ]


async def test_history_pages(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    tcp.history["events"] = [
        "3 28-11-2026 10:00 1 1 Αφόπλιση", "2 28-11-2026 09:00 1 2 Όπλιση", "1 27-11-2026 08:00 1 3 Βλάβη"]
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    first = await sim.hass.async_add_executor_job(sim.coordinator.get_history, "1", "events", 1, None)
    assert [r["index"] for r in first.records] == [3, 2] and first.has_more
    rest = await sim.hass.async_add_executor_job(sim.coordinator.get_history, "1", "events", 3, None)
    assert [r["index"] for r in rest.records] == [1] and not rest.has_more
    await sim.refresh()  # polling goes on afterwards
    assert sim.alarm.alarm_state.value == "disarmed"


async def test_history_not_supported_by_the_panel(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    tcp.no_history = True
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    with pytest.raises(HomeAssistantError, match="Unknown command"):
        await sim.hass.async_add_executor_job(sim.coordinator.get_history, "1", "events", 1, None)


async def test_history_needs_tcp(sim_panel):
    sim = await start_integration(sim_panel)
    with pytest.raises(HomeAssistantError, match="native TCP"):
        sim.coordinator.get_history("1", "events")


async def test_get_history_action(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    tcp.history["actions"] = ["5 28-11-2026 10:00 1 4 Όπλιση από χρήστη 1"]
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    registered = {}
    sim.hass.services.has_service = lambda *a: False
    sim.hass.services.async_register = lambda domain, name, handler, **kw: registered.update(
        {name: (handler, kw)})
    services.async_register_services(sim.hass)
    handler, kwargs = registered["get_history"]
    assert kwargs["supports_response"].value == "only"

    call = MagicMock()
    call.data = services.SCHEMA({"kind": "actions"})
    result = await handler(call)
    assert result == {"partition": 1, "kind": "actions", "has_more": False, "records": [
        {"index": 5, "date": "28-11-2026", "time": "10:00", "partition": 1, "icon": 4,
         "description": "Όπλιση από χρήστη 1"}]}

    call.data = services.SCHEMA({"date": "2026-11-28", "start": 2})
    with pytest.raises(HomeAssistantError, match="either a date"):
        await handler(call)


def test_history_by_date_command():
    from custom_components.sigma_connect_ha.tcp_client import SigmaTcpClient

    client = SigmaTcpClient("unused", "1234")
    sent = []
    client._sock = MagicMock()
    client._send = sent.append
    client._framed = lambda starts, ends: [starts[0], ends[0]]
    client.history(2, "events", day=date(2026, 11, 28))
    client.history(1, "actions", start=11)
    assert sent == ["events=2,28-11-2026", "action_from=1,11"]


# ---------------------------------------------------------------------- diagnostics


async def test_diagnostics_hide_credentials(sim_panel, sim_tcp_factory):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel),
                                  options={"pin": "1234", "partition_2_pin": ""})
    await sim.refresh()
    sim.entry.data = {**sim.entry.data, "host": "192.168.1.10"}
    result = await diagnostics.async_get_config_entry_diagnostics(sim.hass, sim.entry)
    text = repr(result)
    for secret in ("1234", "secret", "admin", "192.168.1.10"):
        assert secret not in text
    assert result["connection"]["transport"] == "tcp"
    assert result["panel"]["firmware"] == "12.0"
    assert result["data"]["zones"][0]["description"] == "Front Door"


# ---------------------------------------------------------------------- history sensors


def _history_panel(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel, state_bytes=STATE_BYTES)
    tcp.history_page = 10
    tcp.history["events"] = ["2 28-11-2026 00:05 0 37 KΩΔIKOΣ TEST", "1 27-11-2026 00:05 0 37 KΩΔIKOΣ TEST"]
    tcp.history["actions"] = ["1 28-11-2026 12:42 1 5 AΦOΠΛIΣH AΠO KΩΔIKO 1"]
    return tcp


async def test_history_sensors(sim_panel, sim_tcp_factory):
    tcp = _history_panel(sim_panel, sim_tcp_factory)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    events, actions = sim.entity("Sigma Last Event"), sim.entity("Sigma Last Action")
    assert events.native_value == "KΩΔIKOΣ TEST"
    assert events.extra_state_attributes["time"] == "28-11-2026 00:05"
    assert len(events.extra_state_attributes["records"]) == 2
    assert "records" in events._unrecorded_attributes
    assert actions.native_value == "AΦOΠΛIΣH AΠO KΩΔIKO 1"
    assert actions.extra_state_attributes["records"] == [
        {"time": "28-11-2026 12:42", "partition": 1, "description": "AΦOΠΛIΣH AΠO KΩΔIKO 1"}]


async def test_history_is_read_once_a_minute_and_after_a_command(sim_panel, sim_tcp_factory, monkeypatch):
    monkeypatch.setattr(coordinator_module, "HISTORY_FOLLOW_UPS", (0.0,))
    tcp = _history_panel(sim_panel, sim_tcp_factory)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    tcp.received.clear()
    await sim.refresh()
    assert not [line for line in tcp.received if "_from=" in line]  # not on every poll

    tcp.history["actions"].insert(0, "2 28-11-2026 18:00 1 4 OΠΛIΣH AΠO KΩΔIKO 1")
    await sim.alarm.async_alarm_arm_away()
    await sim.settle()
    assert sim.entity("Sigma Last Action").native_value == "OΠΛIΣH AΠO KΩΔIKO 1"


async def test_panel_without_history_is_not_asked_again(sim_panel, sim_tcp_factory, monkeypatch):
    tcp = sim_tcp_factory(sim_panel)
    tcp.no_history = True
    monkeypatch.setattr(coordinator_module, "HISTORY_REFRESH", 0)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    assert sim.alarm.alarm_state.value == "disarmed"  # the poll still works
    assert sim.entity("Sigma Last Event").native_value is None
    tcp.received.clear()
    await sim.refresh()
    assert not [line for line in tcp.received if "_from=" in line]


async def test_failed_history_read_keeps_polling(sim_panel, sim_tcp_factory, monkeypatch):
    tcp = _history_panel(sim_panel, sim_tcp_factory)
    sim = await start_integration(sim_panel, tcp=tcp)
    sim.coordinator.tcp.history = MagicMock(side_effect=coordinator_module.TcpError("timed out"))
    sim.coordinator._history_at = float("-inf")
    await sim.refresh()
    assert sim.alarm.alarm_state.value == "disarmed"
    assert sim.coordinator._history_supported is True  # tried again later, not given up
    sim.coordinator.tcp.history.reset_mock()
    await sim.refresh()
    sim.coordinator.tcp.history.assert_not_called()  # waits HISTORY_RETRY


async def test_no_history_sensors_over_the_web(sim_panel):
    sim = await start_integration(sim_panel)
    assert not [e for e in sim.sensors if "_history_" in e.unique_id]


async def test_history_follow_ups_after_a_keypad_change(sim_panel, sim_tcp_factory, monkeypatch):
    monkeypatch.setattr(coordinator_module, "HISTORY_FOLLOW_UPS", (0.0,))
    tcp = _history_panel(sim_panel, sim_tcp_factory)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    await sim.refresh()  # the minute's read is done; the state is known

    sim_panel.set_state("1", ARMED)  # armed at the keypad
    tcp.history["actions"].insert(0, "2 28-11-2026 18:00 1 4 OΠΛIΣH AΠO KΩΔIKO 2")
    await sim.refresh()
    assert sim.entity("Sigma Last Action").native_value == "OΠΛIΣH AΠO KΩΔIKO 2"


def test_history_follow_ups_are_spread_over_half_a_minute():
    assert coordinator_module.HISTORY_FOLLOW_UPS[0] >= 1  # the panel writes its log a moment later
    assert coordinator_module.HISTORY_FOLLOW_UPS[-1] <= coordinator_module.HISTORY_REFRESH


async def test_history_sensors_read_several_pages(sim_panel, sim_tcp_factory, monkeypatch):
    monkeypatch.setattr(coordinator_module, "HISTORY_RECORDS", 5)
    tcp = sim_tcp_factory(sim_panel)  # two records per page
    tcp.history["actions"] = [f"{n} 28-11-2026 10:{n:02d} 1 4 OΠΛIΣH {n}" for n in range(1, 9)]
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    records = sim.entity("Sigma Last Action").extra_state_attributes["records"]
    assert [r["description"] for r in records] == [f"OΠΛIΣH {n}" for n in range(1, 6)]
    assert [line for line in tcp.received if line.startswith("action_from=")] == [
        "action_from=1,1", "action_from=1,3", "action_from=1,5"]


# ---------------------------------------------------------------------- back to the web


def _unique_ids(sim):
    return [e.unique_id for e in sim.sensors + sim.alarm_panels + sim.binary_sensors + sim.switches]


async def test_switching_back_to_the_web_removes_tcp_only_entities(sim_panel_factory, sim_tcp_factory):
    from custom_components.sigma_connect_ha.helpers import stale_unique_ids

    panel = sim_panel_factory(partitions=2)  # one PIN reaching both partitions, found over TCP
    tcp_sim = await start_integration(panel, tcp=sim_tcp_factory(panel))
    web_sim = await start_integration(sim_panel_factory())
    before, web = _unique_ids(tcp_sim), set(_unique_ids(web_sim))

    stale = stale_unique_ids(before, native_tcp=False, partitions=("1",))
    assert stale and all(uid not in web for uid in stale)
    assert {uid for uid in before if uid not in stale} <= web  # everything else the web still provides
    assert any(uid.endswith("_bypass_switch") for uid in stale)
    assert any("_history_" in uid for uid in stale)
    assert any("partition_2" in uid for uid in stale)


def test_nothing_is_removed_over_tcp_or_with_a_second_pin():
    from custom_components.sigma_connect_ha.helpers import stale_unique_ids

    uids = ["x_zone_1_bypass_switch", "x_history_events", "x_panel_partition_2", "x_zone_1_open"]
    assert stale_unique_ids(uids, native_tcp=True, partitions=("1",)) == []
    # Two PINs over the web: partition 2 stays, the TCP-only entities go.
    assert stale_unique_ids(uids, native_tcp=False, partitions=("1", "2")) == [
        "x_zone_1_bypass_switch", "x_history_events"]


def test_stale_entities_and_the_partition_2_device_are_removed(monkeypatch):
    import custom_components.sigma_connect_ha as integration

    entries = [MagicMock(unique_id=u, entity_id=f"e.{n}") for n, u in enumerate(
        ["s_zone_1_bypass_switch", "s_history_events", "s_partition_2_zone_5_open", "s_zone_1_open"])]
    ent_reg, dev_reg = MagicMock(), MagicMock()
    monkeypatch.setattr(integration.er, "async_get", lambda hass: ent_reg)
    monkeypatch.setattr(integration.er, "async_entries_for_config_entry", lambda reg, entry_id: entries)
    monkeypatch.setattr(integration.dr, "async_get", lambda hass: dev_reg)
    devices = [MagicMock(id="d1", identifiers={("sigma_connect_ha", "s")}),
               MagicMock(id="d2", identifiers={("sigma_connect_ha", "s_partition_2")})]
    monkeypatch.setattr(integration.dr, "async_entries_for_config_entry", lambda reg, entry_id: devices)
    coordinator = MagicMock(tcp=None, partition_ids=("1",))
    integration._remove_stale_entities(MagicMock(), MagicMock(entry_id="s"), coordinator)
    assert [c.args[0] for c in ent_reg.async_remove.call_args_list] == ["e.0", "e.1", "e.2"]
    dev_reg.async_remove_device.assert_called_once_with("d2")  # only the partition 2 device


# ---------------------------------------------------------------------- panel address


@pytest.mark.parametrize("entered", [
    "192.168.178.21", "192.168.178.21:5053", "http://192.168.178.21:5053", "https://192.168.178.21",
    "http://192.168.178.21:5053/login.html:5053",  # seen in the analytics, with 0 zones
    "http://192.168.178.21:5053/station1.html:5053",
    "http://192.168.178.21:5053/:5053", "http://192.168.178.21/", " 192.168.178.21:5053/ ",
    "192.168.178.21/login.html", "http://192.168.178.21:5053/panel.html?x=1",
])
def test_panel_address_is_reduced_to_the_host(entered):
    assert coordinator_module.sanitize_host(entered) == "192.168.178.21"


def test_panel_host_name_is_kept():
    assert coordinator_module.sanitize_host("http://alarm.local:5053/login.html") == "alarm.local"
