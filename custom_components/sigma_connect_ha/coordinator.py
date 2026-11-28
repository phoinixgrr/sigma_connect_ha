from datetime import timedelta
import logging
import re
import time
import asyncio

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
    DEFAULT_TCP_UPDATE_INTERVAL,
    TCP_WEB_REFRESH,
    TCP_STATE_CHECK_GAP,
    TCP_RETRY_MIN,
    TCP_RETRY_MAX,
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
WEB_AFTER_TCP_ATTEMPTS = 3
WEB_AFTER_TCP_DELAY = 1.0  # seconds; doubled, tripled on the retries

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

        # Native TCP, for single-PIN entries. The web interface stays the fallback and
        # still provides zone names, battery voltage and mains power.
        self.transport = "http"
        self.tcp = None
        self._http_interval = update_interval
        self._tcp_interval = timedelta(seconds=(
            DEFAULT_TCP_UPDATE_INTERVAL if interval == DEFAULT_UPDATE_INTERVAL else interval
        ))
        self._web = None                 # last web reading, in coordinator format
        self._web_at = float("-inf")
        self._last_check = float("-inf")
        self._tcp_states = {}            # state byte -> status, as confirmed on the web interface
        self._tcp_retry_at = 0.0
        self._tcp_backoff = TCP_RETRY_MIN
        self._tcp_sent = False
        self._probed_firmware = None
        if not second_pin and opts.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_TCP:
            if SigmaTcpClient.pin_usable(self.client.pin):
                self.tcp = SigmaTcpClient(base, self.client.pin)
                # The alarm entity calls client.perform_action; send it over TCP when
                # TCP is in use, and keep the web version for everything else.
                self._web_perform_action = self.client.perform_action
                self.client.perform_action = self.perform_action
            else:
                _LOGGER.info("Native TCP needs a numeric alarm PIN; using the web interface only")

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
        for i in range(1, self.max_total_attempts + 1):
            try:
                _LOGGER.debug("Fetch attempt %d/%d", i, self.max_total_attempts)
                return self._fetch()
            except Exception as ex:
                _LOGGER.warning("Attempt %d failed: %s", i, ex)
                if i < self.max_total_attempts:
                    time.sleep(sigma_client.RETRY_BACKOFF_FACTOR * (2 ** (i - 1)))
        raise UpdateFailed("All fetch attempts failed")

    def _fetch(self):
        if len(self.partition_ids) == 2:
            return self._fetch_partitions()
        if self.tcp is None or self._web is None or time.monotonic() < self._tcp_retry_at:
            data = self._fetch_web()
            self._set_transport("http")
            return data
        try:
            data = self._fetch_tcp()
        except (TcpAuthError, TcpPartitionError) as err:
            # Never retry a rejected PIN: the panel can block it.
            _LOGGER.warning(
                "Native TCP turned off until Home Assistant restarts: %s. Using the web interface.", err
            )
            self.tcp.close()
            self.tcp = None
        except (TcpError, OSError) as err:
            self.tcp.close()
            self._tcp_retry_at = time.monotonic() + self._tcp_backoff
            _LOGGER.warning(
                "Native TCP failed (%s); using the web interface, trying TCP again in %.0f s",
                err, self._tcp_backoff,
            )
            self._tcp_backoff = min(self._tcp_backoff * 2, TCP_RETRY_MAX)
        else:
            self._tcp_backoff = TCP_RETRY_MIN
            self._set_transport("tcp")
            return data
        data = self._fetch_web()
        self._set_transport("http")
        return data

    def _set_transport(self, transport):
        if transport != self.transport:
            if transport == "tcp":
                _LOGGER.info("Sigma: using native TCP (firmware %s)", self.tcp.firmware)
            else:
                _LOGGER.info("Sigma: using the web interface")
        self.transport = transport
        self.update_interval = self._tcp_interval if transport == "tcp" else self._http_interval

    # ------------------------------------------------------------------ native TCP

    def _tcp_status(self):
        if not self.tcp.connected and self.client._session_authenticated:
            # One session at a time: leave the web interface before logging in over TCP.
            self.client.logout()
        return self.tcp.status(1)

    def _fetch_tcp(self):
        status = self._tcp_status()
        now = time.monotonic()
        unknown = status.part_byte(1) not in self._tcp_states
        if now - self._web_at >= TCP_WEB_REFRESH or (
            unknown and now - self._last_check >= TCP_STATE_CHECK_GAP
        ):
            status = self._check_web(status)
        return self._tcp_data(status)

    def _check_web(self, before):
        """Read the web interface between two TCP reads; learn the state byte if it held."""
        self.tcp.close()
        web = None
        try:
            web = self._fetch_web_after_tcp()
        except Exception as err:
            if self._web is None:
                raise
            # Keep the last battery and mains readings; try again in a minute.
            self._web_at = time.monotonic() - TCP_WEB_REFRESH + 60
            _LOGGER.warning("Sigma web refresh failed, keeping the last readings: %s", err)
        finally:
            self.client.logout()
            self._last_check = time.monotonic()
        after = self._tcp_status_after_web()
        if web is not None:
            value = after.part_byte(1)
            if value == before.part_byte(1):
                self._learn(value, web["status"])
            else:
                _LOGGER.debug("State byte changed during the web check; not learning it")
        return after

    def _fetch_web_after_tcp(self):
        """Right after a TCP session the panel can serve incomplete pages: wait, then retry."""
        error = None
        for attempt in range(WEB_AFTER_TCP_ATTEMPTS):
            time.sleep(WEB_AFTER_TCP_DELAY * (1 + attempt))
            try:
                return self._fetch_web()
            except Exception as err:
                error = err
                _LOGGER.debug("Web read after TCP failed (%d/%d): %s",
                              attempt + 1, WEB_AFTER_TCP_ATTEMPTS, err)
        raise error

    def _tcp_status_after_web(self):
        """The panel can take a few seconds to accept TCP again after a web session."""
        for attempt in range(WEB_AFTER_TCP_ATTEMPTS):
            time.sleep(WEB_AFTER_TCP_DELAY * (1 + attempt))
            try:
                return self._tcp_status()
            except (TcpAuthError, TcpPartitionError):
                raise
            except (TcpError, OSError) as err:
                if attempt == WEB_AFTER_TCP_ATTEMPTS - 1:
                    raise
                _LOGGER.debug("TCP login after the web read failed (%d/%d): %s",
                              attempt + 1, WEB_AFTER_TCP_ATTEMPTS, err)

    def _learn(self, value, status):
        if status and self._tcp_states.get(value) != status:
            self._tcp_states[value] = status
            _LOGGER.info(
                "Sigma native TCP: state byte 0x%02x is '%s' on the web interface (guess was '%s')",
                value, status, decode_part_byte(value),
            )

    def _tcp_state(self, status):
        value = status.part_byte(1)
        if value in self._tcp_states:
            return self._tcp_states[value]
        _LOGGER.debug("State byte 0x%02x not confirmed yet; guessing", value)
        return decode_part_byte(value)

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

    # ------------------------------------------------------------------ actions

    def perform_action(self, action):
        """Arm, stay or disarm; runs in the executor."""
        if self.transport != "tcp" or self.tcp is None:
            return self._web_perform_action(action)
        try:
            asyncio.run_coroutine_threadsafe(
                self.client._acquire_action_lock(), self.hass.loop
            ).result()
        except Exception as exc:
            _LOGGER.error("[ACTION] Failed to acquire lock for '%s': %s", action, exc)
            return False
        self._tcp_sent = False
        fallback = False
        try:
            return self._tcp_action(action)
        except TcpCommandRefused as err:
            _LOGGER.error("[ACTION] The panel refused '%s': %s", action, err)
            raise HomeAssistantError(f"The alarm panel refused the command: {err}") from err
        except (TcpError, OSError) as err:
            self.close_tcp()
            if isinstance(err, (TcpAuthError, TcpPartitionError)):
                _LOGGER.warning("Native TCP turned off until Home Assistant restarts: %s", err)
                self.tcp = None
                self._set_transport("http")
            if self._tcp_sent:
                # The command may have reached the panel: never send it twice.
                _LOGGER.error("[ACTION] '%s' outcome unknown after TCP failure: %s", action, err)
                return False
            _LOGGER.warning("[ACTION] TCP unavailable (%s); using the web interface", err)
            fallback = True
        finally:
            self.hass.loop.call_soon_threadsafe(self.lock.release)
        if fallback:
            return self._web_perform_action(action)

    def _tcp_action(self, action):
        desired = DESIRED_STATE[action]
        status = self._tcp_status()
        if self._confirmed_state(status) == desired:
            _LOGGER.info("[ACTION] Alarm already in desired state (%s)", desired)
            self._publish(status)
            return True
        self._tcp_sent = True
        _LOGGER.debug("[ACTION] Sending '%s' over TCP", action)
        status = self.tcp.command(action)
        deadline = time.monotonic() + TCP_ACTION_TIMEOUT
        while True:
            if self._confirmed_state(status) == desired:
                _LOGGER.info("[ACTION SUCCESS] '%s' reached %s over TCP", action, desired)
                self._publish(status)
                return True
            if time.monotonic() > deadline:
                _LOGGER.error(
                    "[ACTION FAILED] '%s' did not reach %s within %.0f s (state byte 0x%02x)",
                    action, desired, TCP_ACTION_TIMEOUT, status.part_byte(1),
                )
                return False
            time.sleep(0.5)
            status = self._tcp_status()

    def _confirmed_state(self, status):
        """State of a TCP reading; an unknown byte is checked on the web interface once."""
        if status.part_byte(1) not in self._tcp_states:
            status = self._check_web(status)
            if status.part_byte(1) not in self._tcp_states:
                return None
        return self._tcp_states[status.part_byte(1)]

    def _publish(self, status):
        data = self._tcp_data(status)
        self._last_data = data
        self.hass.loop.call_soon_threadsafe(self.async_set_updated_data, data)

    # ------------------------------------------------------------------ web interface

    def _fetch_web(self):
        data = self.client.safe_get_status()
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
