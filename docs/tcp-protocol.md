# Native TCP protocol (port 5052)

The Ixion module of Sigma panels serves two local interfaces:

| Port | What it is | Used by |
|---|---|---|
| 5053 | Web interface (HTML) | Browsers, and this integration today (it scrapes the pages) |
| 5052 | Line-based text protocol | Sigma's mobile apps and [dimvas243's native TCP fork](https://github.com/dimvas243/sigma_connect_ha/tree/feature/native-tcp) ([issue #8](https://github.com/phoinixgrr/sigma_connect_ha/issues/8)) |

This page describes port 5052. Each fact is marked with where it comes from:

- **live**: read on an Ixion reporting `Version 12.0`, with one partition in use although the panel reports two
  (`PARMASK=03`), using read-only commands only. Nothing was armed, disarmed or bypassed.
- **fork**: reported by the fork's author on AEOLUS firmware 10.3, not checked here.
- **app**: meaning taken from the S-Mobile Cloud app (see [reverse-engineering.md](reverse-engineering.md)). The
  app talks to Sigma's cloud, not to this port, so these are hints about meaning, not about bytes.

The protocol is plain text and unencrypted, including the PIN. Use it only on a trusted local network and never
expose the port to the internet.

## Session

One TCP connection, one line per message, lines ending in `\n` (strip a trailing `\r`). Text is UTF-8: zone names
mix Greek and Latin letters. Empty lines can appear between responses and can be skipped. **live**

```
panel:  ID:
client: 28-11-2026                 today's date, DD-MM-YYYY
panel:  Version 12.0 OK            firmware version
client: code=1234                  keypad PIN, plain text
panel:  <status block>             login succeeded; the block is for the PIN's partition
```

After login the same connection accepts any number of commands, one at a time: send a line, read the whole reply,
then send the next. **live**

The panel allows one session at a time across both ports: each TCP login ended the integration's web session on
port 5053, and the integration logged `Session reuse failed` once per login, then logged in again. **live** Running
both transports against one panel causes repeated logouts.

Two TCP clients (for example Home Assistant and `tools/tcp_probe.py`, or the S-Mobile app) cannot share the panel
either: while one is connected, a login from the other is answered `ERROR: Acces Denied`, the same reply as for a
wrong PIN. **live**

Timing on firmware 12.0: 400–800 ms per request, and 714 ms on average over 5 back-to-back status reads. **live**
The fork reports 445 ms on average on 10.3.

### Errors

The panel reports errors as a line starting with `ERROR:`. The fork treats these texts as follows, **fork**:

| Text contains | Meaning |
|---|---|
| `access denied`, `acces denied`, `security code`, `blocked` | Wrong PIN or blocked. Do not retry automatically. |
| `busy` | Another client holds the panel. Wait (the fork waits at least 15 s). |
| `open zones` | Arming refused because zones are open. The app shows "Open Zones! You can't arm the partition". **app** |
| `is armed`, `is disarmed` | The command does not apply to the current state |

## Commands

| Command | Reply | Status |
|---|---|---|
| `status` | Status block for the selected partition | **live** |
| `partition=N` | Selects partition N, replies with its status block | **live**; see [PIN scope](#pin-scope) |
| `zones=N` | Zone names of partition N | **live** |
| `unique` | `UNIQUE=<identifier>` | **fork** |
| `event_from=N,START`, `action_from=N,START` | One page of the event or action history, from index START | **fork** |
| `events=N,DD-MM-YYYY`, `actions=N,DD-MM-YYYY` | One page of history for a day | **fork** |
| `arm=N`, `home=N`, `disarm=N` | Arm, stay-arm or disarm partition N; replies with a status block | **live** |
| `bypass_on=Z`, `bypass_off=Z` | Bypass zone Z, or remove the bypass | **fork**, not tested here |

There is no "arm all" command in the fork. The cloud app arms partitions one by one.

### PIN scope

The panel above reports two partitions (`PARMASK=03`), but only partition 1 is in use. Then:

- With partition 1's PIN, `partition=2` does not fail. It replies with partition 1's status block (`Partition: 1`).
- With a PIN that belongs to partition 2, login reports `Partition: 2`, `partition=2` answers with an empty `MASK`
  (no zones), `partition=1` still returns partition 1's status, but `zones=1` and the action log are empty. **live**
- `zones=2` replies with an empty list (`#ZonesStart#`, `#ZonesEnd#`).

So `PARMASK` can list partitions that are not in use, or that the PIN cannot reach. A client has to check the
`Partition:` line of every reply. **live** The fork takes its partition list from `PARMASK`, so on this
single-partition panel its setup fails with "Panel returned wrong partition".

## Status block

Sent after login, after `status` or `partition=N`, and after a control command. It starts with `PARMASK=` and ends
with `THERM=`. **live** Captured on the test panel (disarmed, zones 6, 10, 11, 12 and 14 open):

```
PARMASK=03
PART=   00,00,00,00
MASK=   00,00,00,00,00,00,00,00,7F,7F
ZONES=  00,00,00,00,00,00,00,00,2E,20
BYPASS= 00,00,00,00,00,00,00,00,00,00
Partition: 1
PGMMASK= ...
PGM= ...
TEMPMSK= ...
TEMP= ...
THERMSK= ...
THERM= ...
```

`Partition: N` came after `BYPASS` here; it is safest to accept it anywhere before `THERM`. Values are
comma-separated hex bytes, padded with spaces after the `=`.

| Field | Meaning |
|---|---|
| `PARMASK` | Bit mask of partitions. Bit 0 = partition 1. Can include partitions that are not in use. **live** |
| `PART` | One byte per partition, in order: the partition state. See below. |
| `MASK` | Bit mask of the zones that exist in the selected partition. **live** |
| `ZONES` | Bit mask of open zones. **live** (matched the web interface zone by zone) |
| `BYPASS` | Bit mask of bypassed zones. **live** (all zero, as on the web interface) |
| `Partition` | The partition this block describes. **live** |
| `PGMMASK`, `PGM` | Programmable outputs: which exist, and which are on. The app toggles PGMs. **app**, not decoded |
| `TEMPMSK`, `TEMP` | Temperature sensors. Not decoded. |
| `THERMSK`, `THERM` | Thermostats. The app switches them between manual and automatic. **app**, not decoded |
| `ALARM` | May appear after `THERM` on some firmware. **fork** |

### Zone bit masks

The zone masks are big-endian numbers: **bit 0 of the last byte is zone 1**, bit 7 of the last byte is zone 8, bit
0 of the byte before it is zone 9, and so on. Ten bytes give 80 zones. **live**

Worked example from the capture:

```
MASK  ... 7F 7F   0111 1111  0111 1111   zones 1-7 and 9-15 exist (no zone 8)
ZONES ... 2E 20   0010 1110  0010 0000   zone 6 open (last byte, bit 5)
                                         zones 10, 11, 12, 14 open (byte before, bits 1, 2, 3, 5)
```

These matched the integration's web readings exactly at the same moment.

Zone masks are per partition: `MASK` only covers the selected partition. **fork**

### Zone names

```
#ZonesStart#
1 KATΩ KEYPAD
2 KATΩ KAΘIΣTIKO
...
15 ΠANΩ W.C.
#ZonesEnd#
```

One line per zone: the number, a space or tab, then the name, which can be empty. **live**

### Partition state byte (`PART`)

Confirmed on firmware 12.0 by arming from Home Assistant over TCP and checking each value against the web
interface. **live**

| Byte | State |
|---|---|
| `00` | Disarmed |
| `08` | Armed (away) |
| `0A` | Stay (perimeter) armed |

These match the fork's decoding, **fork**: bit `0x20` = alarm triggered; low four bits 0 and 1 = disarmed; 2, 3,
6, 7, 8 and 9 = armed; anything else = stay armed. Triggered and the other values are not confirmed here.

The S-Mobile Cloud app's three-character codes (`000` disarmed, `001` armed, `010` stay, and so on) are the
cloud's own numbering, not this byte. **app**

## History

**live** on firmware 12.0 (events and actions, first page). The integration's `get_history` action sends `event_from=N,START`,
`action_from=N,START`, `events=N,DD-MM-YYYY` or `actions=N,DD-MM-YYYY`, and returns any record that does not
match the layout below as raw text.

```
#EventsStart#                       or #EventsContinue# for later pages
12 27-11-2026 21:05 1 3 <description>
...
#EventsEnd#                         or #EventsMore# when another page exists
```

Each record has an index, the panel's local date and time, the partition, an icon number and a free-text
description. On firmware 12.0 index 1 is the newest record, system events have partition 0 (for example the
daily `KΩΔIKOΣ TEST` at 00:05), and the actions include arming, disarming and bypass records such as
`AΦOΠΛIΣH AΠO KΩΔIKO 1`, `AΠOMAKPYΣMENH AΦOΠΛIΣH` and `BYPASS ZΩNHΣ 14 ...`. **live** Action history uses the same layout with `Actions` in the markers.

## Control commands

After `arm=N`, `home=N` or `disarm=N` the panel replies with a status block. On firmware 12.0, arm, stay and
disarm from Home Assistant were each confirmed by the following status reads. **live** The fork then
sends `partition=N` again and treats the command as done only if the new state matches. If the connection
drops after a command was sent, the outcome is unknown, so the fork reads the state instead of sending the command
again. Arming with open zones is refused (`ERROR:` with `open zones`). **fork**

The cloud app does not allow "stay arm all" while any partition is fully armed, and the integration's two-PIN mode
refuses armed to stay directly. Both suggest disarming first. **app**

## Battery and mains power

The status block has no battery voltage or mains power field. The web interface on port 5053 still has them.
**live** for the field list; the fork reads them over the web interface between TCP polls.

## Open questions

1. `PART` values for a triggered alarm, exit and entry delays.
2. `PGM`, `TEMP` and `THERM` encodings.
3. Whether a PIN that reaches several partitions sees them all through `partition=N`.
4. `unique` on firmware 12.0. History, zone bypass (`bypass_on=Z`, `bypass_off=Z` after `partition=N`, checked
   against `BYPASS`), `arm=1`, `home=1` and `disarm=1` are confirmed. **live** Disarming restores every bypassed
   zone: the action history shows `EΠANAΦOPA BYPASS ZΩNHΣ ...` for each one right after the disarm. **live**
5. Whether the panel ever sends anything unasked. The fork saw nothing while listening.

## How the integration uses it

From version 1.4.0 the integration can use this port when **Connection** is set to
**Native TCP**. From 1.6.0, setup logs in once over this port with the PIN(s), reading only, and new entries
use native TCP when the panel accepts. Entries on the web interface connect to this port once at start-up and
stop after the greeting (`ID:`, the date, `Version <firmware> OK`) without sending a PIN: if it answers,
Repairs suggests native TCP. In either mode the device shows the panel model and firmware from the web login
page, for example `AEOLUS  v12.0` and `Ixion Ver: 1.3.9`.

- It logs in with the alarm PIN already configured (or the web password when no PIN is set, as on the web
  interface). A PIN that is not all digits is never sent. A rejected PIN is never retried.
- The first poll after start-up is over the web interface, for the zone names, battery voltage and mains power.
  After that, polls use `partition=1` over TCP at the TCP refresh rate, one attempt each: the next
  poll is the retry. Every 5 minutes the integration closes TCP, waits a second (the panel needs it to switch
  sessions), logs in to the web interface once, reads the zones page (again, up to three times, if it comes back
  incomplete), logs out, waits a second and logs in over TCP again.
- There is no automatic switch to the web interface. When TCP fails, the poll fails like a failed web poll: the
  last readings are kept for a few polls, then the entities become unavailable, and each poll reconnects. A
  connection the panel closed (for example when someone opens the web interface) is reopened within the poll,
  after a second. When the panel answers `busy`, the next attempt is quick, and after a second `busy` in a row
  they are 15 seconds apart.
- The state comes from the `PART` byte alone (see the table above; other values use the fork's decoding).
  Commands and polls never read the web interface for it. The periodic web read also shows the state, and if
  it ever disagrees with the byte, the integration logs a warning and uses the web page's meaning for that byte.
- Arm, stay and disarm use `arm=1`, `home=1` and `disarm=1`. Each command is sent at most once; the integration
  then reads the state for up to 15 seconds. If the connection drops after sending, it does not send again. An
  `ERROR:` reply, such as open zones, and a command while TCP is down, are shown as errors in Home Assistant.
- With a second partition PIN, reading the other partition takes a new login with its PIN. The session stays with
  one PIN for 10 seconds, then switches to the other, with a one-second pause. In between, `PART` shows when the
  other partition's state changes, and the integration then switches at once and reads it with its own PIN. If a
  panel doesn't show the other partition's state, it reads both on every poll. Commands are sent on a session with
  that partition's PIN. Until 1.6.3 every poll switched PIN, and on some panels a login now and then got no answer.
  Not yet tested on a panel with a PIN per partition.
- The alarm entity shows the connection in its `transport` attribute (and `firmware` over TCP).
