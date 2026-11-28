from datetime import timedelta
import logging
import re
import time
import asyncio

from bs4 import BeautifulSoup
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.const import CONF_HOST, CONF_USERNAME, CONF_PASSWORD

from .const import (
    DOMAIN,
    CONF_PARTITION_2_PIN,
    MIN_PARTITION_UPDATE_INTERVAL,
    CONF_PIN,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_RETRY_TOTAL,
    DEFAULT_RETRY_TOTAL,
    CONF_RETRY_BACKOFF_FACTOR,
    DEFAULT_RETRY_BACKOFF_FACTOR,
    CONF_RETRY_ATTEMPTS_FOR_HTML,
    DEFAULT_RETRY_ATTEMPTS_FOR_HTML,
    CONF_MAX_TOTAL_ATTEMPTS,
    DEFAULT_MAX_TOTAL_ATTEMPTS,
    CONF_MAX_ACTION_ATTEMPTS,
    DEFAULT_MAX_ACTION_ATTEMPTS,
    CONF_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    CONF_ENABLE_ANALYTICS,
    DEFAULT_ENABLE_ANALYTICS,
    CONF_TRANSPORT,
    DEFAULT_TRANSPORT,
    TRANSPORT_TCP,
    TCP_WEB_REFRESH,
    TCP_ACTION_TIMEOUT,
)
from . import sigma_client
from .partition_client import PartitionClient
from .tcp_client import (
    SigmaTcpClient,
    TcpAuthError,
    TcpCommandRefused,
    TcpError,
    TcpPartitionError,
    decode_part_byte,
    read_firmware,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

DESIRED_STATE = {"arm": "Armed", "disarm": "Disarmed", "stay": "Armed Perimeter"}
KNOWN_STATE_BYTES = {0x00: "Disarmed", 0x08: "Armed", 0x0A: "Armed Perimeter"}
WEB_READ_ATTEMPTS = 3      # reads of the zones page within one web session
WEB_AFTER_TCP_DELAY = 1.0  # seconds the panel needs to switch between TCP and the web

_LOGGER = logging.getLogger(__name__)


def sanitize_host(raw_host: str) -> str:
    """Strip protocol and port from host string."""
    host = re.sub(r"^https?://", "", raw_host)
    host = re.sub(r":\d+$", "", host)
    return host.strip()


class SigmaCoordinator(DataUpdateCoordinator):
    """Coordinates data fetching and applies advanced options."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._last_data = None
        self._consecutive_failures = 0

        pin = (
            entry.options.get(CONF_PIN)
            or entry.data.get(CONF_PIN)
            or entry.data[CONF_PASSWORD]
        )

        opts = entry.options
        # Override module constants
        sigma_client.RETRY_TOTAL = opts.get(CONF_RETRY_TOTAL, DEFAULT_RETRY_TOTAL)
        sigma_client.RETRY_BACKOFF_FACTOR = opts.get(
            CONF_RETRY_BACKOFF_FACTOR, DEFAULT_RETRY_BACKOFF_FACTOR
        )
        sigma_client.RETRY_ATTEMPTS_FOR_HTML = opts.get(
            CONF_RETRY_ATTEMPTS_FOR_HTML, DEFAULT_RETRY_ATTEMPTS_FOR_HTML
        )
        sigma_client.MAX_ACTION_ATTEMPTS = opts.get(
            CONF_MAX_ACTION_ATTEMPTS, DEFAULT_MAX_ACTION_ATTEMPTS
        )

        self.max_total_attempts = opts.get(
            CONF_MAX_TOTAL_ATTEMPTS, DEFAULT_MAX_TOTAL_ATTEMPTS
        )
        self.max_consecutive_failures = opts.get(
            CONF_MAX_CONSECUTIVE_FAILURES, DEFAULT_MAX_CONSECUTIVE_FAILURES
        )

        interval = opts.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        second_pin = opts.get(CONF_PARTITION_2_PIN, entry.data.get(CONF_PARTITION_2_PIN, "")).strip()
        if second_pin:
            interval = max(interval, MIN_PARTITION_UPDATE_INTERVAL)
        update_interval = timedelta(seconds=interval)

        # Locks: one for polling, one to serialize actions
        self._poll_lock = asyncio.Lock()
        self.lock = asyncio.Lock()
        self._action_tasks = set()

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
        )

        base = sanitize_host(entry.data[CONF_HOST])
        self.client = sigma_client.SigmaClient(
            f"http://{base}:5053",
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            pin,
            coordinator=self,
            send_analytics=opts.get(CONF_ENABLE_ANALYTICS, DEFAULT_ENABLE_ANALYTICS),
        )
        self.partition_ids = ("1",)
        self._partition_failures = {"1": 0, "2": 0}
        if second_pin:
            self.client.session.close()
            self.client = PartitionClient(
                f"http://{base}:5053", entry.data[CONF_USERNAME],
                entry.data[CONF_PASSWORD], pin, coordinator=self,
                send_analytics=opts.get(CONF_ENABLE_ANALYTICS, DEFAULT_ENABLE_ANALYTICS),
                second_pin=second_pin,
            )
            self.partition_ids = ("1", "2")
        self.client._config.update(entry.options)

        # Native TCP, for single-PIN entries when chosen under Configure. The web interface
        # still provides zone names at start-up, and battery voltage and mains power.
        self.transport = "http"
        self.tcp = None
        self._tcp_blocked = None         # why TCP must not be tried again (rejected PIN)
        self._web = None                 # last web reading, in coordinator format
        self._web_at = float("-inf")
        # State byte -> status: the values confirmed on firmware 12.0, plus any value the
        # one-minute web read shows differently from decode_part_byte.
        self._tcp_states = dict(KNOWN_STATE_BYTES)
        self._tcp_sent = False
        self._tcp_logged = False
        self._stopped = False
        self._probed_firmware = None
        if not second_pin and opts.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_TCP:
            self.transport = "tcp"
            self.tcp = SigmaTcpClient(base, self.client.pin)
            if not SigmaTcpClient.pin_usable(self.client.pin):
                self._tcp_blocked = "native TCP needs a numeric alarm PIN; enter it under Configure"
            # The alarm entity calls client.perform_action; send it over TCP instead.
            self.client.perform_action = self.perform_action

    async def _async_update_data(self):
        # Polling must not run while an arm/disarm action is in progress.
        async with self._poll_lock:
            async with self.lock:
                try:
                    data = await self.hass.async_add_executor_job(self._retry_with_backoff)
                    self._last_data = data
                    self._consecutive_failures = 0
                    return data
                except Exception as err:
                    self._consecutive_failures += 1
                    if (
                        self._last_data is not None
                        and self._consecutive_failures < self.max_consecutive_failures
                    ):
                        _LOGGER.warning(
                            "Sigma fetch failed (%d/%d), returning last known data: %s",
                            self._consecutive_failures,
                            self.max_consecutive_failures,
                            err,
                        )
                        return self._last_data
                    _LOGGER.error(
                        "Sigma fetch failed (%d/%d), marking unavailable: %s",
                        self._consecutive_failures,
                        self.max_consecutive_failures,
                        err,
                    )
                    raise UpdateFailed(
                        f"Sigma fetch failed ({self._consecutive_failures}/{self.max_consecutive_failures}): {err}"
                    )

    def _retry_with_backoff(self):
        last = None
        # Over TCP the next poll is the retry: one attempt, no backoff. The web interface
        # (and the first web read before TCP) keeps its retries.
        attempts = 1 if self.tcp is not None and self._web is not None else self.max_total_attempts
        for i in range(1, attempts + 1):
            try:
                _LOGGER.debug("Fetch attempt %d/%d", i, attempts)
                return self._fetch()
            except Exception as ex:
                last = ex
                _LOGGER.warning("Attempt %d failed: %s", i, ex)
                if self._tcp_blocked or self._stopped:
                    break  # retrying cannot help, and must not reach the panel
                if i < attempts:
                    time.sleep(sigma_client.RETRY_BACKOFF_FACTOR * (2 ** (i - 1)))
        raise UpdateFailed(f"All fetch attempts failed: {last}")

    def _fetch(self):
        if self._stopped:
            raise UpdateFailed("Sigma: unloaded")
        if len(self.partition_ids) == 2:
            return self._fetch_partitions()
        if self.tcp is None or self._web is None:
            # The web interface only, or the first read of zone names and power before TCP.
            return self._fetch_web()
        if self._tcp_blocked:
            raise UpdateFailed(f"Sigma: {self._tcp_blocked}")
        try:
            return self._fetch_tcp()
        except (TcpAuthError, TcpPartitionError) as err:
            # Never retry a rejected PIN: the panel can block it.
            self._tcp_blocked = f"{err}. Not retrying; check the PIN under Configure"
            self.tcp.close()
            _LOGGER.error("Sigma native TCP: %s", self._tcp_blocked)
            raise UpdateFailed(f"Sigma: {self._tcp_blocked}") from err
        except (TcpError, OSError) as err:
            self.tcp.close()  # the next attempt reconnects
            raise UpdateFailed(f"Sigma native TCP: {err}") from err

    # ------------------------------------------------------------------ native TCP

    def _tcp_status(self):
        if self.tcp.connected:
            return self.tcp.status(1)
        if self.client._session_authenticated:
            # One session at a time: leave the web interface before logging in over TCP,
            # and give the panel a moment, or the TCP login times out.
            self.client.logout()
            time.sleep(WEB_AFTER_TCP_DELAY)
        status = self.tcp.status(1)
        if not self._tcp_logged:
            self._tcp_logged = True
            _LOGGER.info("Sigma: polling over native TCP (firmware %s)", self.tcp.firmware)
        return status

    def _fetch_tcp(self):
        status = self._tcp_status()
        if time.monotonic() - self._web_at >= TCP_WEB_REFRESH:
            status = self._refresh_web(status)
        return self._tcp_data(status)

    def _refresh_web(self, before):
        """The web read every minute, for battery and mains power, between two TCP reads.

        The web page also shows the state, so compare it with the TCP state byte for free.
        """
        self.tcp.close()
        time.sleep(WEB_AFTER_TCP_DELAY)  # the panel needs a moment to switch sessions
        web = None
        try:
            web = self._read_web_once()
        except Exception as err:
            # Keep the last battery and mains readings; try again in a minute.
            self._web_at = time.monotonic() - max(TCP_WEB_REFRESH - 60, 0)
            _LOGGER.warning("Sigma web read failed, keeping the last readings: %s", err)
        time.sleep(WEB_AFTER_TCP_DELAY)
        # One attempt: if the panel is not ready yet, this poll fails and the next reconnects.
        after = self._tcp_status()
        if web is not None:
            value = after.part_byte(1)
            if value == before.part_byte(1):
                self._learn(value, web["status"])
            else:
                _LOGGER.debug("State byte changed during the web read; not comparing it")
        return after

    def _read_web_once(self):
        """One login, up to WEB_READ_ATTEMPTS reads of the zones page in that session, one logout.

        Right after a TCP session the panel sometimes serves an incomplete page; reading it
        again in the same session is cheap, logging in again is not.
        """
        client = self.client
        try:
            client.login()
            for attempt in range(WEB_READ_ATTEMPTS):
                soup = client.select_partition()
                response = client.session.get(
                    f"{client.base_url}/{client._extract_zones_url(soup)}",
                    headers={"Referer": f"{client.base_url}/part.cgi"},
                    timeout=5,
                )
                response.raise_for_status()
                try:
                    return self._store_web(client.parse_zones_html(BeautifulSoup(response.text, "html.parser")))
                except ValueError:
                    if attempt == WEB_READ_ATTEMPTS - 1:
                        raise
                    _LOGGER.debug("Incomplete web page; reading it again (%d/%d)",
                                  attempt + 2, WEB_READ_ATTEMPTS)
                    time.sleep(WEB_AFTER_TCP_DELAY)
        finally:
            client.logout()

    def _learn(self, value, status):
        """Compare the state on the web page with what the TCP byte decodes to."""
        if not status:
            return
        current = self._tcp_state_value(value)
        if current != status:
            _LOGGER.warning(
                "Sigma native TCP: state byte 0x%02x is '%s' on the web interface, not '%s'; using '%s'",
                value, status, current, status,
            )
        self._tcp_states[value] = status

    def _tcp_state(self, status):
        return self._tcp_state_value(status.part_byte(1))

    def _tcp_state_value(self, value):
        return self._tcp_states.get(value) or decode_part_byte(value)

    def _tcp_data(self, status):
        """Coordinator data from a TCP status, with names and power from the web interface."""
        state = self._tcp_state(status)
        zones = []
        for zone in self._web["zones"]:
            try:
                reading = status.zones.get(int(zone["zone"]))
            except (TypeError, ValueError):
                reading = None
            if reading is None:
                zones.append(dict(zone))
            else:
                zones.append({
                    **zone,
                    "status": "Open" if reading.open else "Closed",
                    "bypass": reading.bypassed,
                })
        bypassed = None if state == "Disarmed" else any(z["bypass"] is True for z in zones)
        return {
            "status": state,
            "zones_bypassed": bypassed,
            "battery_volt": self._web["battery_volt"],
            "ac_power": self._web["ac_power"],
            "zones": zones,
        }

    @property
    def firmware(self):
        """Panel firmware, from the TCP greeting (read at start-up in either mode)."""
        if self.tcp is not None and self.tcp.firmware:
            return self.tcp.firmware
        return self._probed_firmware

    def probe_firmware(self):
        """Read the firmware version once; no login, so no session is disturbed."""
        self._probed_firmware = read_firmware(sanitize_host(self.entry.data[CONF_HOST]))
        if self._probed_firmware:
            _LOGGER.info("Sigma panel firmware %s", self._probed_firmware)
        return self._probed_firmware

    def close_tcp(self):
        if self.tcp is not None:
            self.tcp.close()

    def stop(self):
        """On unload: a poll still running must not reconnect and fight the new instance."""
        self._stopped = True
        if self.tcp is not None:
            self.tcp.stop()

    # ------------------------------------------------------------------ actions

    def perform_action(self, action):
        """Arm, stay or disarm over TCP; runs in the executor."""
        if self._tcp_blocked:
            raise HomeAssistantError(f"Sigma: {self._tcp_blocked}")
        try:
            asyncio.run_coroutine_threadsafe(
                self.client._acquire_action_lock(), self.hass.loop
            ).result()
        except Exception as exc:
            _LOGGER.error("[ACTION] Failed to acquire lock for '%s': %s", action, exc)
            return False
        self._tcp_sent = False
        try:
            return self._tcp_action(action)
        except TcpCommandRefused as err:
            _LOGGER.error("[ACTION] The panel refused '%s': %s", action, err)
            raise HomeAssistantError(f"The alarm panel refused the command: {err}") from err
        except (TcpError, OSError) as err:
            self.close_tcp()
            if isinstance(err, (TcpAuthError, TcpPartitionError)):
                self._tcp_blocked = f"{err}. Not retrying; check the PIN under Configure"
            if self._tcp_sent:
                # The command may have reached the panel: never send it twice.
                _LOGGER.error("[ACTION] '%s' outcome unknown after a TCP failure: %s", action, err)
                return False
            raise HomeAssistantError(f"Sigma native TCP unavailable: {err}") from err
        finally:
            self.hass.loop.call_soon_threadsafe(self.lock.release)

    def _tcp_action(self, action):
        desired = DESIRED_STATE[action]
        # The last poll is at most one poll old: no extra status read before the command.
        if (self._last_data or {}).get("status") == desired:
            _LOGGER.info("[ACTION] Alarm already in desired state (%s)", desired)
            return True
        if not self.tcp.connected:
            self._tcp_status()  # connect first: a failure here means nothing was sent
        self._tcp_sent = True
        _LOGGER.debug("[ACTION] Sending '%s' over TCP", action)
        try:
            status = self.tcp.command(action)
        except TcpCommandRefused as err:
            # "is armed" / "is disarmed": the state changed since the last poll.
            if not any(text in str(err).casefold() for text in ("is armed", "is disarmed")):
                raise
            status = self._tcp_status()
        deadline = time.monotonic() + TCP_ACTION_TIMEOUT
        while True:
            if self._tcp_state(status) == desired:
                _LOGGER.info("[ACTION SUCCESS] '%s' reached %s over TCP", action, desired)
                self._publish(status)
                return True
            if time.monotonic() > deadline:
                _LOGGER.error(
                    "[ACTION FAILED] '%s' did not reach %s within %.0f s (state byte 0x%02x)",
                    action, desired, TCP_ACTION_TIMEOUT, status.part_byte(1),
                )
                return False
            time.sleep(0.2)
            status = self._tcp_status()

    def _publish(self, status):
        data = self._tcp_data(status)
        self._last_data = data
        self.hass.loop.call_soon_threadsafe(self.async_set_updated_data, data)

    # ------------------------------------------------------------------ web interface

    def _fetch_web(self):
        return self._store_web(self.client.safe_get_status())

    def _store_web(self, data):
        parsed, bypass = self.client.parse_alarm_status(data.get("alarm_status"))
        if not parsed or data.get("battery_volt") is None or not data.get("zones"):
            raise ValueError("Incomplete data")

        self._web = {
            "status": parsed,
            "zones_bypassed": bypass,
            "battery_volt": data.get("battery_volt"),
            "ac_power": data.get("ac_power"),
            "zones": [
                {
                    **z,
                    "status": self.client._to_openclosed(z["status"]),
                    "bypass": self.client._to_bool(z["bypass"]),
                }
                for z in data["zones"]
            ],
        }
        self._web_at = time.monotonic()
        return self._web

    def _fetch_partitions(self):
        results = {}
        # Begin with the currently selected partition: only one PIN switch per poll.
        order = list(self.partition_ids)
        if self.client._active_partition == "2":
            order.reverse()
        for partition in order:
            try:
                raw = self.client.safe_get_partition_status(partition)
                parsed, bypass = self.client.parse_alarm_status(raw.get("alarm_status"))
                if parsed is None or not raw.get("zones"):
                    missing = [name for name, valid in (
                        ("alarm_status", parsed is not None), ("zones", bool(raw.get("zones")))
                    ) if not valid]
                    raise ValueError(f"Invalid fields {','.join(missing)}; alarm_status={str(raw.get('alarm_status'))[:100]!r}")
                bypass = PartitionClient.resolve_bypass(parsed, bypass, raw["zones"])
                results[partition] = {
                    "status": parsed, "zones_bypassed": bypass, "zones_available": True,
                    "battery_volt": raw["battery_volt"], "ac_power": raw.get("ac_power"),
                    "zones": [{**z, "status": self.client._to_openclosed(z["status"]),
                               "bypass": self.client._to_bool(z["bypass"])} for z in raw["zones"]],
                }
                self._partition_failures[partition] = 0
            except Exception as err:
                self._partition_failures[partition] += 1
                _LOGGER.warning("Partition %s status failed (%s/%s): %s",
                    partition, self._partition_failures[partition], self.max_consecutive_failures, err)
                previous = self._last_data or {}
                if partition == "2":
                    previous = previous.get("partition_2") or {}
                # Initial failure retries setup; later failures have the upstream grace period.
                if not previous:
                    raise
                if self._partition_failures[partition] < self.max_consecutive_failures:
                    results[partition] = previous
                else:
                    results[partition] = {"zones": previous.get("zones", []), "available": False}
        first = dict(results["1"])
        first["partition_2"] = dict(results["2"])
        return first

    @callback
    def async_set_partition_data(self, partition, data):
        merged = dict(self.data or {})
        if partition == "1":
            second = merged.get("partition_2")
            merged = dict(data)
            if second is not None:
                merged["partition_2"] = second
        else:
            merged["partition_2"] = data
        self._partition_failures[partition] = 0
        self._last_data = merged
        self.async_set_updated_data(merged)
