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
    CONF_TCP_UPDATE_INTERVAL,
    DEFAULT_TCP_UPDATE_INTERVAL,
    TCP_WEB_REFRESH,
    TCP_WEB_RETRY,
    TCP_ACTION_TIMEOUT,
    TCP_PARTITION_HOLD,
)
from . import sigma_client
from .partition_client import ActionNotAllowedError, PartitionClient
from .tcp_client import (
    TCP_PORT,
    SigmaTcpClient,
    TcpAuthError,
    TcpCommandRefused,
    TcpError,
    TcpPartitionError,
    TRIGGERED_BIT,
    check_port,
    decode_part_byte,
    failure_reason,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

DESIRED_STATE = {"arm": "Armed", "disarm": "Disarmed", "stay": "Armed Perimeter"}
KNOWN_STATE_BYTES = {0x00: "Disarmed", 0x08: "Armed", 0x0A: "Armed Perimeter"}
WEB_READ_ATTEMPTS = 3      # reads of the zones page within one web session
WEB_AFTER_TCP_DELAY = 1.0  # seconds the panel needs to switch between TCP and the web
TCP_PIN_SWITCH_DELAY = 1.0  # between TCP sessions with different PINs (assumed like the web)
HISTORY_REFRESH = 60.0     # seconds between reads of the panel's event and action history
HISTORY_RETRY = 600.0      # after a failed history read
# The panel writes its log a moment after a state change: read it again at these
# seconds after a command, or after the state changed from the keypad or the app.
HISTORY_FOLLOW_UPS = (2.0, 5.0, 15.0, 30.0)
HISTORY_RECORDS = 30       # one arm/disarm with its automatic bypasses can fill a 10-record page
# Home Assistant schedules the next poll from the start of the current second, so an
# interval under 1 s can come due at once and a poll that fails instantly would spin.
PACE_POLLS = True
TCP_FAILURE_BACKOFF_MAX = 60.0  # seconds between login attempts the panel refused
# The panel sometimes answers "Panel busy", or not at all, for a few seconds: seen
# several times a week on firmware 12.0, some right after an arm or disarm (probably
# while it reports the event). Keep the last state through that, and retry often so the
# integration is back as soon as the panel answers. A login the panel refuses keeps the
# slow backoff above (another TCP client is connected, and it protects the PIN).
TCP_RETRY_MAX = 3.0             # seconds between attempts while the panel is busy or silent
TCP_BUSY_WAIT = 15.0            # once it has said "busy" twice in a row: retrying sooner may keep it busy
TCP_KEEP_LAST_STATE = 60.0      # seconds of failed TCP reads before entities go unavailable
_sleep = asyncio.sleep          # patched in tests

_LOGGER = logging.getLogger(__name__)


def sanitize_host(raw_host: str) -> str:
    """The panel's host name or IP address from whatever was entered.

    People paste the address from the browser, so accept a scheme, a port, a path
    (http://192.168.1.10:5053/login.html) and spaces, and keep only the host.
    """
    host = (raw_host or "").strip()
    host = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", host)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    host = re.sub(r":\d*$", "", host)
    return host.strip()


def _record_time(record):
    """(year, month, day, hour, minute, second) of a history record, or None."""
    match = re.fullmatch(r"(\d{2})-(\d{2})-(\d{4})", record.get("date") or "")
    clock = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", record.get("time") or "")
    if not match or not clock:
        return None
    day, month, year = (int(x) for x in match.groups())
    return (year, month, day, int(clock[1]), int(clock[2]), int(clock[3] or 0))


def _without_stale_head(records):
    """Drop the newest record when it is older than the ones after it.

    Right after a change the panel can list a new record before writing it, so for a
    moment the newest slot still holds an old record (seen on firmware 12.0: an arm from
    18 days earlier shown as the latest action for 3 s). The next read has the real one.
    Only when the records after it are newest first, as the panel lists them: a list in
    another order is left alone.
    """
    if len(records) < 3:
        return records
    first, second, third = (_record_time(r) for r in records[:3])
    if None in (first, second, third) or not (first < second and second >= third):
        return records
    return records[1:]


class SigmaCoordinator(DataUpdateCoordinator):
    """Coordinates data fetching and applies advanced options."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._last_data = None
        self._consecutive_failures = 0
        self._failing_since = None    # monotonic time of the first failure in a streak
        self._streak_logged = False   # a streak is logged once, not on every retry
        self._tcp_refused = False     # the last TCP failure was a refused login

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

        second_pin = opts.get(CONF_PARTITION_2_PIN, entry.data.get(CONF_PARTITION_2_PIN, "")).strip()
        use_tcp = opts.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_TCP
        if use_tcp:
            interval = opts.get(CONF_TCP_UPDATE_INTERVAL, DEFAULT_TCP_UPDATE_INTERVAL)
        else:
            interval = opts.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
            if second_pin:
                # Each web PIN switch is a full login.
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
        self.client._config["partitions"] = len(self.partition_ids)
        self.client._config["partition_pins"] = 2 if second_pin and second_pin != pin else 1

        # Native TCP, when chosen under Configure. The web interface still provides zone
        # names at start-up, and battery voltage and mains power.
        self.transport = "http"
        self.tcp = None
        self._tcp_blocked = None         # why TCP must not be tried again (rejected PIN)
        self._tcp_good_pins = set()      # PINs the panel accepted (web or TCP) since start-up
        self._denied_warned = False
        self._last_poll_start = None
        self._web = None                 # last web reading (partition 1), in coordinator format
        self._web2 = None                # partition 2 zone names, from the start-up web read
        self._web_at = float("-inf")
        # State byte -> status: the values confirmed on firmware 12.0, plus any value the
        # periodic web read shows differently from decode_part_byte.
        self._tcp_states = dict(KNOWN_STATE_BYTES)
        self._tcp_sent = False
        self._tcp_logged = False
        self._tcp_partition = None       # the partition whose PIN the TCP session uses
        self._last_tcp_status = None
        self._tcp_seen = {}              # partition -> (its own last status, monotonic time)
        self._tcp_hidden = {"1": 0, "2": 0}  # times in a row the other session had its state wrong
        self._tcp_shared_state = True    # a session also shows the other partition's state
        self._stopped = False
        self.last_error = None           # why the last poll failed, for the connection sensor
        self.response_ms = None          # how long the last panel read took
        self.history = {}                # "events"/"actions" -> latest records, newest first
        self._history_at = float("-inf")
        self._history_supported = True
        self._history_follow_ups = []    # monotonic times of the extra reads after a change
        self._part_bytes_seen = None     # to notice a change made at the keypad or the app
        # Does the panel speak native TCP? Checked once at start-up, without a PIN: for the
        # Repairs suggestion on the web interface, and for the anonymous analytics.
        self.tcp_address = (base, TCP_PORT)
        self.tcp_available = None
        self.tcp_port_error = None       # why not, see check_port
        self._greeting_firmware = None
        # Gaps over TCP (the panel busy or silent): since start-up, and across restarts
        # in stats_store when __init__ provides one.
        self.tcp_gaps = 0
        self.tcp_gap_seconds = 0.0
        self.tcp_longest_gap = 0.0
        self._tcp_failure = None         # failure_reason of the last failed poll
        self._after_web = False          # no TCP poll has worked since the last web read
        self._gap_cause = (None, False)  # both of the above, when the current gap began
        self._gap_first = None           # what ended the working session: "timeout status"
        self._gap_started = None         # monotonic start of the first poll that failed
        self._poll_started = None
        self._busy_polls = 0             # failed polls in a row the panel answered "busy"
        self.stats_store = None
        self.tcp_stats = None
        if use_tcp:
            self.transport = "tcp"
            self._tcp_pins = {"1": self.client.pin}
            if second_pin:
                self._tcp_pins["2"] = second_pin
            self.tcp = SigmaTcpClient(base, self._tcp_pins["1"])
            if not all(SigmaTcpClient.pin_usable(pin) for pin in self._tcp_pins.values()):
                self._tcp_blocked = "native TCP needs numeric alarm PINs; enter them under Configure"
            # The alarm entities call the client; send their commands over TCP instead.
            self.client.perform_action = self.perform_action
            self.client.perform_partition_action = self.perform_partition_action

    async def _async_update_data(self):
        # Polling must not run while an arm/disarm action is in progress.
        async with self._poll_lock:
            await self._pace()
            async with self.lock:
                self._poll_started = time.monotonic()
                try:
                    data = await self.hass.async_add_executor_job(self._retry_with_backoff)
                    if self._failing_since is not None and self.tcp is not None:
                        # From the start of the first failed poll: a timeout alone takes 5 s.
                        gap = time.monotonic() - (self._gap_started or self._failing_since)
                        _LOGGER.info("Sigma native TCP: the panel answers again, after %.0f s", gap)
                        self._record_gap(gap)
                    self._last_data = data
                    self._consecutive_failures = 0
                    self._failing_since = self._gap_started = None
                    self._busy_polls = 0
                    self._streak_logged = False
                    self.last_error = None
                    return data
                except Exception as err:
                    if self._stopped:  # a reload, not a failure: no warning
                        if self._last_data is not None:
                            return self._last_data
                        raise UpdateFailed("Sigma: unloaded") from err
                    self._consecutive_failures += 1
                    self.last_error = str(err)
                    if self.tcp is not None and self._web is not None and not self._tcp_blocked:
                        return self._tcp_failed(err)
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

    async def _pace(self):
        """Keep sub-second polls at their interval, and back off after TCP failures."""
        if not PACE_POLLS:
            return
        loop = asyncio.get_running_loop()
        seconds = self.update_interval.total_seconds() if self.update_interval else 0
        gap = seconds if seconds < 1 else 0
        if self.tcp is not None and self._consecutive_failures:
            cap = TCP_FAILURE_BACKOFF_MAX if self._tcp_refused else TCP_RETRY_MAX
            gap = max(gap, min(2 ** (self._consecutive_failures - 1), cap))
            if self._busy_polls > 1:
                # The first retry stays quick: the panel is often busy for a moment only.
                gap = max(gap, TCP_BUSY_WAIT)
        if gap and self._last_poll_start is not None:
            wait = self._last_poll_start + gap - loop.time()
            if wait > 0:
                await _sleep(min(wait, gap))
        self._last_poll_start = loop.time()

    def _record_gap(self, seconds):
        """Count a TCP gap; kept across restarts for the analytics when there is a store."""
        self.tcp_gaps += 1
        self.tcp_gap_seconds += seconds
        self.tcp_longest_gap = max(self.tcp_longest_gap, seconds)
        if self.stats_store is None or self.tcp_stats is None:
            return
        stats = self.tcp_stats
        stats["gaps"] = stats.get("gaps", 0) + 1
        stats["seconds"] = round(stats.get("seconds", 0) + seconds, 1)
        stats["longest"] = round(max(stats.get("longest", 0), seconds), 1)
        reason, after_web = self._gap_cause
        if reason:
            causes = stats.setdefault("causes", {})
            causes[reason] = causes.get(reason, 0) + 1
        if self._gap_first:
            first = stats.setdefault("first", {})
            first[self._gap_first] = first.get(self._gap_first, 0) + 1
        if after_web:
            stats["after_web"] = stats.get("after_web", 0) + 1
        self.stats_store.async_delay_save(lambda: self.tcp_stats, 60)

    def _check_tcp_port(self):
        """Once, before the first web read: does the panel answer on its TCP port?"""
        firmware, self.tcp_port_error = check_port(*self.tcp_address)
        self.tcp_available = firmware is not None
        self._greeting_firmware = firmware
        self.client._config["tcp_available"] = self.tcp_available
        self.client._config["tcp_port_error"] = self.tcp_port_error
        self.client._config["greeting_firmware"] = firmware
        _LOGGER.debug("Sigma: native TCP port %s", "answers (firmware %s)" % firmware
                      if firmware else "does not answer (%s)" % self.tcp_port_error)
        if firmware:
            time.sleep(WEB_AFTER_TCP_DELAY)  # let the panel settle before the web login

    def _tcp_failed(self, err):
        """A failed TCP poll: the last state for a while, then unavailable.

        Counted in seconds, not polls: polls are 0.5 s apart, so three failed polls
        are over before the panel is done with whatever kept it busy.
        """
        now = time.monotonic()
        if self._failing_since is None:
            self._failing_since = now
            self._gap_started = self._poll_started
            self._gap_cause = (self._tcp_failure, self._after_web)
            # A session that was working ended; without one, the login itself failed.
            drop = self.tcp.drop or (self._tcp_failure, "login")
            self._gap_first = f"{drop[0]} {drop[1]}" if drop[0] else None
        self._busy_polls = self._busy_polls + 1 if self._tcp_failure == "busy" else 0
        elapsed = now - self._failing_since
        if self._last_data is not None and elapsed < TCP_KEEP_LAST_STATE:
            if not self._streak_logged:
                self._streak_logged = True
                _LOGGER.warning(
                    "Sigma native TCP: no answer from the panel (%s); keeping the last state "
                    "for up to %.0f s while retrying",
                    err, TCP_KEEP_LAST_STATE)
            else:
                _LOGGER.debug("Sigma native TCP: still no answer after %.0f s: %s", elapsed, err)
            return self._last_data
        if self._streak_logged is not None:  # once per streak
            self._streak_logged = None
            _LOGGER.error("Sigma native TCP: no answer from the panel for %.0f s, marking "
                          "unavailable: %s", elapsed, err)
        raise UpdateFailed(f"Sigma native TCP: no answer for {elapsed:.0f} s: {err}")

    def _must_block(self, err):
        """A rejected login stops TCP for good only if it is really about the PIN.

        The panel answers "Acces Denied" both to a wrong PIN and to a login while
        another TCP client (the S-Mobile app, tools/tcp_probe.py) is connected. A PIN
        the panel has already accepted is therefore retried, with backoff; one it never
        accepted, or a code the panel reports as blocked, is not.
        """
        if isinstance(err, TcpPartitionError):
            return True
        reason = str(err).casefold()
        if "blocked" in reason or "security code" in reason:
            return True
        return self.tcp.pin not in self._tcp_good_pins

    def _login_refused(self, err):
        """Log a refused login once per streak; the caller retries later."""
        if not self._denied_warned:
            self._denied_warned = True
            _LOGGER.warning(
                "Sigma native TCP: the panel refused the login (%s), although this PIN worked "
                "before. Another app is probably connected to it (the S-Mobile app, "
                "tools/tcp_probe.py); retrying with backoff", err)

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
                # An unloaded instance stopping mid-poll is expected on every reload.
                quiet = self._stopped or attempts == 1  # over TCP the coordinator logs the streak
                (_LOGGER.debug if quiet else _LOGGER.warning)("Attempt %d failed: %s", i, ex)
                if self._tcp_blocked or self._stopped:
                    break  # retrying cannot help, and must not reach the panel
                if i < attempts:
                    time.sleep(sigma_client.RETRY_BACKOFF_FACTOR * (2 ** (i - 1)))
        raise UpdateFailed(f"All fetch attempts failed: {last}")

    def _fetch(self):
        if self._stopped:
            raise UpdateFailed("Sigma: unloaded")
        if self.tcp_available is None:
            self._check_tcp_port()
        two = len(self.partition_ids) == 2
        if self.tcp is None:
            started = time.monotonic()
            data = self._fetch_partitions() if two else self._fetch_web()
            self.response_ms = round((time.monotonic() - started) * 1000)
            return data
        if self._web is None:
            # The first read of zone names and power, over the web, before TCP.
            if not two:
                data = self._fetch_web()
                self._tcp_good_pins.update(self._tcp_pins.values())  # the web accepted them
                return self._discover_partitions(data)
            data = self._fetch_partitions()
            self._tcp_good_pins.update(self._tcp_pins.values())
            self._web = {key: value for key, value in data.items() if key != "partition_2"}
            self._web2 = dict(data["partition_2"])
            self._web_at = time.monotonic()
            return data
        if self._tcp_blocked:
            raise UpdateFailed(f"Sigma: {self._tcp_blocked}")
        try:
            data = self._fetch_tcp()
            self._after_web = False
            self._denied_warned = False
            self._tcp_refused = False
            return data
        except (TcpAuthError, TcpPartitionError) as err:
            self.tcp.close()
            self._tcp_failure = failure_reason(err)
            if not self._must_block(err):
                self._tcp_refused = True
                self._login_refused(err)
                raise UpdateFailed(f"Sigma native TCP: the panel refused the login ({err}); "
                                   "another app is probably connected") from err
            # Never retry a rejected PIN: the panel can block it.
            self._tcp_blocked = f"{err}. Not retrying; check the PIN under Configure"
            _LOGGER.error("Sigma native TCP: %s", self._tcp_blocked)
            raise UpdateFailed(f"Sigma: {self._tcp_blocked}") from err
        except (TcpError, OSError) as err:
            self.tcp.close()  # the next attempt reconnects
            self._tcp_failure = failure_reason(err)
            self._tcp_refused = False
            raise UpdateFailed(f"Sigma native TCP: {err}") from err

    # ------------------------------------------------------------------ native TCP

    def _discover_partitions(self, data):
        """Start-up, one PIN over TCP: does that PIN also reach partition 2?

        A PIN can reach both partitions (the panel's own numbering). PARMASK alone is not
        proof: a single-partition panel can advertise two, and then answers partition=2
        with partition 1's status. Only a partition 2 status with zones counts.
        """
        if self._tcp_blocked:
            return data
        try:
            first = self._tcp_session("1")
            if 2 not in first.partitions:
                return data
            second = self.tcp.probe(2)
            if second is None or not second.zones:
                _LOGGER.debug("Sigma native TCP: partition 2 is advertised but not in use")
                return data
            names = self.tcp.zone_names(2)
        except (TcpAuthError, TcpPartitionError) as err:
            self.tcp.close()
            if not self._must_block(err):
                self._login_refused(err)
                return data  # polling retries the login; partition 2 is checked on reload
            # Never retry a rejected PIN: the panel can block it.
            self._tcp_blocked = f"{err}. Not retrying; check the PIN under Configure"
            _LOGGER.error("Sigma native TCP: %s", self._tcp_blocked)
            return data
        except (TcpError, OSError) as err:
            self.tcp.close()
            _LOGGER.warning("Sigma native TCP: could not check for a second partition (%s); "
                            "reload the integration to check again", err)
            return data
        self._web2 = {"zones": [
            {"zone": str(number), "description": names.get(number, ""),
             "status": "Open" if zone.open else "Closed", "bypass": zone.bypassed}
            for number, zone in sorted(second.zones.items())
        ]}
        self._tcp_pins["2"] = self._tcp_pins["1"]
        self.partition_ids = ("1", "2")
        self.client._config["partitions"] = 2
        _LOGGER.info("Sigma native TCP: the PIN also reaches partition 2 (%d zones)", len(second.zones))
        data = dict(data)
        data["zones_available"] = True
        data["partition_2"] = self._tcp_data(second, "2")
        return data

    def _tcp_status(self, partition="1"):
        started = time.monotonic()
        status = self._tcp_session(partition)
        self.tcp.drop = None  # the session works (again)
        self.response_ms = round((time.monotonic() - started) * 1000)
        self._last_tcp_status = status
        self._tcp_seen[partition] = (status, time.monotonic())
        return status

    def _tcp_session(self, partition="1"):
        """Status of ``partition``, logging in with its PIN first when needed."""
        if self.tcp.use_pin(self._tcp_pins[partition]):
            # Switching partition PIN: a new session, and the panel needs a moment first.
            time.sleep(TCP_PIN_SWITCH_DELAY)
        self._tcp_partition = partition
        if self.tcp.connected:
            return self.tcp.status(int(partition))
        if self.client._session_authenticated:
            # One session at a time: leave the web interface before logging in over TCP,
            # and give the panel a moment, or the TCP login times out.
            self.client.logout()
            time.sleep(WEB_AFTER_TCP_DELAY)
        status = self.tcp.status(int(partition))
        if not self._tcp_logged:
            self._tcp_logged = True
            _LOGGER.info("Sigma: polling over native TCP (firmware %s)", self.tcp.firmware)
        return status

    def _fetch_tcp(self):
        if len(self.partition_ids) == 2:
            return self._fetch_tcp_partitions()
        status = self._tcp_status()
        if time.monotonic() - self._web_at >= TCP_WEB_REFRESH:
            status = self._refresh_web(status)
        self._note_change(status)
        self._maybe_read_history()
        return self._tcp_data(status)

    def _fetch_tcp_partitions(self):
        """Both partitions over TCP, starting with the one already selected.

        With a PIN each, reading the other partition means a new login. So the session stays
        with one PIN for TCP_PARTITION_HOLD seconds, and the other partition keeps its last
        reading, unless its state changes: every status shows the state of all partitions.
        """
        if time.monotonic() - self._web_at >= TCP_WEB_REFRESH:
            self._web_read_between_tcp()
        first = self._tcp_partition or "1"
        results = {}
        for partition in (first, "2" if first == "1" else "1"):
            if partition != first and self._keep_partition(first, partition):
                results[partition] = self._tcp_data(self._tcp_seen[partition][0], partition)
                continue
            results[partition] = self._tcp_data(self._tcp_status(partition), partition)
            if partition == "1":
                self._note_change(self._last_tcp_status)
                self._maybe_read_history()  # while logged in with partition 1's PIN
            if partition != first:
                self._check_shared_state(first, partition)
        data = dict(results["1"])
        data["partition_2"] = results["2"]
        return data

    def _keep_partition(self, current, other):
        """Does the last reading of ``other`` still do, without logging in with its PIN?"""
        if self._tcp_pins[current] == self._tcp_pins[other]:
            return False  # one PIN for both: no login needed, read it every time
        if not self._tcp_shared_state or other not in self._tcp_seen:
            return False
        status, read_at = self._tcp_seen[other]
        if time.monotonic() - read_at >= TCP_PARTITION_HOLD:
            return False
        # Only a sign to look: a new state is read with the partition's own PIN before it's shown.
        number = int(other)
        return self._tcp_seen[current][0].part_bytes[number - 1:number] == (status.part_byte(number),)

    def _check_shared_state(self, current, other):
        """After reading both: did the session of ``current`` show the state of ``other``?

        Once can be a change between the two reads. Twice in a row, this panel doesn't show
        it, so go back to reading both partitions on every poll.
        """
        number = int(other)
        shown = self._tcp_seen[current][0].part_bytes[number - 1:number]
        if shown == (self._tcp_seen[other][0].part_byte(number),):
            self._tcp_hidden[other] = 0
            return
        self._tcp_hidden[other] += 1
        if self._tcp_hidden[other] >= 2 and self._tcp_shared_state:
            self._tcp_shared_state = False
            _LOGGER.info("Sigma native TCP: the PIN of partition %s does not show the state of "
                         "partition %s; reading both on every poll", current, other)

    def _history_soon(self):
        """Read the history at each HISTORY_FOLLOW_UPS delay from now."""
        now = time.monotonic()
        self._history_follow_ups = [now + delay for delay in HISTORY_FOLLOW_UPS]

    def _note_change(self, status):
        """A change of the state bytes (any source) makes the history worth reading soon."""
        if status is None:
            return
        if self._part_bytes_seen is not None and status.part_bytes != self._part_bytes_seen:
            self._history_soon()
        self._part_bytes_seen = status.part_bytes

    def _maybe_read_history(self):
        """The latest page of events and actions: once a minute, and a few times after a change.

        A failure never fails the poll: a panel without history is not asked again, and
        any other failure waits HISTORY_RETRY.
        """
        if not self._history_supported:
            return
        now = time.monotonic()
        follow_up = bool(self._history_follow_ups) and now >= self._history_follow_ups[0]
        if follow_up:
            self._history_follow_ups = [t for t in self._history_follow_ups if t > now]
        elif now - self._history_at < HISTORY_REFRESH:
            return
        self._history_at = now
        try:
            history = {kind: self._history_records(kind) for kind in ("events", "actions")}
        except TcpCommandRefused as err:
            self._history_supported = False
            _LOGGER.info("Sigma native TCP: the panel does not provide its history (%s)", err)
            return
        except (TcpError, OSError) as err:
            self.tcp.close()  # the next poll reconnects
            self._history_at = time.monotonic() + HISTORY_RETRY - HISTORY_REFRESH
            _LOGGER.warning("Sigma native TCP: reading the history failed (%s); "
                            "trying again in %.0f minutes", err, HISTORY_RETRY / 60)
            return
        self.history = history

    def _history_records(self, kind):
        """The newest HISTORY_RECORDS records, a page (usually 10) at a time."""
        records, start = [], 1
        for _ in range(HISTORY_RECORDS):  # bounded even if the panel misreports has_more
            page = self.tcp.history(1, kind, start)
            records += page.records
            if not page.has_more or not page.records or len(records) >= HISTORY_RECORDS:
                break
            start += len(page.records)
        return _without_stale_head(records[:HISTORY_RECORDS])

    def _refresh_web(self, before):
        """The web read every TCP_WEB_REFRESH seconds, for battery and mains power, between two TCP reads.

        The web page also shows the state, so compare it with the TCP state byte for free.
        """
        web = self._web_read_between_tcp()
        # One attempt: if the panel is not ready yet, this poll fails and the next reconnects.
        after = self._tcp_status()
        if web is not None:
            value = after.part_byte(1)
            if value == before.part_byte(1):
                self._learn(value, web["status"])
            else:
                _LOGGER.debug("State byte changed during the web read; not comparing it")
        return after

    def _web_read_between_tcp(self):
        """Close TCP, read the web interface once (partition 1), and leave it for TCP again."""
        self.tcp.close()
        self._after_web = True
        time.sleep(WEB_AFTER_TCP_DELAY)  # the panel needs a moment to switch sessions
        web = None
        try:
            if isinstance(self.client, PartitionClient):
                with self.client.partition_scope("1"):
                    web = self._read_web_once()
            else:
                web = self._read_web_once()
        except Exception as err:
            # Keep the last battery and mains readings; try again in a minute.
            self._web_at = time.monotonic() - max(TCP_WEB_REFRESH - TCP_WEB_RETRY, 0)
            _LOGGER.warning("Sigma web read failed, keeping the last readings: %s", err)
        time.sleep(WEB_AFTER_TCP_DELAY)
        return web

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
        if not status or value & TRIGGERED_BIT:
            return  # the web page has no wording for an alarm in progress
        current = self._tcp_state_value(value)
        if current != status:
            _LOGGER.warning(
                "Sigma native TCP: state byte 0x%02x is '%s' on the web interface, not '%s'; using '%s'",
                value, status, current, status,
            )
        self._tcp_states[value] = status

    def _tcp_state(self, status, partition="1"):
        return self._tcp_state_value(status.part_byte(int(partition)))

    def _tcp_state_value(self, value):
        if value & TRIGGERED_BIT:
            return "Triggered"
        return self._tcp_states.get(value) or decode_part_byte(value)

    def _tcp_data(self, status, partition="1"):
        """Coordinator data from a TCP status, with names and power from the web interface."""
        state = self._tcp_state(status, partition)
        names = self._web if partition == "1" else self._web2
        zones = []
        for zone in names["zones"]:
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
        data = {
            "status": state,
            "zones_bypassed": bypassed,
            "battery_volt": self._web["battery_volt"],
            "ac_power": self._web["ac_power"],
            "zones": zones,
        }
        if len(self.partition_ids) == 2:
            data["zones_available"] = True
        return data

    @property
    def firmware(self):
        """Panel firmware: from the TCP login, the web login page, or the port check."""
        if self.tcp is not None and self.tcp.firmware:
            return self.tcp.firmware
        return self.client.panel_firmware or self._greeting_firmware

    def close_tcp(self):
        if self.tcp is not None:
            self.tcp.close()

    def stop(self):
        """On unload: a poll still running must not reconnect and fight the new instance."""
        self._stopped = True
        if self.tcp is not None:
            self.tcp.stop()

    # ------------------------------------------------------------------ actions

    def perform_partition_action(self, action, partition):
        return self.perform_action(action, str(partition))

    def perform_action(self, action, partition="1"):
        """Arm, stay or disarm over TCP; runs in the executor."""
        return self._tcp_locked(action, lambda: self._tcp_action(action, partition))

    def perform_bypass(self, partition, zone, bypassed):
        """Bypass a zone, or remove its bypass, over TCP; runs in the executor."""
        if self.tcp is None:
            raise HomeAssistantError("Zone bypass needs the native TCP connection")
        action = "bypass" if bypassed else "unbypass"
        return self._tcp_locked(action, lambda: self._tcp_bypass(str(partition), int(zone), bypassed))

    def get_history(self, partition, kind, start=1, day=None):
        """One page of the panel's event or action history; runs in the executor."""
        if self.tcp is None:
            raise HomeAssistantError("The alarm history needs the native TCP connection")
        partition = str(partition)
        if partition not in self.partition_ids:
            raise HomeAssistantError(f"Partition {partition} is not set up")

        def read():
            self._tcp_status(partition)  # that partition's PIN and session
            return self.tcp.history(int(partition), kind, start, day)

        page = self._tcp_locked("history", read)
        if page is False:
            raise HomeAssistantError("Sigma: busy, try again")
        return page

    def _tcp_locked(self, action, operation):
        """Run ``operation`` under the action lock; a command is never sent twice."""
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
            result = operation()
            if action != "history":
                self._history_soon()  # show the command in the history as soon as it's logged
            return result
        except TcpCommandRefused as err:
            _LOGGER.error("[ACTION] The panel refused '%s': %s", action, err)
            raise HomeAssistantError(f"The alarm panel refused the command: {err}") from err
        except (TcpError, OSError) as err:
            self.close_tcp()
            if isinstance(err, (TcpAuthError, TcpPartitionError)) and self._must_block(err):
                self._tcp_blocked = f"{err}. Not retrying; check the PIN under Configure"
            if self._tcp_sent:
                # The command may have reached the panel: never send it twice.
                _LOGGER.error("[ACTION] '%s' outcome unknown after a TCP failure: %s", action, err)
                return False
            raise HomeAssistantError(f"Sigma native TCP unavailable: {err}") from err
        finally:
            self.hass.loop.call_soon_threadsafe(self.lock.release)

    def _tcp_action(self, action, partition="1"):
        desired = DESIRED_STATE[action]
        last = self._last_data or {}
        if partition == "2":
            last = last.get("partition_2") or {}
        current = last.get("status")
        if len(self.partition_ids) == 2 and action == "stay" and current == "Armed":
            # Same rule as the web interface's two-PIN mode.
            raise ActionNotAllowedError(
                "Cannot change a fully armed partition to perimeter mode directly. "
                "Disarm it manually first when you want to change mode."
            )
        # The last poll is at most one poll old: no extra status read before the command.
        if current == desired:
            _LOGGER.info("[ACTION] Partition %s already in desired state (%s)", partition, desired)
            return True
        if not self.tcp.connected or self._tcp_partition != partition:
            self._tcp_status(partition)  # connect first: a failure here means nothing was sent
        self._tcp_sent = True
        _LOGGER.debug("[ACTION] Sending '%s' for partition %s over TCP", action, partition)
        try:
            status = self.tcp.command(action, int(partition))
        except TcpCommandRefused as err:
            # "is armed" / "is disarmed": the state changed since the last poll.
            if not any(text in str(err).casefold() for text in ("is armed", "is disarmed")):
                raise
            status = self._tcp_status(partition)
        deadline = time.monotonic() + TCP_ACTION_TIMEOUT
        while True:
            if self._tcp_state(status, partition) == desired:
                _LOGGER.info("[ACTION SUCCESS] '%s' reached %s over TCP (partition %s)",
                             action, desired, partition)
                self._publish(status, partition)
                return True
            if time.monotonic() > deadline:
                _LOGGER.error(
                    "[ACTION FAILED] '%s' did not reach %s within %.0f s (state byte 0x%02x)",
                    action, desired, TCP_ACTION_TIMEOUT, status.part_byte(int(partition)),
                )
                return False
            time.sleep(0.2)
            status = self._tcp_status(partition)

    def _tcp_bypass(self, partition, zone, bypassed):
        if partition not in self.partition_ids:
            raise HomeAssistantError(f"Partition {partition} is not set up")
        status = self._tcp_status(partition)  # selects the partition the command acts on
        if zone not in status.zones:
            raise HomeAssistantError(f"Zone {zone} is not in partition {partition}")
        word = "bypassed" if bypassed else "not bypassed"
        if status.zones[zone].bypassed == bypassed:
            _LOGGER.info("[ACTION] Zone %s is already %s", zone, word)
            self._publish(status, partition)
            return True
        self._tcp_sent = True
        _LOGGER.debug("[ACTION] Zone %s: sending bypass %s over TCP", zone, "on" if bypassed else "off")
        status = self.tcp.bypass(zone, bypassed)
        deadline = time.monotonic() + TCP_ACTION_TIMEOUT
        while True:
            reading = status.zones.get(zone)
            if status.partition in (None, int(partition)) and reading and reading.bypassed == bypassed:
                _LOGGER.info("[ACTION SUCCESS] Zone %s is %s (partition %s)", zone, word, partition)
                self._publish(status, partition)
                return True
            if time.monotonic() > deadline:
                _LOGGER.error("[ACTION FAILED] Zone %s did not become %s within %.0f s",
                              zone, word, TCP_ACTION_TIMEOUT)
                return False
            time.sleep(0.2)
            status = self._tcp_status(partition)

    def _publish(self, status, partition="1"):
        self._tcp_seen[partition] = (status, time.monotonic())
        data = self._tcp_data(status, partition)
        if len(self.partition_ids) == 2:
            self.hass.loop.call_soon_threadsafe(self.async_set_partition_data, partition, data)
            return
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
