"""Port 5052 of a FakePanel: the native TCP protocol described in docs/tcp-protocol.md.

It shares the FakePanel's partitions, zones and PINs, and the one-session rule: a TCP
login ends the web session, and a web login closes the TCP connection.

The state bytes are deliberately configurable: the real meaning of PART is only known
for 00 (disarmed), so the integration must learn the others from the web interface.
"""
from __future__ import annotations

import re
import socket
import socketserver
import threading

from .panel import ARMED, DISARMED, PERIMETER, FakePanel

COMMANDS = {"arm": ARMED, "home": PERIMETER, "disarm": DISARMED}


class FakeTcpPanel:
    def __init__(
        self,
        panel: FakePanel,
        *,
        firmware: str = "12.0",
        parmask: int = 0x03,  # the real single-partition test panel reports two
        state_bytes: dict[str, int] | None = None,
        trailing_alarm_line: bool = False,
    ) -> None:
        self.panel = panel
        self.firmware = firmware
        self.parmask = parmask
        self.state_bytes = state_bytes or {DISARMED: 0x00, ARMED: 0x02, PERIMETER: 0x04}
        self.trailing_alarm_line = trailing_alarm_line

        # What happened, for assertions.
        self.logins = 0
        self.rejected_logins = 0
        self.commands: list[str] = []  # e.g. "arm=1"
        self.received: list[str] = []  # every line, PINs masked

        # Faults.
        self.refuse_commands: str | None = None  # answer commands with "ERROR: <text>"
        self.drop_after_command = False  # change state, then close without replying

        self._active: socket.socket | None = None
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler, bind_and_activate=True)
        self._server.daemon_threads = True
        self._server.fake = self
        panel.login_hooks.append(self.kick)

    @property
    def address(self) -> tuple[str, int]:
        return self._server.server_address[:2]

    def start(self) -> FakeTcpPanel:
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        return self

    def stop(self) -> None:
        self.kick()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> FakeTcpPanel:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def kick(self) -> None:
        """End the TCP session, as a web login does on the real panel."""
        sock, self._active = self._active, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # ------------------------------------------------------------------ replies

    def _mask(self, numbers) -> str:
        value = 0
        for n in numbers:
            value |= 1 << (n - 1)
        return ",".join(f"{b:02X}" for b in value.to_bytes(10, "big"))

    def status_block(self, partition: str) -> list[str]:
        part = self.panel.partitions[partition]
        part_bytes = ["00"] * 4
        for number, p in self.panel.partitions.items():
            part_bytes[int(number) - 1] = f"{self.state_bytes[p.state]:02X}"
        zones = [(int(z.zone), z) for z in part.zones]
        lines = [
            f"PARMASK={self.parmask:02X}",
            "PART=   " + ",".join(part_bytes),
            "MASK=   " + self._mask(n for n, _ in zones),
            "ZONES=  " + self._mask(n for n, z in zones if z.open),
            "BYPASS= " + self._mask(n for n, z in zones if z.bypassed),
            f"Partition: {partition}",
            "PGMMASK= 00", "PGM= 00", "TEMPMSK= 00", "TEMP= 00", "THERMSK= 00", "THERM= 00",
        ]
        if self.trailing_alarm_line:
            lines.append("ALARM= 00")
        return lines


class _Handler(socketserver.StreamRequestHandler):
    def _write(self, *lines: str) -> None:
        self.wfile.write("".join(line + "\r\n" for line in lines).encode("utf-8"))

    def _read(self) -> str | None:
        raw = self.rfile.readline()
        if not raw:
            return None
        return raw.decode("ascii").strip()

    def handle(self) -> None:
        fake: FakeTcpPanel = self.server.fake
        panel = fake.panel
        try:
            self._write("ID:")
            if not re.fullmatch(r"\d{2}-\d{2}-\d{4}", self._read() or ""):
                return
            self._write(f"Version {fake.firmware} OK", "")
            line = self._read()
            if line is None:  # the client hung up after the greeting (firmware probe)
                return
            fake.received.append("code=****" if line.startswith("code=") else line)
            pin = line[5:] if line.startswith("code=") else None
            with panel._lock:
                partition = panel.pins.get(pin)
                if partition is None:
                    fake.rejected_logins += 1
                    self._write("ERROR: Access denied")
                    return
                fake.logins += 1
                panel.expire_sessions()  # one session at a time
                fake.kick()
                fake._active = self.request
                self._write(*fake.status_block(partition))
            reachable = set(panel.partitions) if panel.mode == "classic" else {partition}

            while (line := self._read()) is not None:
                fake.received.append(line)
                command, _, arg = line.partition("=")
                with panel._lock:
                    if line == "status":
                        self._write("", *fake.status_block(partition))
                    elif command == "partition" and arg in panel.partitions:
                        if arg in reachable:
                            partition = arg
                        self._write("", *fake.status_block(partition))
                    elif command == "zones":
                        names = panel.partitions[arg].zones if arg in reachable else []
                        self._write("#ZonesStart#", *(f"{z.zone} {z.description}" for z in names),
                                    "#ZonesEnd#")
                    elif command in COMMANDS and arg in reachable:
                        fake.commands.append(line)
                        if fake.refuse_commands:
                            self._write(f"ERROR: {fake.refuse_commands}")
                            continue
                        panel.partitions[arg].state = COMMANDS[command]
                        if fake.drop_after_command:
                            return
                        self._write("", *fake.status_block(partition))
                    else:
                        self._write("ERROR: Unknown command")
        except OSError:
            pass
        finally:
            if fake._active is self.request:
                fake._active = None
