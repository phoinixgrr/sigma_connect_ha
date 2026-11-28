#!/usr/bin/env python3
"""Read-only probe of a Sigma panel's native TCP protocol (port 5052).

See docs/tcp-protocol.md. Only the date handshake, the keypad PIN, `status`,
`partition=N`, `zones=N` and the history reads (`event_from=N,START`,
`action_from=N,START`) can be sent; anything else is refused before it reaches
the socket, so this tool cannot arm, disarm or bypass.

    python3 tools/tcp_probe.py HOST --handshake-only     # no PIN needed
    python3 tools/tcp_probe.py HOST [--history 10] [--raw]

The PIN is read from the file in $SIGMA_PIN_FILE (default ~/.sigma_pin) and never
printed. The panel allows one session at a time: logging in ends the integration's
session once, and it logs in again on its next check. Standard library only.
"""
import argparse
import os
import re
import socket
import sys
import time
from datetime import date

READ_ONLY = re.compile(
    r"\d{2}-\d{2}-\d{4}|code=\d+|status|partition=[1-8]|zones=[1-8]"
    r"|(?:event|action)_from=[1-8],\d{1,6}"
)

# State byte (PART). Confirmed on firmware 12.0: 00, 08, 0A. The rest follows the
# decoding reported for firmware 10.3 (issue #8) and is marked as a guess.
CONFIRMED_STATES = {0x00: "disarmed", 0x08: "armed (away)", 0x0A: "armed (stay)"}


def describe_state(value):
    if value & 0x20:
        return "alarm triggered (bit 0x20, unconfirmed on 12.0)"
    if value in CONFIRMED_STATES:
        return CONFIRMED_STATES[value]
    mode = value & 0x0F
    guess = "disarmed" if mode in (0, 1) else "armed (away)" if mode in (2, 3, 6, 7, 8, 9) else "armed (stay)"
    return f"{guess} (guess)"


class Panel:
    def __init__(self, host, port, timeout):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buffer = b""
        self.trailing = {}  # fields some firmware sends after THERM (for example ALARM=)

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

    def block(self, starts, ends):
        lines = []
        for _ in range(512):
            text = self.nonblank()
            if not lines and not text.startswith(starts):
                field = re.fullmatch(r"([A-Z]+)\s*=\s*(.*)", text.strip())
                if field:  # a line after THERM (some firmware sends ALARM=), not this reply
                    self.trailing[field[1]] = field[2]
                    continue
                raise RuntimeError(f"expected {starts!r}, got {text[:30]!r}")
            lines.append(text)
            if text.strip().startswith(ends):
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

    def history(self, kind, partition, start):
        """One page of events or actions: (records, more pages exist)."""
        prefix = kind.capitalize()
        self.send(f"{'event' if kind == 'events' else 'action'}_from={partition},{start}")
        lines = self.block((f"#{prefix}Start#", f"#{prefix}Continue#"), (f"#{prefix}End#", f"#{prefix}More#"))
        return lines[1:-1], lines[-1].strip().endswith("More#")

    def close(self):
        self.sock.close()


def _bits(value):
    return int.from_bytes(bytes(int(part, 16) for part in value.split(",")), "big")


def _numbers(mask):
    return [n + 1 for n in range(mask.bit_length()) if mask >> n & 1]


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
        self.partitions = _numbers(_bits(self.fields["PARMASK"]))
        self.part_bytes = [int(part, 16) for part in self.fields["PART"].split(",")]
        exists, opened, bypassed = (_bits(self.fields[k]) for k in ("MASK", "ZONES", "BYPASS"))
        self.zones = [(n, bool(opened >> (n - 1) & 1), bool(bypassed >> (n - 1) & 1)) for n in _numbers(exists)]

    def extras(self):
        """PGM outputs, temperatures and thermostats: present on the wire, encoding unconfirmed."""
        rows = []
        for label, mask_key, value_key in (("PGM outputs", "PGMMASK", "PGM"),
                                           ("temperature sensors", "TEMPMSK", "TEMP"),
                                           ("thermostats", "THERMSK", "THERM")):
            mask, value = self.fields.get(mask_key), self.fields.get(value_key)
            if mask is None:
                continue
            try:
                defined = _numbers(_bits(mask))
            except ValueError:
                rows.append(f"{label}: {mask_key}={mask} {value_key}={value}")
                continue
            if not defined:
                rows.append(f"{label}: none")
            else:
                rows.append(f"{label}: {defined} defined, raw {value_key}={value} (encoding unconfirmed)")
        others = {k: v for k, v in self.fields.items()
                  if k not in {"PARMASK", "PART", "MASK", "ZONES", "BYPASS",
                               "PGMMASK", "PGM", "TEMPMSK", "TEMP", "THERMSK", "THERM"}}
        rows += [f"other field: {k}={v}" for k, v in others.items()]
        return rows


def print_history(panel, kind, partition, count):
    records, start, more = [], 1, True
    while more and len(records) < count:
        page, more = panel.history(kind, partition, start)
        if not page:
            break
        records += page
        start += len(page)
    print(f"\n{kind} (latest {min(count, len(records))}):")
    for text in records[:count]:
        match = re.fullmatch(r"\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\d+)\s*(.*)", text)
        if match:
            _, day, clock, part, icon, description = match.groups()
            print(f"  {day} {clock}  p{part}  {description}")
        else:
            print(f"  {text.strip()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("host")
    parser.add_argument("--port", type=int, default=5052)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--handshake-only", action="store_true", help="stop before sending the PIN")
    parser.add_argument("--history", type=int, default=10, metavar="N",
                        help="show the latest N events and actions (0 to skip; default 10)")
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
        states = ", ".join(f"p{n}=0x{b:02x} {describe_state(b)}"
                           for n, b in enumerate(login.part_bytes, 1) if n in login.partitions)
        print(f"state bytes: {states}")
        for row in login.extras():
            print(row)

        for number in login.partitions:
            began = time.monotonic()
            names = panel.zone_names(number)
            status = panel.status(f"partition={number}")
            elapsed = (time.monotonic() - began) * 1000
            if status.partition != number:
                print(f"\npartition {number}: not reachable with this PIN "
                      f"(the panel answered for partition {status.partition})")
                continue
            value = status.part_bytes[number - 1]
            if not status.zones:
                print(f"\npartition {number}: no zones, not in use  (0x{value:02x}, {elapsed:.0f} ms)")
                continue
            opened = sum(1 for _, is_open, _ in status.zones if is_open)
            bypassed = sum(1 for _, _, byp in status.zones if byp)
            print(f"\npartition {number}: {describe_state(value)} (0x{value:02x}); {len(status.zones)} zones, "
                  f"{opened} open, {bypassed} bypassed  ({elapsed:.0f} ms)")
            for zone, is_open, byp in status.zones:
                state = ("open" if is_open else "closed") + (", bypassed" if byp else "")
                print(f"  zone {zone:2d}  {names.get(zone, ''):<30} {state}")
            if args.raw:
                print("  raw:", *status.lines, sep="\n    ")

        for key, value in panel.trailing.items():
            print(f"\nextra field after the status block: {key}={value} (meaning unconfirmed)")

        if args.history > 0:
            for kind in ("actions", "events"):
                try:
                    print_history(panel, kind, login.partition or 1, args.history)
                except RuntimeError as err:
                    print(f"\n{kind}: not available ({err})")
    except (OSError, RuntimeError) as err:
        sys.exit(f"error: {err}")
    finally:
        panel.close()
        print(f"\nclosed after {time.monotonic() - started:.1f} s")


if __name__ == "__main__":
    main()
