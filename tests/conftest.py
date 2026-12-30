"""Shared fixtures for sigma_connect_ha tests."""
import asyncio
import time
from unittest.mock import MagicMock, AsyncMock, patch
from enum import Enum
import pytest

from homeassistant.const import CONF_HOST, CONF_USERNAME, CONF_PASSWORD

# Patch AlarmControlPanelState for older HA versions before any test imports
import homeassistant.components.alarm_control_panel as acp_module
if not hasattr(acp_module, "AlarmControlPanelState"):
    class AlarmControlPanelState(Enum):
        DISARMED = "disarmed"
        ARMED_AWAY = "armed_away"
        ARMED_HOME = "armed_home"
        ARMED_NIGHT = "armed_night"
        ARMED_VACATION = "armed_vacation"
        ARMED_CUSTOM_BYPASS = "armed_custom_bypass"
        PENDING = "pending"
        ARMING = "arming"
        DISARMING = "disarming"
        TRIGGERED = "triggered"

    acp_module.AlarmControlPanelState = AlarmControlPanelState


# Sample HTML responses for parsing tests
SAMPLE_ZONES_HTML = """
<!DOCTYPE html>
<html>
<head><title>Zones</title></head>
<body>
<div>Τμήμα 1: AΦOΠΛIΣMENO</div>
<div>Μπαταρία: 13.5 Volt</div>
<div>Παροχή 230V: ΝΑΙ</div>
<table class="normaltable">
    <tr><th>Zone</th><th>Description</th><th>Status</th><th>Bypass</th></tr>
    <tr><td>1</td><td>Front Door</td><td>κλειστή</td><td>OXI</td></tr>
    <tr><td>2</td><td>Back Door</td><td>ανοικτή</td><td>OXI</td></tr>
    <tr><td>3</td><td>Window</td><td>κλειστή</td><td>ΝΑΙ</td></tr>
</table>
</body>
</html>
"""

SAMPLE_ZONES_HTML_ARMED = """
<!DOCTYPE html>
<html>
<body>
<div>Τμήμα 1: OΠΛIΣMENO</div>
<div>Μπαταρία: 12.8 Volt</div>
<div>Παροχή 230V: ΝΑΙ</div>
<table class="normaltable">
    <tr><th>Zone</th><th>Description</th><th>Status</th><th>Bypass</th></tr>
    <tr><td>1</td><td>Front Door</td><td>κλειστή</td><td>OXI</td></tr>
</table>
</body>
</html>
"""

SAMPLE_ZONES_HTML_PERIMETER = """
<!DOCTYPE html>
<body>
<div>Τμήμα 1: ΠEPIMETPIKH OΠΛIΣH</div>
<div>Μπαταρία: 13.2 Volt</div>
<div>Παροχή 230V: OXI</div>
<table class="normaltable">
    <tr><th>Zone</th><th>Description</th><th>Status</th><th>Bypass</th></tr>
    <tr><td>1</td><td>Front Door</td><td>κλειστή</td><td>OXI</td></tr>
</table>
</body>
</html>
"""

SAMPLE_ZONES_HTML_CUSTOM_PARTITION = """
<!DOCTYPE html>
<html>
<body>
<div>Τμήμα 1 (ΣΠΙΤΙ): AΦOΠΛIΣMENO</div>
<div>Μπαταρία: 13.5 Volt</div>
<div>Παροχή 230V: ΝΑΙ</div>
<table class="normaltable">
    <tr><th>Zone</th><th>Description</th><th>Status</th><th>Bypass</th></tr>
    <tr><td>1</td><td>Front Door</td><td>κλειστή</td><td>OXI</td></tr>
</table>
</body>
</html>
"""

SAMPLE_ZONES_HTML_CUSTOM_PARTITION_ARMED = """
<!DOCTYPE html>
<html>
<body>
<div>Τμήμα 1 (ΣΠΙΤΙ): OΠΛIΣMENO</div>
<div>Μπαταρία: 12.8 Volt</div>
<div>Παροχή 230V: ΝΑΙ</div>
<table class="normaltable">
    <tr><th>Zone</th><th>Description</th><th>Status</th><th>Bypass</th></tr>
    <tr><td>1</td><td>Front Door</td><td>κλειστή</td><td>OXI</td></tr>
</table>
</body>
</html>
"""

SAMPLE_LOGIN_HTML = """
<!DOCTYPE html>
<html>
<body>
<form>
    <input type="hidden" name="gen_input" value="abcdefghijklmnop">
    <input type="text" name="username">
    <input type="password" name="password">
</form>
</body>
</html>
"""

SAMPLE_USER_HTML = """
<!DOCTYPE html>
<html>
<body>
<form>
    <input type="hidden" name="gen_input" value="1234567890123456">
</form>
</body>
</html>
"""

SAMPLE_PART_HTML = """
<!DOCTYPE html>
<html>
<body>
<a href="zones.html">Κατάσταση ζωνών</a>
</body>
</html>
"""


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock()
    hass.loop = asyncio.new_event_loop()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    hass.async_create_task = MagicMock(side_effect=lambda coro: asyncio.ensure_future(coro, loop=hass.loop))
    hass.data = {}
    return hass


@pytest.fixture
def mock_config_entry():
    """Create a mock config entry."""
    entry = MagicMock()
    entry.entry_id = "test_entry_id"
    entry.data = {
        CONF_HOST: "192.168.1.100",
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "password123",
        "pin": "1234",
    }
    entry.options = {}
    return entry


@pytest.fixture
def mock_config_entry_with_options():
    """Create a mock config entry with custom options."""
    entry = MagicMock()
    entry.entry_id = "test_entry_id"
    entry.data = {
        CONF_HOST: "192.168.1.100",
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "password123",
        "pin": "1234",
    }
    entry.options = {
        "update_interval": 15.0,
        "retry_total": 3,
        "max_consecutive_failures": 5,
        "enable_analytics": False,
    }
    return entry


@pytest.fixture
def sample_coordinator_data():
    """Sample data as returned by coordinator."""
    return {
        "status": "Disarmed",
        "zones_bypassed": None,
        "battery_volt": 13.5,
        "ac_power": True,
        "zones": [
            {"zone": "1", "description": "Front Door", "status": "Closed", "bypass": False},
            {"zone": "2", "description": "Back Door", "status": "Open", "bypass": False},
            {"zone": "3", "description": "Window", "status": "Closed", "bypass": True},
        ],
    }


@pytest.fixture
def mock_coordinator(mock_hass, sample_coordinator_data):
    """Create a mock coordinator."""
    coordinator = MagicMock()
    coordinator.hass = mock_hass
    coordinator.data = sample_coordinator_data
    coordinator.lock = asyncio.Lock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()
    return coordinator


@pytest.fixture
def mock_sigma_client(mock_coordinator):
    """Create a mock SigmaClient."""
    with patch("custom_components.sigma_connect_ha.sigma_client.requests.Session"):
        from custom_components.sigma_connect_ha.sigma_client import SigmaClient

        client = SigmaClient(
            base_url="http://192.168.1.100:5053",
            username="admin",
            password="password123",
            pin="1234",
            coordinator=mock_coordinator,
            send_analytics=False,
        )
        return client


# ---------------------------------------------------------------------------
# Simulated panel (tests/simulator)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _tcp_port_check_stays_local(monkeypatch):
    """The start-up check of the TCP port reaches only local simulators, never the network."""
    from custom_components.sigma_connect_ha import coordinator, tcp_client

    real = tcp_client.check_port

    def local_only(host, port=tcp_client.TCP_PORT, timeout=3.0):
        return real(host, port, timeout) if host in ("127.0.0.1", "localhost") else (None, "refused")

    monkeypatch.setattr(coordinator, "check_port", local_only)


class _NoSleepTime:
    """The time module without the waiting, so retries and backoff run instantly."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(_seconds):
        return None


@pytest.fixture
def sim_panel_factory(monkeypatch):
    """Start simulated panels: ``sim_panel_factory(mode="pin_scoped")``."""
    from custom_components.sigma_connect_ha import coordinator as coordinator_module
    from custom_components.sigma_connect_ha import sigma_client
    from tests.simulator import FakePanel

    monkeypatch.setattr(
        "homeassistant.helpers.frame.report_usage", lambda *a, **k: None, raising=False
    )
    modules = [sigma_client, coordinator_module]
    try:
        from custom_components.sigma_connect_ha import partition_client
        modules.append(partition_client)
    except ImportError:
        pass
    for module in modules:
        monkeypatch.setattr(module, "time", _NoSleepTime())
    # The coordinator writes these module globals from the options; restore them afterwards.
    for name in ("RETRY_TOTAL", "RETRY_BACKOFF_FACTOR", "RETRY_ATTEMPTS_FOR_HTML", "MAX_ACTION_ATTEMPTS"):
        monkeypatch.setattr(sigma_client, name, getattr(sigma_client, name))

    panels = []

    def make(**kwargs):
        panel = FakePanel(**kwargs).start()
        panels.append(panel)
        # Analytics go to the simulator, never to the real endpoint.
        monkeypatch.setattr(sigma_client, "ANALYTICS_ENDPOINT", f"{panel.url}/analytics")
        return panel

    yield make
    for panel in panels:
        panel.stop()


@pytest.fixture
def sim_panel(sim_panel_factory):
    """A single-partition simulated panel (classic Ixion, PIN 1234)."""
    return sim_panel_factory()


@pytest.fixture
def sim_tcp_factory(monkeypatch):
    """Start FakeTcpPanels for FakePanels; stopped after the test."""
    from custom_components.sigma_connect_ha import coordinator
    from tests.simulator.tcp_panel import FakeTcpPanel

    monkeypatch.setattr(coordinator, "WEB_AFTER_TCP_DELAY", 0)
    monkeypatch.setattr(coordinator, "PACE_POLLS", False)  # tests that need it switch it on
    monkeypatch.setattr(coordinator, "TCP_PIN_SWITCH_DELAY", 0)
    monkeypatch.setattr("custom_components.sigma_connect_ha.tcp_client.RECONNECT_DELAY", 0)

    started = []

    def make(panel, **kwargs):
        tcp = FakeTcpPanel(panel, **kwargs).start()
        started.append(tcp)
        return tcp

    yield make
    for tcp in started:
        tcp.stop()
