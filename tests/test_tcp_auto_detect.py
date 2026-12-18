"""v1.6.0: native TCP chosen at setup when the panel supports it, the Repairs suggestion
for setups on the web interface, the analytics fields, gap counting and the history fix."""
import asyncio
import socket
from unittest.mock import MagicMock, patch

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
    assert tcp_client.greeting(*tcp.address) == "12.0"
    assert tcp.logins == 0 and tcp.rejected_logins == 0  # no PIN was sent


def test_greeting_from_a_closed_port_is_none():
    assert tcp_client.greeting(*closed_port()) is None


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
    store.async_delay_save.assert_called_once()
    connection = next(e for e in sim.binary_sensors if e.unique_id.endswith("connection"))
    assert connection.extra_state_attributes["gaps_since_start"] == 1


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
