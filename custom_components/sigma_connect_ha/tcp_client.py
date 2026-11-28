"""Client for the panel's native TCP protocol (port 5052). See docs/tcp-protocol.md.

Synchronous, like SigmaClient: the coordinator runs it in the executor under its lock.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import logging
import re
import socket

_LOGGER = logging.getLogger(__name__)

TCP_PORT = 5052
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 5.0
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


def decode_part_byte(value: int) -> str:
    """Best guess for a state byte the web interface has not confirmed yet.

    This is the decoding reported for AEOLUS firmware 10.3 (issue #8). The coordinator
    only uses it when it cannot check the byte against the web interface.
    """
    mode = value & 0x0F
    if mode in (0, 1):
        return "Disarmed"
    if mode in (2, 3, 6, 7, 8, 9):
        return "Armed"
    return "Armed Perimeter"


def read_firmware(host: str, port: int = TCP_PORT, timeout: float = 3.0) -> str | None:
    """Firmware version from the TCP greeting, without logging in (no PIN is sent)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            reader = sock.makefile("rb")
            if reader.readline().strip() != b"ID:":
                return None
            sock.sendall((date.today().strftime("%d-%m-%Y") + "\n").encode("ascii"))
            for _ in range(3):
                line = reader.readline()
                if not line:
                    return None
                match = re.fullmatch(r"Version\s+(.+?)\s+OK", line.decode("utf-8", "replace").strip())
                if match:
                    return match[1]
    except (OSError, UnicodeError):
        return None
    return None


class SigmaTcpClient:
    """One persistent, authenticated connection to the panel."""

    COMMANDS = {"arm": "arm", "stay": "home", "disarm": "disarm"}

    def __init__(self, host: str, pin: str, port: int = TCP_PORT) -> None:
        self.host = host
        self.port = port
        self._pin = pin
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._stopped = False
        self.firmware: str | None = None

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
            raise
        except (OSError, UnicodeError) as err:
            self.close()
            raise TcpError(str(err) or type(err).__name__) from err

    # ------------------------------------------------------------------ session

    def connect(self) -> TcpStatus:
        """Open the connection and log in; returns the login status block."""
        self.close()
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

    def status(self, partition: int = 1) -> TcpStatus:
        """Select ``partition`` and read its status, reconnecting if needed."""
        reused = self._sock is not None
        if not reused:
            self.connect()

        def read():
            self._send(f"partition={partition}")
            result = self._status_block()
            if result.partition not in (None, partition):
                raise TcpPartitionError(
                    f"Asked for partition {partition}, the panel answered for {result.partition}"
                )
            return result

        try:
            return self._run(read)
        except (TcpAuthError, TcpPartitionError, TcpCommandRefused):
            raise
        except TcpError:
            if not reused:
                raise
            # An old connection was closed (someone opened the web interface): reconnect once.
            self.connect()
            return self._run(read)

    def command(self, action: str, partition: int = 1) -> TcpStatus:
        """Send arm, stay or disarm once. The caller verifies the result."""
        if self._sock is None:
            self.connect()

        def send():
            self._send(f"{self.COMMANDS[action]}={partition}")
            return self._status_block()

        return self._run(send)
