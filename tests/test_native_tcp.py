"""Native TCP (port 5052): protocol parsing, the client, and the drop-in behaviour."""
import socket
import time

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.sigma_connect_ha import coordinator as coordinator_module
from custom_components.sigma_connect_ha.tcp_client import (
    SigmaTcpClient,
    TcpAuthError,
    TcpError,
    TcpPartitionError,
    parse_status,
)
from tests.simulator.integration import start_integration
from tests.simulator.panel import ARMED, DISARMED, PERIMETER

# Captured on the real test panel (Ixion, firmware 12.0, one partition in use).
LIVE_BLOCK = [
    "PARMASK=03",
    "PART=   00,00,00,00",
    "MASK=   00,00,00,00,00,00,00,00,7F,7F",
    "ZONES=  00,00,00,00,00,00,00,00,2E,20",
    "BYPASS= 00,00,00,00,00,00,00,00,00,00",
    "Partition: 1",
    "PGMMASK= 00", "PGM= 00", "TEMPMSK= 00", "TEMP= 00", "THERMSK= 00", "THERM= 00",
]


def _web_requests(panel):
    return [path for _, path in panel.requests]


def _web_reads(panel):
    """Web requests other than logging out (which frees the panel for TCP)."""
    return [path for path in _web_requests(panel) if path != "logout.html"]


# ---------------------------------------------------------------------- protocol


def test_parse_live_status_block():
    status = parse_status(LIVE_BLOCK)
    assert status.partition == 1
    assert status.partitions == (1, 2)
    assert status.part_byte(1) == 0x00
    assert sorted(status.zones) == [1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15]
    assert sorted(n for n, z in status.zones.items() if z.open) == [6, 10, 11, 12, 14]
    assert not any(z.bypassed for z in status.zones.values())


def test_parse_rejects_incomplete_block():
    with pytest.raises(TcpError):
        parse_status(["PARMASK=03", "THERM= 00"])


@pytest.mark.parametrize("pin, usable", [("1234", True), ("", False), (None, False),
                                         ("12a4", False), ("１２３４", False)])
def test_only_numeric_pins_are_used(pin, usable):
    assert SigmaTcpClient.pin_usable(pin) is usable


# ---------------------------------------------------------------------- client


def test_client_reads_status_and_firmware(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel, trailing_alarm_line=True)
    client = SigmaTcpClient(*tcp.address[:1], "1234", port=tcp.address[1])
    try:
        status = client.status(1)
        assert client.firmware == "12.0"
        assert status.partition == 1
        assert {n: z.open for n, z in status.zones.items()} == {1: False, 2: True, 3: False}
        assert status.zones[3].bypassed
        # A trailing ALARM= line after THERM must not break the next read.
        assert client.status(1).partition == 1
    finally:
        client.close()


async def test_firmware_and_model_come_from_the_login_page(sim_panel, sim_tcp_factory):
    web_only = await start_integration(sim_panel)
    client = web_only.coordinator.client
    assert (client.panel_model, client.panel_firmware, client.module_version) == ("AEOLUS", "12.0", "1.3.9")
    assert web_only.coordinator.firmware == "12.0"


def test_client_wrong_pin(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    client = SigmaTcpClient(tcp.address[0], "9999", port=tcp.address[1])
    with pytest.raises(TcpAuthError):
        client.status(1)
    assert not client.connected


def test_client_pin_scope(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel)
    client = SigmaTcpClient(tcp.address[0], "1234", port=tcp.address[1])
    try:
        assert client.status(1).partition == 1
        with pytest.raises(TcpPartitionError):
            client.status(2)
    finally:
        client.close()


# ---------------------------------------------------------------------- drop-in


async def test_entities_are_identical_with_tcp(sim_panel_factory, sim_tcp_factory):
    web_only = await start_integration(sim_panel_factory())
    await web_only.refresh()
    panel = sim_panel_factory()
    with_tcp = await start_integration(panel, tcp=sim_tcp_factory(panel))
    await with_tcp.refresh()
    assert with_tcp.coordinator.transport == "tcp"
    assert web_only.coordinator.transport == "http"
    assert with_tcp.snapshot() == web_only.snapshot()


async def test_polls_over_tcp_without_web_requests(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()  # first TCP poll checks state byte 00 on the web interface once
    sim_panel.clear_log()

    sim_panel.partitions["1"].zones[0].open = True
    await sim.refresh()
    await sim.refresh()

    assert _web_requests(sim_panel) == []
    assert sim.entity("Sigma Zone 1 - Front Door Status").native_value == "Open"
    assert sim.entity("Sigma Battery Voltage").native_value == 13.5
    assert sim.coordinator.update_interval.total_seconds() == 0.5  # the TCP default


async def test_analytics_report_the_tcp_connection(sim_panel, sim_tcp_factory):
    await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel), options={"tcp_update_interval": 0.2})
    assert len(sim_panel.analytics) == 1
    config = sim_panel.analytics[0]["config"]
    assert config["transport"] == "tcp" and config["tcp_update_interval"] == 0.2


async def test_configured_interval_is_used(sim_panel, sim_tcp_factory):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel),
                                  options={"tcp_update_interval": 0.4, "update_interval": 10})
    await sim.refresh()
    assert sim.coordinator.transport == "tcp"
    assert sim.coordinator.update_interval.total_seconds() == 0.4


async def test_state_comes_from_tcp_and_the_web_read_corrects_it(sim_panel, sim_tcp_factory, monkeypatch):
    # 0x41 decodes as disarmed; the panel's web page says armed.
    tcp = sim_tcp_factory(sim_panel, state_bytes={DISARMED: 0x00, ARMED: 0x41, PERIMETER: 0x04})
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    sim_panel.set_state("1", ARMED)
    sim_panel.clear_log()
    await sim.refresh()
    assert _web_reads(sim_panel) == []  # no extra web read for a new state byte
    assert sim.alarm.alarm_state.value == "disarmed"  # the decoding, until the next web read

    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    await sim.refresh()  # the periodic web read shows armed and corrects it
    assert sim.alarm.alarm_state.value == "armed_away"
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 60)
    sim_panel.clear_log()
    await sim.refresh()
    assert _web_reads(sim_panel) == []
    assert sim.alarm.alarm_state.value == "armed_away"


def test_confirmed_firmware_12_values_are_known_from_the_start():
    from custom_components.sigma_connect_ha.coordinator import KNOWN_STATE_BYTES

    assert KNOWN_STATE_BYTES == {0x00: "Disarmed", 0x08: "Armed", 0x0A: "Armed Perimeter"}


async def test_battery_is_refreshed_from_the_web(sim_panel, sim_tcp_factory, monkeypatch):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    await sim.refresh()
    sim_panel.battery_volt = 12.1
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    await sim.refresh()
    assert sim.entity("Sigma Battery Voltage").native_value == 12.1
    assert sim.coordinator.transport == "tcp"


async def test_incomplete_web_page_is_reread_in_the_same_session(sim_panel, sim_tcp_factory, monkeypatch, caplog):
    # On the real panel the first web page after a TCP session was sometimes incomplete.
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    await sim.refresh()
    sim_panel.battery_volt = 12.2
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    client = sim.coordinator.client
    real = client.parse_zones_html
    calls = []

    def flaky(soup):
        calls.append(1)
        data = real(soup)
        return {**data, "zones": []} if len(calls) == 1 else data

    monkeypatch.setattr(client, "parse_zones_html", flaky)
    sim_panel.clear_log()
    await sim.refresh()
    assert len(calls) == 2
    assert sim_panel.requests.count(("POST", "login.html")) == 1  # one login for both reads
    assert sim.entity("Sigma Battery Voltage").native_value == 12.2
    assert "web read failed" not in caplog.text
    assert sim.coordinator.transport == "tcp"


async def test_failed_web_read_keeps_the_readings_and_polling_goes_on(sim_panel, sim_tcp_factory, monkeypatch):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    monkeypatch.setattr(sim.coordinator, "_read_web_once", lambda: (_ for _ in ()).throw(ValueError("down")))
    sim_panel.partitions["1"].zones[0].open = True
    await sim.refresh()
    assert sim.entity("Sigma Battery Voltage").native_value == 13.5
    assert sim.entity("Sigma Zone 1 - Front Door Status").native_value == "Open"
    assert sim.coordinator._consecutive_failures == 0


async def test_tcp_login_after_the_web_read_is_not_retried_in_the_poll(sim_panel, sim_tcp_factory, monkeypatch):
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    real = sim.coordinator.tcp.status
    calls = []

    def slow_after_web(partition=1):
        calls.append(1)
        if len(calls) == 2:  # the first login after the web read
            raise TcpError("timed out")
        return real(partition)

    monkeypatch.setattr(sim.coordinator.tcp, "status", slow_after_web)
    await sim.refresh()  # fails, keeps the last data
    assert len(calls) == 2
    assert sim.coordinator._consecutive_failures == 1
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 60)
    await sim.refresh()  # the next poll reconnects
    assert sim.coordinator._consecutive_failures == 0


# ---------------------------------------------------------------------- commands


@pytest.mark.parametrize("method, command, expected, state", [
    ("async_alarm_arm_away", "arm=1", "armed_away", ARMED),
    ("async_alarm_arm_home", "home=1", "armed_home", PERIMETER),
])
async def test_commands_go_over_tcp(sim_panel, sim_tcp_factory, monkeypatch,
                                    method, command, expected, state):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    await getattr(sim.alarm, method)()
    await sim.settle()

    assert tcp.commands == [command]
    assert sim_panel.commands == []  # nothing sent over the web interface
    assert sim_panel.state("1") == state
    assert sim.alarm.alarm_state.value == expected

    await sim.alarm.async_alarm_disarm()
    await sim.settle()
    assert tcp.commands == [command, "disarm=1"]
    assert sim.alarm.alarm_state.value == "disarmed"


async def test_commands_never_read_the_web(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel, state_bytes={DISARMED: 0x00, ARMED: 0x08, PERIMETER: 0x0A})
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim_panel.clear_log()

    await sim.alarm.async_alarm_arm_away()
    await sim.settle()
    assert sim.alarm.alarm_state.value == "armed_away"
    await sim.alarm.async_alarm_disarm()
    await sim.settle()
    assert sim.alarm.alarm_state.value == "disarmed"
    assert _web_reads(sim_panel) == []


async def test_already_in_state_sends_nothing(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    await sim.alarm.async_alarm_disarm()
    await sim.settle()
    assert tcp.commands == []


async def test_refused_command_is_reported_and_sent_once(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    tcp.refuse_commands = "Open zones"

    with pytest.raises(HomeAssistantError, match="Open zones"):
        await sim.alarm.async_alarm_arm_away()
    await sim.settle()
    assert tcp.commands == ["arm=1"]
    assert sim_panel.commands == []
    assert sim_panel.state("1") == DISARMED


async def test_command_is_never_resent_when_the_outcome_is_unknown(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    tcp.drop_after_command = True

    await sim.alarm.async_alarm_arm_away()
    await sim.settle()
    assert tcp.commands == ["arm=1"]
    assert sim_panel.commands == []  # no second attempt over the web interface either
    assert sim.alarm.alarm_state.value == "armed_away"  # the refresh afterwards reads it


# ---------------------------------------------------------------------- failures


@pytest.fixture
def no_backoff(monkeypatch):
    from custom_components.sigma_connect_ha import sigma_client

    monkeypatch.setattr(sigma_client, "RETRY_BACKOFF_FACTOR", 0)


async def test_rejected_pin_is_never_retried_and_never_uses_the_web(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    sim.coordinator._tcp_pins["1"] = "9999"
    sim_panel.clear_log()

    for _ in range(4):
        try:
            await sim.refresh()
        except UpdateFailed as err:
            assert "check the PIN" in str(err)
    assert tcp.rejected_logins == 1
    assert _web_reads(sim_panel) == []  # no switch to the web interface
    assert not sim.alarm.available or sim.coordinator._consecutive_failures >= 3

    with pytest.raises(HomeAssistantError, match="check the PIN"):
        await sim.alarm.async_alarm_arm_away()
    assert tcp.commands == []


async def test_closed_port_does_not_switch_to_the_web(sim_panel, no_backoff):
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()

    sim = await start_integration(sim_panel, options={"transport": "tcp"})
    sim.coordinator.tcp.host, sim.coordinator.tcp.port = "127.0.0.1", port
    sim_panel.clear_log()
    await sim.refresh()  # keeps the last data for now, as the web interface does
    assert sim.coordinator.transport == "tcp"
    assert sim.coordinator._consecutive_failures == 1
    assert _web_reads(sim_panel) == []


async def test_dropped_connection_reconnects_in_the_same_poll(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    logins = tcp.logins
    tcp.kick()  # someone opened the web interface

    sim_panel.clear_log()
    await sim.refresh()
    assert tcp.logins == logins + 1
    assert sim.coordinator._consecutive_failures == 0
    assert sim_panel.requests == []


async def test_unloaded_instance_never_reconnects(sim_panel, sim_tcp_factory, no_backoff):
    # After a reload, the old instance's last poll must not fight the new one.
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    logins = tcp.logins
    sim.coordinator.stop()
    sim_panel.clear_log()

    await sim.coordinator._async_update_data()  # last data, or UpdateFailed: either way no I/O
    assert tcp.logins == logins
    assert _web_reads(sim_panel) == []


async def test_failed_tcp_poll_is_not_retried_inside_the_poll(sim_panel, sim_tcp_factory, monkeypatch):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    calls = []

    def failing(partition=1):
        calls.append(1)
        raise TcpError("timed out")

    monkeypatch.setattr(sim.coordinator.tcp, "status", failing)
    await sim.refresh()  # keeps the last data
    assert calls == [1]
    assert sim.coordinator._consecutive_failures == 1


async def test_panel_saying_already_armed_counts_as_done(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel, state_bytes={DISARMED: 0x00, ARMED: 0x08, PERIMETER: 0x0A})
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim_panel.set_state("1", ARMED)  # armed at the keypad since the last poll
    tcp.refuse_commands = "Partition is armed"

    await sim.alarm.async_alarm_arm_away()
    await sim.settle()
    assert tcp.commands == ["arm=1"]
    assert sim.alarm.alarm_state.value == "armed_away"


async def test_command_while_tcp_is_down_is_an_error(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim.coordinator.tcp.close()
    sim.coordinator.tcp.port = 1  # nothing listens there

    with pytest.raises(HomeAssistantError, match="unavailable"):
        await sim.alarm.async_alarm_arm_away()
    assert tcp.commands == [] and sim_panel.commands == []


@pytest.mark.parametrize("options", [{}, {"transport": "http"}])
async def test_web_is_the_default(sim_panel, sim_tcp_factory, options):
    tcp = sim_tcp_factory(sim_panel)
    # Not passing tcp= to the harness: the entry's own options decide.
    sim = await start_integration(sim_panel, options=options)
    await sim.refresh()
    assert sim.coordinator.tcp is None
    assert tcp.logins == 0


# ---------------------------------------------------------------------- two partitions


async def _two_pin(sim_panel_factory, sim_tcp_factory, **options):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel, state_bytes={DISARMED: 0x00, ARMED: 0x08, PERIMETER: 0x0A})
    sim = await start_integration(panel, tcp=tcp, options={"partition_2_pin": "5678", **options})
    await sim.refresh()
    return panel, tcp, sim


async def test_two_pin_entities_are_identical_with_tcp(sim_panel_factory, sim_tcp_factory):
    web_panel = sim_panel_factory(mode="pin_scoped")
    web_only = await start_integration(web_panel, options={"partition_2_pin": "5678"})
    await web_only.refresh()
    _, _, with_tcp = await _two_pin(sim_panel_factory, sim_tcp_factory)
    assert with_tcp.coordinator.transport == "tcp"
    assert with_tcp.snapshot() == web_only.snapshot()


async def test_two_pin_stays_with_one_pin_between_switches(sim_panel_factory, sim_tcp_factory, monkeypatch):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    clock = _hold_clock(monkeypatch)
    await _on_partition(sim, clock, "1")
    panel.clear_log()
    logins = tcp.logins
    panel.partitions["1"].zones[0].open = True
    panel.partitions["2"].zones[0].open = True  # zone 5, Garage

    for _ in range(5):
        await sim.refresh()
    zone = panel.partitions["1"].zones[0]
    assert sim.entity(f"Sigma Zone {zone.zone} - {zone.description} Status").native_value == "Open"
    assert sim.entity("Sigma Partition 2 Zone 5 - Garage Status").native_value == "Closed"
    assert tcp.logins == logins  # the session stays with one PIN

    clock.now += coordinator_module.TCP_PARTITION_HOLD
    await sim.refresh()
    assert sim.entity("Sigma Partition 2 Zone 5 - Garage Status").native_value == "Open"
    assert tcp.logins == logins + 1  # one switch, and it stays with that PIN now
    await sim.refresh()
    assert tcp.logins == logins + 1
    assert _web_reads(panel) == []


class _Clock:
    """The time module with a monotonic clock the test moves, and no waiting."""

    def __init__(self):
        self.now = time.monotonic()

    def monotonic(self):
        return self.now

    def sleep(self, _seconds):
        pass


def _hold_clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(coordinator_module, "time", clock)
    return clock


async def _on_partition(sim, clock, partition):
    """Poll until the session has just switched to ``partition``."""
    for _ in range(3):
        clock.now += coordinator_module.TCP_PARTITION_HOLD
        await sim.refresh()
        if sim.coordinator._tcp_partition == partition:
            return
    raise AssertionError("never switched")


@pytest.mark.parametrize("current, other", [("1", "2"), ("2", "1")])
async def test_two_pin_state_change_is_read_at_once_with_its_own_pin(
        sim_panel_factory, sim_tcp_factory, monkeypatch, current, other):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    clock = _hold_clock(monkeypatch)
    await _on_partition(sim, clock, current)
    logins = tcp.logins
    alarm = sim.alarm_panels[int(other) - 1]

    panel.partitions[other].state = ARMED  # at the keypad
    panel.partitions[other].zones[0].bypassed = True
    await sim.refresh()
    assert alarm.alarm_state.value == "armed_away"
    assert sim.alarm_panels[int(current) - 1].alarm_state.value == "disarmed"
    data = sim.coordinator.data if other == "1" else sim.coordinator.data["partition_2"]
    assert data["zones_bypassed"] is True  # its zones were read again too
    assert tcp.logins == logins + 1

    tcp.triggered.add(current)  # an alarm on the partition the session has just left
    await sim.refresh()
    assert sim.alarm_panels[int(current) - 1].alarm_state.value == "triggered"
    assert alarm.alarm_state.value == "armed_away"
    assert tcp.logins == logins + 2
    await sim.refresh()
    assert tcp.logins == logins + 2  # settled: no more switching
    assert sim.coordinator._tcp_shared_state


async def test_two_pin_panel_that_hides_the_other_state_is_read_on_every_poll(
        sim_panel_factory, sim_tcp_factory, monkeypatch, caplog):
    caplog.set_level("INFO")
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    clock = _hold_clock(monkeypatch)
    tcp.hide_other_states = True
    second = sim.alarm_panels[1]
    await _on_partition(sim, clock, "1")
    panel.partitions["2"].state = ARMED
    await sim.refresh()
    assert second.alarm_state.value == "disarmed"  # not visible from partition 1's session

    clock.now += coordinator_module.TCP_PARTITION_HOLD
    for _ in range(8):  # once read with its own PIN, the state never goes back
        await sim.refresh()
        assert second.alarm_state.value == "armed_away"
        assert sim.alarm.alarm_state.value == "disarmed"
        clock.now += 1
    clock.now += coordinator_module.TCP_PARTITION_HOLD
    for _ in range(3):
        await sim.refresh()
        clock.now += coordinator_module.TCP_PARTITION_HOLD
    assert not sim.coordinator._tcp_shared_state
    assert caplog.text.count("reading both on every poll") == 1

    logins = tcp.logins
    panel.partitions["2"].state = DISARMED
    panel.partitions["1"].state = PERIMETER
    await sim.refresh()
    assert second.alarm_state.value == "disarmed"
    assert sim.alarm.alarm_state.value == "armed_home"
    await sim.refresh()
    assert tcp.logins == logins + 2


async def test_two_pin_command_result_stays_after_the_next_polls(
        sim_panel_factory, sim_tcp_factory, monkeypatch):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    clock = _hold_clock(monkeypatch)
    await _on_partition(sim, clock, "1")
    second = sim.alarm_panels[1]
    for command, state in ((second.async_alarm_arm_away, "armed_away"),
                           (second.async_alarm_disarm, "disarmed")):
        await command()
        await sim.settle()
        for _ in range(3):
            assert second.alarm_state.value == state
            assert sim.alarm.alarm_state.value == "disarmed"
            await sim.refresh()
    assert tcp.commands == ["arm=2", "disarm=2"]


async def test_one_pin_for_both_partitions_reads_both_on_every_poll(
        sim_panel_factory, sim_tcp_factory, monkeypatch):
    panel = sim_panel_factory(mode="classic", partitions=2)
    tcp = sim_tcp_factory(panel)
    sim = await start_integration(panel, tcp=tcp)
    _hold_clock(monkeypatch)
    await sim.refresh()
    logins = tcp.logins
    panel.partitions["2"].zones[0].open = True
    await sim.refresh()
    assert sim.coordinator.data["partition_2"]["zones"][0]["status"] == "Open"
    assert tcp.logins == logins


async def test_two_pin_tcp_keeps_the_configured_interval(sim_panel_factory, sim_tcp_factory):
    _, _, sim = await _two_pin(sim_panel_factory, sim_tcp_factory, tcp_update_interval=2)
    assert sim.coordinator.update_interval.total_seconds() == 2


async def test_two_pin_web_keeps_the_60_second_floor(sim_panel_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    sim = await start_integration(panel, options={"partition_2_pin": "5678", "update_interval": 2})
    assert sim.coordinator.update_interval.total_seconds() == 60


async def test_two_pin_commands_go_to_the_right_partition(sim_panel_factory, sim_tcp_factory):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    second = sim.alarm_panels[1]
    panel.clear_log()

    await second.async_alarm_arm_away()
    await sim.settle()
    assert tcp.commands == ["arm=2"]
    assert panel.state("2") == ARMED and panel.state("1") == DISARMED
    assert second.alarm_state.value == "armed_away"
    assert sim.alarm.alarm_state.value == "disarmed"

    await sim.alarm.async_alarm_arm_home()
    await sim.settle()
    assert tcp.commands == ["arm=2", "home=1"]
    assert sim.alarm.alarm_state.value == "armed_home"
    assert _web_reads(panel) == [] and panel.commands == []


async def test_two_pin_armed_to_stay_needs_a_disarm_first(sim_panel_factory, sim_tcp_factory):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    second = sim.alarm_panels[1]
    await second.async_alarm_arm_away()
    await sim.settle()

    with pytest.raises(HomeAssistantError, match="Disarm it manually first"):
        await second.async_alarm_arm_home()
    await sim.settle()
    assert tcp.commands == ["arm=2"]


async def test_two_pin_wrong_second_pin_is_never_retried(sim_panel_factory, sim_tcp_factory, no_backoff):
    panel, tcp, sim = await _two_pin(sim_panel_factory, sim_tcp_factory)
    sim.coordinator._tcp_pins["2"] = "9999"
    rejected = tcp.rejected_logins
    for _ in range(3):
        try:
            await sim.refresh()
        except UpdateFailed:
            pass
    assert tcp.rejected_logins == rejected + 1


async def test_two_pin_web_mode_stays_on_the_web(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel)
    sim = await start_integration(panel, options={"partition_2_pin": "5678"})
    await sim.refresh()
    assert sim.coordinator.tcp is None
    assert tcp.logins == 0
