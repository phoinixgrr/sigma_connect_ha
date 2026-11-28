#!/usr/bin/env python3
"""Read-only probe of a Sigma panel's native TCP protocol (port 5052).

See docs/tcp-protocol.md. Only the date handshake, the keypad PIN, `status`,
`partition=N` and `zones=N` can be sent; anything else is refused before it
reaches the socket, so this tool cannot arm, disarm or bypass.

    python3 tools/tcp_probe.py HOST --handshake-only     # no PIN needed
    python3 tools/tcp_probe.py HOST [--raw]              # PIN from ~/.sigma_pin

The PIN is read from the file in $SIGMA_PIN_FILE (default ~/.sigma_pin) and never
printed. Logging in ends the integration's web session once; it logs in again.
Standard library only.
"""
import argparse
import os
import re
import socket
import sys
import time
from datetime import date

READ_ONLY = re.compile(r"\d{2}-\d{2}-\d{4}|code=\d+|status|partition=[1-8]|zones=[1-8]")


class Panel:
    def __init__(self, host, port, timeout):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buffer = b""

    def send(self, line):
        if not READ_ONLY.fullmatch(line):
            raise SystemExit(f"refusing to send a non read-only command ({line.split('=')[0]})")
        self.sock.sendall((line + "\n").encode("ascii"))

    def line(self):
        while b"\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("the panel closed the connection")
            self.buffer += chunk
        raw, self.buffer = self.buffer.split(b"\n", 1)
        text = raw.decode("utf-8", "replace").rstrip("\r")
        if text.startswith("ERROR:"):
            raise RuntimeError(f"panel replied {text}")
        return text

    def nonblank(self):
        while not (text := self.line()).strip():
            pass
        return text

    def block(self, start, end):
        lines = []
        for _ in range(512):
            text = self.nonblank()
            if not lines and not text.startswith(start):
                raise RuntimeError(f"expected {start!r}, got {text[:30]!r}")
            lines.append(text)
            if text.startswith(end):
                return lines
        raise RuntimeError("reply too long")

    def status(self, command):
        self.send(command)
        return Status(self.block("PARMASK=", "THERM="))

    def zone_names(self, partition):
        self.send(f"zones={partition}")
        names = {}
        for text in self.block("#ZonesStart#", "#ZonesEnd#")[1:-1]:
            match = re.fullmatch(r"\s*(\d+)(?:[ \t]+(.*))?", text)
            if match:
                names[int(match[1])] = (match[2] or "").strip()
        return names

    def close(self):
        self.sock.close()


def _bits(value):
    return int.from_bytes(bytes(int(part, 16) for part in value.split(",")), "big")


class Status:
    def __init__(self, lines):
        self.lines = lines
        self.fields = {}
        self.partition = None
        for text in lines:
            if text.startswith("Partition:"):
                self.partition = int(text.split(":", 1)[1])
            elif "=" in text:
                key, value = (part.strip() for part in text.split("=", 1))
                self.fields[key] = value
        defined = _bits(self.fields["PARMASK"])
        self.partitions = [n + 1 for n in range(defined.bit_length()) if defined >> n & 1]
        self.part_bytes = [int(part, 16) for part in self.fields["PART"].split(",")]
        exists, opened, bypassed = (_bits(self.fields[k]) for k in ("MASK", "ZONES", "BYPASS"))
        self.zones = [(n + 1, bool(opened >> n & 1), bool(bypassed >> n & 1))
                      for n in range(exists.bit_length()) if exists >> n & 1]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("host")
    parser.add_argument("--port", type=int, default=5052)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--handshake-only", action="store_true", help="stop before sending the PIN")
    parser.add_argument("--raw", action="store_true", help="also print each status block")
    args = parser.parse_args()

    started = time.monotonic()
    panel = Panel(args.host, args.port, args.timeout)
    try:
        if panel.nonblank() != "ID:":
            raise SystemExit("unexpected greeting; is this a Sigma panel?")
        panel.send(date.today().strftime("%d-%m-%Y"))
        print(panel.nonblank())  # Version <firmware> OK
        if args.handshake_only:
            return

        pin_file = os.path.expanduser(os.environ.get("SIGMA_PIN_FILE", "~/.sigma_pin"))
        with open(pin_file) as handle:
            panel.send("code=" + handle.read().strip())
        login = Status(panel.block("PARMASK=", "THERM="))
        print(f"logged in, partition {login.partition}; partitions defined: {login.partitions}")

        for number in login.partitions:
            began = time.monotonic()
            names = panel.zone_names(number)
            status = panel.status(f"partition={number}")
            elapsed = (time.monotonic() - began) * 1000
            if status.partition != number:
                print(f"\npartition {number}: not reachable with this PIN "
                      f"(the panel answered for partition {status.partition})")
                continue
            print(f"\npartition {number}: PART byte 0x{status.part_bytes[number - 1]:02x}  ({elapsed:.0f} ms)")
            for zone, is_open, bypassed in status.zones:
                state = ("open" if is_open else "closed") + (", bypassed" if bypassed else "")
                print(f"  zone {zone:2d}  {names.get(zone, ''):<30} {state}")
            if args.raw:
                print("  raw:", *status.lines, sep="\n    ")
    except (OSError, RuntimeError) as err:
        sys.exit(f"error: {err}")
    finally:
        panel.close()
        print(f"\nclosed after {time.monotonic() - started:.1f} s")


if __name__ == "__main__":
    main()
