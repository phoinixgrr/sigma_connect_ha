"""Client for the panel's native TCP protocol (port 5052). See docs/tcp-protocol.md.

Synchronous, like SigmaClient: the coordinator runs it in the executor under its lock.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import logging
import re
import socket
import time

_LOGGER = logging.getLogger(__name__)

TCP_PORT = 5052
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 5.0
RECONNECT_DELAY = 1.0  # after a failure: the panel needs a moment to end the old session
MAX_LINES = 512


class TcpError(Exception):
    """Transport or protocol failure: close the connection and use HTTP for now."""


class TcpAuthError(TcpError):
    """The panel rejected the PIN or blocked it. Never retry automatically."""


class TcpPartitionError(TcpError):
    """The PIN does not reach the requested partition."""


class TcpCommandRefused(TcpError):
    """The panel answered a command with ERROR (for example open zones)."""


def _bits(value: str) -> int:
    try:
        return int.from_bytes(bytes(int(part, 16) for part in value.split(",")), "big")
    except ValueError as err:
        raise TcpError("Invalid hexadecimal field") from err


@dataclass(frozen=True)
class TcpZone:
    number: int
    open: bool
    bypassed: bool


@dataclass(frozen=True)
class TcpStatus:
    partition: int | None
    partitions: tuple[int, ...]
    part_bytes: tuple[int, ...]
    zones: dict[int, TcpZone] = field(default_factory=dict)

    def part_byte(self, partition: int) -> int:
        try:
            return self.part_bytes[partition - 1]
        except IndexError as err:
            raise TcpError(f"No state byte for partition {partition}") from err


def parse_status(lines: list[str]) -> TcpStatus:
    fields: dict[str, str] = {}
    partition = None
    for text in lines:
        if text.startswith("Partition:"):
            try:
                partition = int(text.split(":", 1)[1])
            except ValueError as err:
                raise TcpError("Invalid partition line") from err
        elif "=" in text:
            key, value = (part.strip() for part in text.split("=", 1))
            fields[key] = value
    try:
        defined = _bits(fields["PARMASK"])
        part_bytes = tuple(int(part, 16) for part in fields["PART"].split(","))
        exists, opened, bypassed = (_bits(fields[key]) for key in ("MASK", "ZONES", "BYPASS"))
    except (KeyError, ValueError) as err:
        raise TcpError("Incomplete status block") from err
    zones = {
        n + 1: TcpZone(n + 1, bool(opened >> n & 1), bool(bypassed >> n & 1))
        for n in range(exists.bit_length())
        if exists >> n & 1
    }
    partitions = tuple(n + 1 for n in range(defined.bit_length()) if defined >> n & 1)
    return TcpStatus(partition, partitions, part_bytes, zones)


TRIGGERED_BIT = 0x20


def decode_part_byte(value: int) -> str:
    """Best guess for a state byte the web interface has not confirmed yet.

    This is the decoding reported for AEOLUS firmware 10.3 (issue #8). The coordinator
    only uses it when it cannot check the byte against the web interface.
    """
    if value & TRIGGERED_BIT:
        return "Triggered"
    mode = value & 0x0F
    if mode in (0, 1):
        return "Disarmed"
    if mode in (2, 3, 6, 7, 8, 9):
        return "Armed"
    return "Armed Perimeter"


@dataclass(frozen=True)
class HistoryPage:
    records: list[dict]
    has_more: bool


HISTORY_RECORD = re.compile(
    r"\s*(\d+)\s+(\d{2}-\d{2}-\d{4})\s+(\d{1,2}:\d{2}(?::\d{2})?)\s+(\d+)\s+(\d+)\s*(.*)"
)


def parse_history(lines: list[str]) -> HistoryPage:
    """One page of events or actions (see docs/tcp-protocol.md, History).

    The layout is the one reported for firmware 10.3; a record that does not match it is
    returned as raw text rather than dropped, so other firmware still shows something.
    """
    records = []
    for text in lines[1:-1]:
        match = HISTORY_RECORD.fullmatch(text)
        if match is None:
            records.append({"raw": text.strip()})
            continue
        index, day, clock, partition, icon, description = match.groups()
        records.append({
            "index": int(index),
            "date": day,
            "time": clock,
            "partition": int(partition),
            "icon": int(icon),
            "description": description.strip(),
        })
    return HistoryPage(records, lines[-1].endswith("More#"))


def parse_zone_names(lines: list[str]) -> dict[int, str]:
    names = {}
    for text in lines[1:-1]:
        match = re.fullmatch(r"\s*(\d+)(?:[ \t]+(.*))?", text)
        if match:
            names[int(match[1])] = (match[2] or "").strip()
    return names


def failure_reason(err: BaseException) -> str:
    """One word for why the panel did not answer, for the anonymous analytics."""
    if isinstance(err, TcpAuthError):
        return "denied"
    if "busy" in str(err).casefold():
        return "busy"
    cause = err if isinstance(err, OSError) else err.__cause__
    if isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, ConnectionRefusedError):
        return "refused"
    if isinstance(cause, ConnectionError) or "closed the connection" in str(err):
        return "closed"
    if isinstance(cause, OSError):
        return "unreachable"
    return "protocol"


def check_port(host: str, port: int = TCP_PORT, timeout: float = 3.0) -> tuple[str | None, str | None]:
    """Does the panel speak the native protocol on ``port``? (firmware, None) or (None, reason).

    Stops after the greeting ("ID:", the date, "Version <firmware> OK") and hangs up
    without sending a PIN, so it can neither fail a login nor count against one.
    The reason is failure_reason's, plus "silent" (connected, but the panel said nothing;
    "timeout" is no connection at all, as behind a firewall) and "greeting" (an unknown reply).
    """
    connected = False
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            connected = True
            sock.settimeout(timeout)
            reader = sock.makefile("rb")

            def line() -> str:
                for _ in range(8):
                    raw = reader.readline(256)
                    if not raw:
                        raise TcpError("The panel closed the connection")
                    text = raw.decode("utf-8", "replace").strip()
                    if "busy" in text.casefold():
                        raise TcpError("Panel busy")
                    if text:
                        return text
                return ""

            if line() != "ID:":
                return None, "greeting"
            sock.sendall((date.today().strftime("%d-%m-%Y") + "\n").encode("ascii"))
            match = re.fullmatch(r"Version\s+(.+?)\s+OK", line())
            return (match[1], None) if match else (None, "greeting")
    except (OSError, TcpError, UnicodeError) as err:
        reason = failure_reason(err)
        return None, "silent" if connected and reason == "timeout" else reason


class SigmaTcpClient:
    """One persistent, authenticated connection to the panel."""

    COMMANDS = {"arm": "arm", "stay": "home", "disarm": "disarm"}
    HISTORY = {"events": "event_from", "actions": "action_from"}

    def __init__(self, host: str, pin: str, port: int = TCP_PORT) -> None:
        self.host = host
        self.port = port
        self._pin = pin
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._stopped = False
        self._failed_at = float("-inf")
        self.firmware: str | None = None
        # Why a session that was working ended, and what we were asking for: ("timeout",
        # "status"). The reconnect can fail for another reason. The coordinator clears it.
        self.drop: tuple[str, str] | None = None

    @staticmethod
    def pin_usable(pin: str | None) -> bool:
        return bool(pin) and pin.isascii() and pin.isdigit()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    @property
    def pin(self) -> str:
        return self._pin

    def use_pin(self, pin: str) -> bool:
        """Log in with ``pin`` from the next connection on. True when that is a change."""
        if pin == self._pin:
            return False
        self.close()
        self._pin = pin
        return True

    def stop(self) -> None:
        """Close for good: the integration is unloading, so never connect again."""
        self._stopped = True
        self.close()

    def close(self) -> None:
        sock, self._sock, self._buffer = self._sock, None, b""
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    # ------------------------------------------------------------------ wire

    def _line(self) -> str:
        assert self._sock is not None
        while b"\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise TcpError("The panel closed the connection")
            self._buffer += chunk
            if len(self._buffer) > 65536:
                raise TcpError("Line too long")
        raw, self._buffer = self._buffer.split(b"\n", 1)
        text = raw.decode("utf-8", "replace").rstrip("\r")
        if text.startswith("ERROR:"):
            reason = text[6:].strip()
            folded = reason.casefold()
            if any(w in folded for w in ("access denied", "acces denied", "security code", "blocked")):
                raise TcpAuthError(f"Panel rejected the PIN ({reason})")
            if "busy" in folded:
                raise TcpError("Panel busy")
            raise TcpCommandRefused(reason)
        return text

    def _nonblank(self) -> str:
        for _ in range(MAX_LINES):
            text = self._line()
            if text.strip():
                return text
        raise TcpError("Too many empty lines")

    def _send(self, line: str) -> None:
        if self._sock is None:
            raise TcpError("Not connected")
        self._sock.sendall((line + "\n").encode("ascii"))

    def _framed(self, starts: tuple[str, ...], ends: tuple[str, ...]) -> list[str]:
        """Lines from a start marker to an end marker, such as #ZonesStart# ... #ZonesEnd#."""
        lines: list[str] = []
        for _ in range(MAX_LINES):
            text = self._nonblank().strip()
            if not lines and text not in starts:
                raise TcpError(f"Unexpected reply: {text[:20]!r}")
            lines.append(text)
            if text in ends:
                return lines
        raise TcpError("Reply too long")

    def _status_block(self) -> TcpStatus:
        lines: list[str] = []
        for _ in range(MAX_LINES):
            text = self._nonblank()
            if not lines and not text.startswith("PARMASK="):
                # Some firmware sends a trailing line (such as ALARM=) after THERM.
                _LOGGER.debug("Skipping unexpected line before a status block: %.20s", text)
                continue
            lines.append(text)
            if text.startswith("THERM="):
                return parse_status(lines)
        raise TcpError("Status block too long")

    def _run(self, operation):
        """Run one exchange; any failure closes the connection."""
        try:
            return operation()
        except TcpCommandRefused:
            raise
        except TcpError:
            self.close()
            self._failed_at = time.monotonic()
            raise
        except (OSError, UnicodeError) as err:
            self.close()
            self._failed_at = time.monotonic()
            raise TcpError(str(err) or type(err).__name__) from err

    # ------------------------------------------------------------------ session

    def connect(self) -> TcpStatus:
        """Open the connection and log in; returns the login status block."""
        self.close()
        wait = self._failed_at + RECONNECT_DELAY - time.monotonic()
        if wait > 0 and not self._stopped:
            time.sleep(wait)
        if self._stopped:
            raise TcpError("Stopped")

        def login():
            self._sock = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT)
            self._sock.settimeout(READ_TIMEOUT)
            if self._nonblank() != "ID:":
                raise TcpError("Unexpected greeting")
            self._send(date.today().strftime("%d-%m-%Y"))
            match = re.fullmatch(r"Version\s+(.+?)\s+OK", self._nonblank().strip())
            if not match:
                raise TcpError("Unexpected version reply")
            self.firmware = match[1]
            self._send("code=" + self._pin)
            return self._status_block()

        try:
            return self._run(login)
        except TcpCommandRefused as err:
            self.close()
            raise TcpError(f"Login failed ({err})") from err

    def _select(self, partition: int) -> TcpStatus:
        self._send(f"partition={partition}")
        return self._status_block()

    def _reading(self, read, request="status"):
        """Run a read-only exchange, reconnecting once if a reused connection died."""
        reused = self._sock is not None
        if not reused:
            self.connect()
        try:
            return self._run(read)
        except (TcpAuthError, TcpPartitionError, TcpCommandRefused):
            raise
        except TcpError as err:
            if not reused:
                raise
            self.drop = (failure_reason(err), request)
            if self.drop[0] == "busy":
                raise  # it just said so: the coordinator waits before the next attempt
            # An old connection was closed (someone opened the web interface): reconnect once.
            self.connect()
            return self._run(read)

    def status(self, partition: int = 1) -> TcpStatus:
        """Select ``partition`` and read its status, reconnecting if needed."""

        def read():
            result = self._select(partition)
            if result.partition not in (None, partition):
                raise TcpPartitionError(
                    f"Asked for partition {partition}, the panel answered for {result.partition}"
                )
            return result

        return self._reading(read)

    def probe(self, partition: int) -> TcpStatus | None:
        """The status of ``partition`` if this PIN reaches it, else None.

        Some panels advertise a partition in PARMASK that is not in use; selecting it then
        returns another partition's status (firmware 12.0) or no zones.
        """

        def read():
            result = self._select(partition)
            return result if result.partition == partition else None

        return self._reading(read)

    def zone_names(self, partition: int) -> dict[int, str]:
        """Zone names of ``partition`` (zones=N)."""

        def read():
            self._send(f"zones={partition}")
            return parse_zone_names(self._framed(("#ZonesStart#",), ("#ZonesEnd#",)))

        return self._reading(read)

    def history(self, partition: int, kind: str, start: int = 1, day: date | None = None) -> HistoryPage:
        """One page of the panel's event or action history; read-only."""
        prefix = kind.capitalize()
        if day is not None:
            command = f"{kind}={partition},{day:%d-%m-%Y}"
        else:
            command = f"{self.HISTORY[kind]}={partition},{start}"

        def read():
            self._send(command)
            return parse_history(self._framed(
                (f"#{prefix}Start#", f"#{prefix}Continue#"), (f"#{prefix}End#", f"#{prefix}More#")
            ))

        return self._reading(read, "history")

    def command(self, action: str, partition: int = 1) -> TcpStatus:
        """Send arm, stay or disarm once. The caller verifies the result."""
        return self._once(f"{self.COMMANDS[action]}={partition}")

    def bypass(self, zone: int, bypassed: bool) -> TcpStatus:
        """Bypass a zone, or remove its bypass, on the selected partition. Sent once."""
        return self._once(f"{'bypass_on' if bypassed else 'bypass_off'}={zone}")

    def _once(self, line: str) -> TcpStatus:
        if self._sock is None:
            self.connect()

        def send():
            self._send(line)
            return self._status_block()

        try:
            return self._run(send)
        except TcpCommandRefused:
            raise
        except TcpError as err:
            self.drop = (failure_reason(err), "command")
            raise
