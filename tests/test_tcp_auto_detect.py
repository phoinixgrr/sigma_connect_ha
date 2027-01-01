"""v1.6.0: native TCP chosen at setup when the panel supports it, the Repairs suggestion
for setups on the web interface, the analytics fields, gap counting and the history fix."""
import asyncio
import socket
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.sigma_connect_ha import config_flow, repairs, tcp_client
from custom_components.sigma_connect_ha.config_flow import SigmaAlarmConfigFlow, tcp_login_works
from custom_components.sigma_connect_ha.const import DOMAIN
from custom_components.sigma_connect_ha.coordinator import _without_stale_head
from tests.simulator.integration import start_integration


@pytest.fixture(autouse=True)
def no_settle_delay(monkeypatch):
    monkeypatch.setattr(config_flow, "SETTLE_AFTER_TCP", 0)


@pytest.fixture
def no_backoff(monkeypatch):
    from custom_components.sigma_connect_ha import sigma_client

    monkeypatch.setattr(sigma_client, "RETRY_BACKOFF_FACTOR", 0)


def closed_port():
    """A local port with nothing listening: connecting is refused at once."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()


def executor_hass():
    loop = asyncio.get_running_loop()
    hass = MagicMock()
    hass.async_add_executor_job = lambda func, *args: loop.run_in_executor(None, func, *args)
    return hass


# ---------------------------------------------------------------- the TCP port check

def test_greeting_reads_the_firmware_without_a_pin(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    assert tcp_client.check_port(*tcp.address) == ("12.0", None)
    assert tcp.logins == 0 and tcp.rejected_logins == 0  # no PIN was sent


def test_a_closed_port_is_refused():
    assert tcp_client.check_port(*closed_port()) == (None, "refused")


def test_a_port_that_never_connects_is_a_timeout():
    with patch.object(tcp_client.socket, "create_connection", side_effect=TimeoutError("timed out")):
        assert tcp_client.check_port("192.0.2.1") == (None, "timeout")


@pytest.mark.parametrize("reply, reason", [
    (None, "silent"),
    (b"", "closed"),
    (b"HTTP/1.1 400 Bad Request\r\n", "greeting"),
    (b"ERROR: Panel busy\r\n", "busy"),
    (b"ID:\r\nHELLO\r\n", "greeting"),
])
def test_why_the_port_check_failed(reply, reason):
    with socket.create_server(("127.0.0.1", 0)) as server:
        held = []

        def serve():
            conn, _ = server.accept()
            held.append(conn)
            if reply is not None:
                conn.sendall(reply)
                conn.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            assert tcp_client.check_port(*server.getsockname(), timeout=0.3) == (None, reason)
        finally:
            thread.join()
            for conn in held:
                conn.close()


def _wrapped(cause):
    err = tcp_client.TcpError(str(cause))
    err.__cause__ = cause
    return err


@pytest.mark.parametrize("err, reason", [
    (tcp_client.TcpError("Panel busy"), "busy"),
    (tcp_client.TcpAuthError("Panel rejected the PIN (Acces Denied)"), "denied"),
    (_wrapped(TimeoutError("timed out")), "timeout"),
    (_wrapped(ConnectionRefusedError()), "refused"),
    (_wrapped(ConnectionResetError()), "closed"),
    (tcp_client.TcpError("The panel closed the connection"), "closed"),
    (_wrapped(OSError(113, "No route to host")), "unreachable"),
    (tcp_client.TcpError("Incomplete status block"), "protocol"),
])
def test_failure_reasons(err, reason):
    assert tcp_client.failure_reason(err) == reason


# ---------------------------------------------------------------- setup

def test_tcp_login_works_with_the_right_pin(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    host, port = tcp.address
    assert tcp_login_works(host, ["1234"], port)
    assert tcp.commands == []  # read-only: nothing armed, disarmed or bypassed


def test_tcp_login_fails_with_a_wrong_or_unusable_pin(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    host, port = tcp.address
    assert not tcp_login_works(host, ["9999"], port)
    assert not tcp_login_works(host, ["12ab"], port)  # TCP needs a numeric PIN
    assert not tcp_login_works(host, [""], port)
    assert tcp.rejected_logins == 1  # unusable PINs never reach the panel


def test_tcp_login_fails_without_the_port():
    host, port = closed_port()
    assert not tcp_login_works(host, ["1234"], port)


def test_tcp_login_checks_both_pins(sim_panel_factory, sim_tcp_factory):
    panel = sim_panel_factory(mode="pin_scoped")
    tcp = sim_tcp_factory(panel)
    host, port = tcp.address
    pins = list(panel.pins)
    assert tcp_login_works(host, pins, port)
    assert not tcp_login_works(host, [pins[0], "9999"], port)


@pytest.mark.parametrize("works, transport", [(True, "tcp"), (False, "http")])
async def test_setup_picks_the_connection(works, transport):
    flow = SigmaAlarmConfigFlow()
    flow.hass = executor_hass()
    with patch.object(config_flow, "tcp_login_works", return_value=works) as login:
        result = await flow.async_step_user({
            "host": "http://192.168.1.10:5053/login.html", "username": "admin",
            "password": "secret", "pin": " 1234 ", "partition_2_pin": "",
        })
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"] == {"transport": transport}
    assert result["description"] == transport  # the confirmation says which one
    assert login.call_args.args[1] == ["1234"]


async def test_setup_checks_the_second_pin_too():
    flow = SigmaAlarmConfigFlow()
    flow.hass = executor_hass()
    with patch.object(config_flow, "tcp_login_works", return_value=True) as login:
        await flow.async_step_user({"host": "h", "username": "u", "password": "p",
                                    "pin": "1111", "partition_2_pin": "2222"})
    assert login.call_args.args[1] == ["1111", "2222"]


# ---------------------------------------------------------------- start-up check, analytics

async def test_web_setup_notices_a_panel_with_tcp(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp, options={"transport": "http"})
    assert sim.coordinator.tcp is None
    assert sim.coordinator.tcp_available is True
    assert tcp.logins == 0  # only the greeting: no PIN over TCP on the web interface
    sent = sim_panel.analytics[-1]
    assert sent["tcp_available"] is True
    assert (sent["panel_model"], sent["panel_firmware"], sent["module_version"]) == ("AEOLUS", "12.0", "1.3.9")
    assert sent["config"]["transport"] == "http"


async def test_web_setup_without_tcp(sim_panel):
    sim = await start_integration(sim_panel)
    assert sim.coordinator.tcp_available is False
    assert sim_panel.analytics[-1]["tcp_available"] is False
    assert sim_panel.analytics[-1]["tcp_port_error"] == "refused"


async def test_firmware_comes_from_the_greeting_when_the_login_page_has_none(
        sim_panel, sim_tcp_factory, monkeypatch):
    from custom_components.sigma_connect_ha.sigma_client import SigmaClient

    monkeypatch.setattr(SigmaClient, "_read_panel_info", lambda self, soup: None)
    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel), options={"transport": "http"})
    assert sim_panel.analytics[-1]["panel_firmware"] == "12.0"
    assert sim.coordinator.firmware == "12.0"


async def test_tcp_setup_reports_its_stats(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    assert sim.coordinator.tcp_available is True
    assert sim_panel.analytics[-1]["tcp_stats"] is None  # under a day on TCP: not yet


# ---------------------------------------------------------------- Repairs

def _entry(transport="http", pin="1234"):
    entry = MagicMock()
    entry.entry_id = "abc"
    entry.data = {"host": "sigma.invalid", "username": "u", "password": "p", "pin": pin}
    entry.options = {"transport": transport}
    return entry


def _coordinator(tcp=None, available=True):
    coordinator = MagicMock()
    coordinator.tcp = tcp
    coordinator.tcp_available = available
    coordinator.client.panel_model, coordinator.client.panel_firmware = "AEOLUS", "12.0"
    return coordinator


@pytest.mark.parametrize("transport_tcp, available, pin, offered", [
    (False, True, "1234", True),
    (True, True, "1234", False),    # already on native TCP
    (False, False, "1234", False),  # the panel does not answer on 5052
    (False, True, "12ab", False),   # TCP needs a numeric PIN
])
def test_the_suggestion_is_shown_only_when_it_applies(transport_tcp, available, pin, offered):
    hass = MagicMock()
    coordinator = _coordinator(tcp=MagicMock() if transport_tcp else None, available=available)
    with patch.object(repairs.ir, "async_create_issue") as create, \
            patch.object(repairs.ir, "async_delete_issue") as delete, \
            patch.object(repairs.persistent_notification, "async_dismiss") as dismiss:
        assert repairs.update_tcp_issue(hass, _entry(pin=pin), coordinator) is offered
    assert create.called is offered
    assert dismiss.called is not offered  # the notification goes with the suggestion
    assert delete.called is not offered
    if offered:
        kwargs = create.call_args.kwargs
        assert create.call_args.args[1:] == (DOMAIN, "tcp_available_abc")
        assert kwargs["is_fixable"] and kwargs["data"] == {"entry_id": "abc"}
        assert kwargs["translation_placeholders"] == {"panel": "AEOLUS 12.0"}


class _FakeStore:
    saved = {}

    def __init__(self, hass, version, key):
        self.key = key

    async def async_load(self):
        return self.saved.get(self.key)

    async def async_save(self, data):
        self.saved[self.key] = dict(data)


@pytest.mark.parametrize("language, title", [
    ("en", "Sigma Alarm: native TCP is available"),
    ("el", "Sigma Alarm: το native TCP είναι διαθέσιμο"),
])
async def test_the_notification_is_shown_once(language, title):
    _FakeStore.saved = {}
    hass = MagicMock()
    hass.config.language = language
    entry, coordinator = _entry(), _coordinator()
    with patch.object(repairs, "Store", _FakeStore), \
            patch.object(repairs.ir, "async_create_issue") as issue, \
            patch.object(repairs.persistent_notification, "async_create") as notify:
        await repairs.async_update_tcp_suggestion(hass, entry, coordinator)
        await repairs.async_update_tcp_suggestion(hass, entry, coordinator)  # next start-up
    assert issue.call_count == 2  # the Repairs item stays until used or ignored
    notify.assert_called_once()
    assert notify.call_args.kwargs["title"] == title
    assert notify.call_args.kwargs["notification_id"] == "sigma_connect_ha_tcp_available_abc"
    assert "AEOLUS 12.0" in notify.call_args.args[1] and "/config/repairs" in notify.call_args.args[1]


async def test_no_notification_when_the_suggestion_does_not_apply():
    _FakeStore.saved = {}
    hass = MagicMock()
    with patch.object(repairs, "Store", _FakeStore), \
            patch.object(repairs.ir, "async_delete_issue"), \
            patch.object(repairs.persistent_notification, "async_dismiss"), \
            patch.object(repairs.persistent_notification, "async_create") as notify:
        await repairs.async_update_tcp_suggestion(hass, _entry(), _coordinator(tcp=MagicMock()))
    notify.assert_not_called()
    assert _FakeStore.saved == {}


async def _repair_flow(sim_panel, tcp, pin):
    entry = _entry(pin=pin)
    hass = executor_hass()
    hass.config_entries.async_get_entry.return_value = entry
    coordinator = MagicMock()
    coordinator.tcp_address = tcp.address
    hass.data = {DOMAIN: {"abc": {"coordinator": coordinator}}}
    flow = await repairs.async_create_fix_flow(hass, "tcp_available_abc", {"entry_id": "abc"})
    flow.hass, flow.handler, flow.flow_id = hass, DOMAIN, "repair"
    return flow, hass, entry


async def test_the_repair_switches_to_tcp(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    flow, hass, entry = await _repair_flow(sim_panel, tcp, "1234")
    form = await flow.async_step_init()
    assert form["type"] == FlowResultType.FORM and form["step_id"] == "confirm"
    with patch.object(repairs.persistent_notification, "async_dismiss") as dismiss:
        done = await flow.async_step_confirm({})
    assert done["type"] == FlowResultType.CREATE_ENTRY
    dismiss.assert_called_once_with(hass, "sigma_connect_ha_tcp_available_abc")
    hass.config_entries.async_update_entry.assert_called_once_with(entry, options={"transport": "tcp"})
    assert tcp.commands == []


async def test_the_repair_keeps_the_web_if_the_pin_fails(sim_panel, sim_tcp_factory):
    tcp = sim_tcp_factory(sim_panel)
    flow, hass, _ = await _repair_flow(sim_panel, tcp, "9999")
    result = await flow.async_step_confirm({})
    assert result["type"] == FlowResultType.FORM and result["errors"] == {"base": "tcp_failed"}
    hass.config_entries.async_update_entry.assert_not_called()


# ---------------------------------------------------------------- gaps

async def test_a_gap_is_counted_and_stored(sim_panel, sim_tcp_factory, no_backoff):
    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    store = MagicMock()
    sim.coordinator.stats_store, sim.coordinator.tcp_stats = store, {"since": "2026-12-01T00:00:00+00:00"}

    tcp.deny_logins = "Panel busy"
    tcp.kick()
    await sim.coordinator._async_update_data()
    tcp.deny_logins = None
    await sim.refresh()

    assert sim.coordinator.tcp_gaps == 1
    assert sim.coordinator.tcp_stats["gaps"] == 1
    assert sim.coordinator.tcp_stats["causes"] == {"busy": 1}
    assert sim.coordinator.tcp_stats["first"] == {"closed status": 1}  # the session ended before that
    assert "after_web" not in sim.coordinator.tcp_stats
    store.async_delay_save.assert_called_once()
    connection = next(e for e in sim.binary_sensors if e.unique_id.endswith("connection"))
    assert connection.extra_state_attributes["gaps_since_start"] == 1


async def test_a_gap_right_after_the_web_read_is_counted_as_such(
        sim_panel, sim_tcp_factory, no_backoff, monkeypatch):
    from custom_components.sigma_connect_ha import coordinator as coordinator_module

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim.coordinator.stats_store, sim.coordinator.tcp_stats = MagicMock(), {}
    real = sim.coordinator._read_web_once

    def web_then_busy():
        tcp.deny_logins = "Panel busy"
        return real()

    monkeypatch.setattr(sim.coordinator, "_read_web_once", web_then_busy)
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 0)
    await sim.coordinator._async_update_data()
    monkeypatch.setattr(coordinator_module, "TCP_WEB_REFRESH", 300)
    tcp.deny_logins = None
    await sim.refresh()

    assert sim.coordinator.tcp_stats["after_web"] == 1
    assert sim.coordinator.tcp_stats["causes"] == {"busy": 1}
    assert sim.coordinator.tcp_stats["first"] == {"busy login": 1}  # we closed the session ourselves
    assert sim.coordinator._after_web is False


@pytest.mark.parametrize("web_refresh, rules, gaps", [
    (None, None, 0), (60.0, None, 0), (300.0, None, 0), (60.0, 2, 0), (300.0, 2, 40)])
async def test_stats_counted_in_another_way_start_over(web_refresh, rules, gaps):
    import custom_components.sigma_connect_ha as integration

    stored = {"since": "2026-12-01T00:00:00+00:00", "gaps": 40, "causes": {"busy": 40}, "after_web": 30}
    if web_refresh is not None:
        stored["web_refresh"] = web_refresh
    if rules is not None:
        stored["rules"] = rules
    store = MagicMock(async_load=AsyncMock(return_value=stored), async_save=AsyncMock())
    coordinator = MagicMock()
    coordinator.client._config = {}
    with patch.object(integration, "Store", return_value=store):
        await integration._async_load_tcp_stats(MagicMock(), MagicMock(entry_id="abc"), coordinator)
    assert coordinator.tcp_stats.get("gaps", 0) == gaps
    sent = coordinator.client._config.get("tcp_stats")
    if gaps:
        assert (sent["gaps"], sent["after_web"], sent["causes"]) == (40, 30, {"busy": 40})
    else:
        assert sent is None  # a day from now


@pytest.mark.parametrize("pins, hold, gaps", [(1, None, 40), (2, None, 0), (2, 10.0, 40)])
async def test_two_pin_stats_start_over_once(pins, hold, gaps):
    import custom_components.sigma_connect_ha as integration

    stored = {"since": "2026-12-01T00:00:00+00:00", "gaps": 40, "web_refresh": 300.0, "rules": 2}
    if hold is not None:
        stored["partition_hold"] = hold
    store = MagicMock(async_load=AsyncMock(return_value=stored), async_save=AsyncMock())
    coordinator = MagicMock()
    coordinator.client._config = {"partition_pins": pins}
    with patch.object(integration, "Store", return_value=store):
        await integration._async_load_tcp_stats(MagicMock(), MagicMock(entry_id="abc"), coordinator)
    assert coordinator.tcp_stats.get("gaps", 0) == gaps


@pytest.mark.parametrize("mode, partitions, second_pin, expected", [
    ("classic", 1, "", (1, 1)), ("pin_scoped", 2, "5678", (2, 2)), ("classic", 2, "", (2, 1))])
async def test_the_report_counts_partitions_and_pins(
        sim_panel_factory, sim_tcp_factory, mode, partitions, second_pin, expected):
    panel = sim_panel_factory(mode=mode, partitions=partitions)
    sim = await start_integration(panel, tcp=sim_tcp_factory(panel), options={"partition_2_pin": second_pin})
    await sim.hass.async_add_executor_job(sim.coordinator.client.send_report)
    assert len(panel.analytics) == 2  # at start-up, before partition 2 is looked for, and now
    report = panel.analytics[-1]
    assert (report["partitions"], report["partition_pins"]) == expected
    assert "1234" not in str(report.values()) and "5678" not in str(report.values())


async def test_a_failed_history_read_is_what_started_the_gap(
        sim_panel, sim_tcp_factory, no_backoff, monkeypatch):
    from custom_components.sigma_connect_ha import coordinator as coordinator_module

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    sim.coordinator.stats_store, sim.coordinator.tcp_stats = MagicMock(), {}
    real = sim.coordinator.tcp.history

    def history(*args):
        tcp.deny_logins = "Panel busy"
        tcp.kick()
        return real(*args)

    monkeypatch.setattr(sim.coordinator.tcp, "history", history)
    sim.coordinator._history_at = float("-inf")
    await sim.coordinator._async_update_data()  # the state was read: not a failed poll
    assert sim.coordinator._failing_since is None
    await sim.coordinator._async_update_data()
    tcp.deny_logins = None
    await sim.refresh()
    assert sim.coordinator.tcp_stats["first"] == {"closed history": 1}
    assert sim.coordinator.tcp_stats["causes"] == {"busy": 1}
    assert sim.coordinator.tcp.drop is None


async def test_a_gap_counts_from_the_start_of_the_failed_poll(
        sim_panel, sim_tcp_factory, no_backoff, monkeypatch):
    import time

    tcp = sim_tcp_factory(sim_panel)
    sim = await start_integration(sim_panel, tcp=tcp)
    await sim.refresh()
    real = sim.coordinator.tcp.status

    def times_out(partition=1):
        time.sleep(0.3)
        raise tcp_client.TcpError("timed out") from TimeoutError()

    monkeypatch.setattr(sim.coordinator.tcp, "status", times_out)
    await sim.coordinator._async_update_data()
    monkeypatch.setattr(sim.coordinator.tcp, "status", real)
    await sim.refresh()
    assert sim.coordinator.tcp_gaps == 1
    assert sim.coordinator.tcp_longest_gap >= 0.3


# ---------------------------------------------------------------- daily report

def _schedule(coordinator):
    import custom_components.sigma_connect_ha as integration

    entry = MagicMock()
    hass = executor_hass()
    with patch.object(integration, "async_track_time_interval", return_value="unsubscribe") as track:
        integration._async_schedule_reports(hass, entry, coordinator)
    return entry, track


async def test_native_tcp_reports_its_gaps_once_a_day(sim_panel, sim_tcp_factory):
    from datetime import timedelta

    sim = await start_integration(sim_panel, tcp=sim_tcp_factory(sim_panel))
    assert len(sim_panel.analytics) == 1  # at start-up
    entry, track = _schedule(sim.coordinator)
    assert track.call_args.args[2] == timedelta(days=1)
    entry.async_on_unload.assert_called_once_with("unsubscribe")  # stops on unload

    sim.coordinator.tcp_stats = {"since": "2020-01-01T00:00:00+00:00", "gaps": 7, "causes": {"busy": 7}}
    sim_panel.clear_log()
    await track.call_args.args[1](None)
    assert len(sim_panel.analytics) == 2
    first, daily = sim_panel.analytics
    assert (daily["tcp_stats"]["gaps"], daily["tcp_stats"]["causes"]) == (7, {"busy": 7})
    same = lambda report: {k: v for k, v in report.items() if k not in ("time", "tcp_stats")}
    assert same(daily) == same(first)  # nothing else is new
    assert _panel_requests(sim_panel) == []


def _panel_requests(panel):
    return [request for request in panel.requests if request[1] != "analytics"]


async def test_no_daily_report_when_analytics_are_off(sim_panel, sim_tcp_factory):
    sim = await start_integration(
        sim_panel, tcp=sim_tcp_factory(sim_panel), options={"transport": "tcp", "enable_analytics": False})
    _, track = _schedule(sim.coordinator)
    track.assert_not_called()
    assert sim_panel.analytics == []


async def test_no_daily_report_on_the_web_interface(sim_panel):
    sim = await start_integration(sim_panel)
    _, track = _schedule(sim.coordinator)
    track.assert_not_called()


# ---------------------------------------------------------------- history

def _record(day, clock, text):
    return {"date": day, "time": clock, "description": text}


def test_a_stale_newest_record_is_dropped():
    """Seen on firmware 12.0: for 3 s the newest action was an arm from 18 days earlier."""
    records = [
        _record("28-11-2026", "11:16", "ΠEPIMETPIKH OΠΛIΣH"),
        _record("16-12-2026", "08:18", "BYPASS ZΩNHΣ 12"),
        _record("16-12-2026", "05:18", "AΦOΠΛIΣH"),
    ]
    assert [r["description"] for r in _without_stale_head(records)] == ["BYPASS ZΩNHΣ 12", "AΦOΠΛIΣH"]


def test_records_in_order_are_kept():
    records = [_record("16-12-2026", "08:18", "a"), _record("16-12-2026", "08:18", "b"),
               _record("15-12-2026", "23:00", "c"), {"raw": "unparsed"}]
    assert _without_stale_head(records) == records


def test_a_list_oldest_first_is_left_alone():
    records = [_record("28-11-2026", f"10:0{n}", str(n)) for n in range(1, 6)]
    assert _without_stale_head(records) == records
