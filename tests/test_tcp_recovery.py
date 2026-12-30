"""Native TCP: a login refused while another app is connected, poll pacing and backoff.

On 2026-11-28 tools/tcp_probe.py logged in while Home Assistant polled every 0.1 s.
The panel answered Home Assistant's reconnect with "Acces Denied", which stopped TCP
until a reload, and the stopped coordinator then polled thousands of times a second.
"""
import logging
import time

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.sigma_connect_ha import coordinator as coordinator_module
from custom_components.sigma_connect_ha import tcp_client
from tests.simulator.integration import start_integration


@pytest.fixture
def no_backoff(monkeypatch):
    from custom_components.sigma_connect_ha import sigma_client

    monkeypatch.setattr(sigma_client, "RETRY_BACKOFF_FACTOR", 0)


async def test_login_refused_while_another_app_is_connected_is_retried(
        sim_panel, sim_tcp_factory, no_backoff, caplog):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    assert sim.coordinator.tcp.connected

    tcp.deny_logins = "Acces Denied"  # the probe or the S-Mobile app is logged in
    tcp.kick()
    for _ in range(4):
        try:
            await sim.coordinator._async_update_data()  # last data, then unavailable
        except UpdateFailed:
            pass
    assert sim.coordinator._tcp_blocked is None
    assert caplog.text.count("another app is probably connected") >= 1
    assert caplog.text.count("Another app is probably connected") == 1  # warned once

    tcp.deny_logins = None  # the other app disconnected
    await sim.refresh()
    assert sim.alarm.available and sim.alarm.alarm_state.value == "disarmed"
    assert sim.coordinator.last_error is None


async def test_a_blocked_code_still_stops_tcp(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    tcp.deny_logins = "Code blocked"
    tcp.kick()
    try:
        await sim.coordinator._async_update_data()
    except Exception:
        pass
    assert sim.coordinator._tcp_blocked


async def test_a_pin_that_never_worked_still_stops_tcp(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    sim.coordinator._tcp_pins["1"] = "9999"  # never accepted by the panel
    sim.coordinator.tcp.close()
    try:
        await sim.coordinator._async_update_data()
    except Exception:
        pass
    assert sim.coordinator._tcp_blocked


async def test_refused_login_at_start_up_does_not_block(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    tcp.deny_logins = "Acces Denied"  # another app connected while Home Assistant starts
    sim = await start_integration(sim_panel, tcp=tcp)
    assert sim.coordinator._tcp_blocked is None  # the web interface accepted the PIN
    tcp.deny_logins = None
    await sim.refresh()
    assert sim.coordinator.tcp.connected


async def test_sub_second_polls_keep_their_interval(sim_panel, sim_tcp_factory, monkeypatch):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp, options={"tcp_update_interval": 0.2})
    monkeypatch.setattr(coordinator_module, "PACE_POLLS", True)
    await sim.refresh()
    started = time.monotonic()
    await sim.refresh()
    await sim.refresh()
    assert time.monotonic() - started >= 0.35  # two more polls, 0.2 s apart


async def test_failures_back_off(sim_panel, sim_tcp_factory, monkeypatch, no_backoff):
    waits = []

    async def record(seconds):
        waits.append(round(seconds))

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp, options={"tcp_update_interval": 0.1})
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "PACE_POLLS", True)
    monkeypatch.setattr(coordinator_module, "_sleep", record)
    tcp.stop()  # the panel is gone: every poll fails at once
    for _ in range(5):
        try:
            await sim.coordinator._async_update_data()
        except Exception:
            pass
    assert waits[:4] == [1, 2, 3, 3]  # a silent panel is retried every few seconds
    assert max(waits) == coordinator_module.TCP_RETRY_MAX


async def test_a_busy_panel_is_left_alone_after_one_quick_retry(
        sim_panel, sim_tcp_factory, monkeypatch, no_backoff):
    waits = []

    async def record(seconds):
        waits.append(round(seconds))

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp, options={"tcp_update_interval": 0.1})
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "PACE_POLLS", True)
    monkeypatch.setattr(coordinator_module, "_sleep", record)
    tcp.deny_logins = "Panel busy"
    tcp.kick()
    for _ in range(5):
        await sim.coordinator._async_update_data()
    assert waits[:4] == [1, 15, 15, 15]  # often busy for a moment only, so one quick retry

    tcp.deny_logins = None
    await sim.refresh()
    waits.clear()
    await sim.refresh()
    assert max(waits, default=0) == 0  # back to the normal interval


async def test_reconnecting_waits_a_moment_after_a_failure(sim_panel, sim_tcp_factory, monkeypatch):
    waits = []
    tcp = sim_tcp_factory(sim_panel)
    client = tcp_client.SigmaTcpClient(tcp.address[0], "1234", tcp.address[1])
    monkeypatch.setattr(tcp_client, "RECONNECT_DELAY", 1.0)
    monkeypatch.setattr(tcp_client.time, "sleep", waits.append)
    client.status(1)
    client.close()  # closed by us, as for the web read: no wait
    client.status(1)
    assert waits == []
    tcp.kick()
    client.status(1)  # reopened within the same call
    assert len(waits) == 1 and 0.8 < waits[0] <= 1.0
    assert client.drop == ("closed", "status")
    client.close()


async def test_a_busy_answer_on_a_live_session_is_not_followed_by_a_login(
        sim_panel, sim_tcp_factory, monkeypatch):
    tcp = sim_tcp_factory(sim_panel)
    client = tcp_client.SigmaTcpClient(tcp.address[0], "1234", tcp.address[1])
    client.status(1)
    logins = tcp.logins

    def busy(partition):
        raise tcp_client.TcpError("Panel busy")

    monkeypatch.setattr(client, "_select", busy)
    with pytest.raises(tcp_client.TcpError, match="busy"):
        client.status(1)
    assert tcp.logins == logins and client.drop == ("busy", "status")


async def test_refused_logins_keep_the_slow_backoff(sim_panel, sim_tcp_factory, monkeypatch, no_backoff):
    waits = []

    async def record(seconds):
        waits.append(round(seconds))

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp, options={"tcp_update_interval": 0.1})
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "PACE_POLLS", True)
    monkeypatch.setattr(coordinator_module, "_sleep", record)
    tcp.deny_logins = "Acces Denied"  # a refused login could count against the PIN
    tcp.kick()
    for _ in range(12):
        try:
            await sim.coordinator._async_update_data()
        except Exception:
            pass
    assert waits[:5] == [1, 2, 4, 8, 16]
    assert max(waits) == coordinator_module.TCP_FAILURE_BACKOFF_MAX


async def test_busy_panel_keeps_the_last_state(sim_panel, sim_tcp_factory, no_backoff, caplog):
    """The panel answers "Panel busy" for a few seconds, as firmware 12.0 sometimes does."""
    caplog.set_level(logging.INFO, logger="custom_components.sigma_connect_ha")
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()

    tcp.deny_logins = "Panel busy"
    tcp.kick()
    for _ in range(6):
        data = await sim.coordinator._async_update_data()  # no UpdateFailed
        assert data is sim.coordinator._last_data
    assert "Panel busy" in sim.coordinator.last_error  # the connection sensor shows it
    assert caplog.text.count("keeping the last state") == 1  # once per streak
    assert "marking unavailable" not in caplog.text

    tcp.deny_logins = None  # the panel answers again
    await sim.refresh()
    assert sim.alarm.available and sim.alarm.alarm_state.value == "disarmed"
    assert sim.coordinator.last_error is None
    assert "the panel answers again" in caplog.text


async def test_busy_panel_beyond_the_limit_goes_unavailable(
        sim_panel, sim_tcp_factory, monkeypatch, no_backoff, caplog):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    monkeypatch.setattr(coordinator_module, "TCP_KEEP_LAST_STATE", 0)

    tcp.deny_logins = "Panel busy"
    tcp.kick()
    for _ in range(3):
        with pytest.raises(UpdateFailed):
            await sim.coordinator._async_update_data()
    assert caplog.text.count("marking unavailable") == 1  # logged once, not on every retry

    tcp.deny_logins = None
    await sim.refresh()
    assert sim.alarm.available


async def test_web_polling_is_not_backed_off(sim_panel, monkeypatch, no_backoff):
    waits = []

    async def record(seconds):
        waits.append(seconds)

    sim = await start_integration(sim_panel)  # web interface, 10 s
    monkeypatch.setattr(coordinator_module, "_sleep", record)
    sim.coordinator._consecutive_failures = 5
    await sim.coordinator._async_update_data()
    assert waits == []  # unchanged for web users
