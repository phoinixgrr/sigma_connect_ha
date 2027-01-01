![HACS badge](https://img.shields.io/badge/HACS-Default-orange.svg)
![GitHub release](https://img.shields.io/github/v/release/phoinixgrr/sigma_connect_ha)
![GitHub stars](https://img.shields.io/github/stars/phoinixgrr/sigma_connect_ha?style=social)
[![Validate with HACS Action](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/hacs-validation.yml/badge.svg)](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/hacs-validation.yml)
[![Validate with hassfest Action](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/hassfest-validation.yaml/badge.svg)](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/hassfest-validation.yaml)
[![Tests](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/tests.yml/badge.svg)](https://github.com/phoinixgrr/sigma_connect_ha/actions/workflows/tests.yml)
[![codecov](https://codecov.io/gh/phoinixgrr/sigma_connect_ha/branch/main/graph/badge.svg)](https://codecov.io/gh/phoinixgrr/sigma_connect_ha)

# Sigma Alarm Integration for Home Assistant

![Logo with Red Eggs](./images/logo-small.png "Easter Logo")

This custom integration connects **Sigma alarm panels** with the **Ixion** IP module to Home Assistant. It shows the alarm state, every zone, battery voltage and mains power, and it can arm, stay-arm and disarm the panel.

It talks to the panel in one of two ways, which you choose in the settings:

- **Native TCP** 🚀, recommended: it uses the panel's TCP port 5052, the protocol of Sigma's S-Mobile app, reverse-engineered by [@dimvas243](https://github.com/dimvas243). Much faster: updates every half second by default, and commands are confirmed by the panel directly. Setup picks it automatically when your panel supports it.
- **Web interface (HTTP)**: it reads the panel's web pages, as a browser would. Used for panels without native TCP.

![Alarm System](./images/alarm.jpg "Sigma Alarm Panel")

## Tested with

| IP module | Panel | Connection |
|---|---|---|
| Ixion v1.3.7 | not reported | Native TCP |
| Ixion v1.3.9 | AEOLUS v12.0 | Web interface and native TCP |
| Ixion v1.3.9 | S-PRO 32 v5.6, v11.2 | Native TCP |
| Ixion v1.3.9 | S-PRO 32 v11.5 | Web interface (the TCP port answers) |
| Ixion v1.3.9 | S-PRO 80 v11.4 | Native TCP |
| Ixion v1.4.0 | AEOLUS v11.7, v12.0 | Native TCP |
| Ixion v1.4.0 | AEOLUS v11.7, two partitions | Web interface |
| Ixion v1.4.0 | AEOLUS 16 v12.0 | Native TCP |
| Ixion v1.4.0 | S-PRO 32 v8.4, v11.4, v11.5, v11.8 | Native TCP |
| Ixion v1.4.0 | S-PRO 32 v9.7 | Web interface (the TCP port didn't answer on that install) |
| Ixion | AEOLUS v10.3, two partitions, one shared PIN | Native TCP, with bypass, history and partition detection |
| Axion v1.4.0 | S-PRO 64 | Web interface |
| Ixion/Axion v3.3.0 | S-PRO 32 v11.4, S-PRO 64 v11.4 | Native TCP |

Most native TCP rows come from anonymous usage reports of version 1.6.0 (December 2026): those installs run on native TCP. Port 5052 is served by the IP module, the same port the S-Mobile app uses, so it must also be reachable from Home Assistant.

⚠️ No guarantees for other models or firmware versions. If yours works (or doesn't), please open an issue.

Your Home Assistant must be able to reach the panel's IP address. Sigma panels connect to the network through an add-on module: [https://sigmasec.gr/ixion-ip](https://sigmasec.gr/ixion-ip)

## Features

- **Alarm status**: Disarmed, Armed (away) or Perimeter (stay), and Triggered over native TCP
- **Arming and disarming**: away, stay and disarm
- **Zone binary sensors**: one open/closed binary sensor per zone, for automations and dashboards
- **Zone sensors**: open/closed and bypass state for every zone
- **Zone bypass switches** (native TCP): bypass a zone, or remove its bypass, from Home Assistant
- **Bypassed zones**: whether the partition is armed with bypassed zones
- **Battery voltage** and **mains (AC) power**
- **Two partitions (optional)**: a second alarm entity and zone sensors, on their own device, for panels with a PIN per partition; over native TCP, a PIN that reaches both partitions is detected automatically
- **Native TCP (optional)**: fast polling over the panel's own protocol
- **Alarm history** (native TCP): **Sigma Last Event** and **Sigma Last Action** sensors with the latest 30 records, and any page of the panel's log through the `sigma_connect_ha.get_history` action
- **Diagnostics**: a panel connection sensor, a response time sensor (off by default), and **Download diagnostics** with credentials removed
- **Device information**: panel model, firmware and Ixion module version

![Demo HA Integration](./images/demo.png "Sigma Alarm Demo HA Integration")

### What you can build with it

![A security dashboard built on the integration's entities](./images/dashboard-demo.png "Security dashboard built with the Sigma Alarm entities")

A security dashboard made only from this integration's entities, with native TCP: alarm state and controls, mains power and battery, bypassed zones and the connection; every zone with how long it has been in its state and how often it opened in the last 24 hours (from Home Assistant's own history of the zone binary sensors); and the panel's own log from **Sigma Last Action** and **Sigma Last Event**, where one arm or disarm with its automatic bypasses becomes a single line. The dashboard itself is not part of the integration: it uses [button-card](https://github.com/custom-cards/button-card) and is shown as an example.

## Installation

### Option 1: HACS (recommended)

1. Go to **HACS > Integrations > ⋯ > Custom repositories**
2. Add this repository: `https://github.com/phoinixgrr/sigma_connect_ha`
3. Category: **Integration**
4. Click **Add**
5. Search for **Sigma Alarm** and install it

### Option 2: Manual

1. Copy the folder `custom_components/sigma_connect_ha/` to your Home Assistant `custom_components/` directory
2. Restart Home Assistant

## Configuration

1. Go to **Settings > Devices & Services**
2. Click **Add Integration**
3. Search for **Sigma Alarm**
4. Enter:
   - the alarm panel's IP address
   - the web interface username and password
   - **Alarm PIN – Partition 1** (the keypad code), if it differs from the password
   - **Alarm PIN – Partition 2**, only for a second partition (see [Two partitions](#two-partitions))

Setup then checks whether your panel supports [native TCP](#native-tcp): it logs in once over TCP with your PIN, reading only. If the panel accepts, the integration uses native TCP; otherwise it uses the web interface. The confirmation says which one, and you can change it later under **Configure**.

The device page shows the panel model, its firmware and the Ixion module version, as reported by the panel:

<img src="./images/device-info.png" alt="Sigma Alarm device info: AEOLUS, firmware 12.0, Ixion 1.3.9" width="450">

## Settings

Go to **Settings → Devices & Services → Sigma Alarm → Configure**:

<img src="./images/settings.png" alt="Sigma Alarm settings dialog" width="450">

| Option | Default | Description |
|---|:---:|---|
| **Alarm PIN – Partition 1** | — | Keypad code, if it differs from the web password |
| **Alarm PIN – Partition 2** | — | Keypad code of a second partition. Leave empty for one partition |
| **Connection** | Chosen at setup | **Native TCP** (see [Native TCP](#native-tcp)) or **Web interface (HTTP)**. New setups use native TCP when the panel supports it |
| **Refresh rate HTTP** | 10 s | How often the panel is checked over the web interface. At least 60 s with a second partition. Ignored with native TCP |
| **Refresh rate TCP** | 0.5 s | How often the panel is checked over native TCP. Ignored with the web interface |
| **Send anonymous usage statistics** | On | See [Anonymous analytics](#anonymous-analytics) |

Changes apply as soon as you press **Submit**: the integration reloads itself, no restart needed.

## Native TCP

> 🙌 **Kudos to [@dimvas243](https://github.com/dimvas243)** for the breakthrough: they reverse-engineered the native TCP protocol of the Sigma panels, mapped its commands and replies, and built the first working implementation, tested on their own two-partition AEOLUS. Their write-up in [issue #8](https://github.com/phoinixgrr/sigma_connect_ha/issues/8) is what made this connection possible. Thank you!

New setups use native TCP automatically when the panel supports it. A setup that already uses the web interface keeps it, and if its panel answers on port 5052, **Settings → Repairs** suggests switching (with a notification the first time): **Submit** switches, or ignore the suggestion to stay on the web interface. You can also set **Connection** to **Native TCP** under **Configure** at any time.

With native TCP, the integration polls the panel over its TCP port 5052 instead of reading its web pages:

- **Fast.** One short request per check, on a connection that stays open. The default refresh rate is 0.5 s.
- **Direct.** The alarm state comes from the panel as a code, and commands are confirmed by the panel's own reply.
- **Drop-in.** It uses the PINs you already entered, and every entity keeps its name and entity ID.

Good to know:

- The web interface is still read once at start-up and then every 5 minutes, for the zone names, battery voltage and mains power, which the TCP protocol doesn't provide.
- If the panel doesn't answer for a moment (it sometimes replies "Panel busy" for a few seconds, for example right after an arm or disarm), the last readings are kept for up to 60 seconds while it retries, every few seconds or every 15 seconds while the panel keeps saying it's busy; only then do the entities become unavailable. The **Panel connection** sensor turns off during such a gap and counts them in its `gaps_since_start` attribute.
- It never switches to the web interface on its own.
- The S-Mobile app works alongside native TCP: using the app doesn't disconnect Home Assistant (confirmed on AEOLUS v12.0 and v10.3).
- A PIN the panel rejects over TCP is never retried, so the panel can't block it. Fix the PIN under **Configure**.
- The alarm entity's `transport` attribute shows which connection is in use. To go back, set **Connection** to **Web interface**: the bypass switches, the history sensors and a partition 2 found over TCP are then removed, since the web interface can't provide them. Everything else keeps its entity ID.
- Runs on AEOLUS and S-PRO 32 panels with Ixion v1.3.7, v1.3.9 and v1.4.0; see [Tested with](#tested-with). Tested in depth on **AEOLUS v12.0** with **Ixion v1.3.9** (one partition), and by [@dimvas243](https://github.com/dimvas243) on **AEOLUS v10.3** with **two partitions and one shared PIN** ([#8](https://github.com/phoinixgrr/sigma_connect_ha/issues/8)). Separate PINs per partition over TCP are tested against the simulator only; reports are welcome. With separate PINs, arming, disarming and alarms show on both partitions right away, and zones within about 10 seconds.

Native TCP also adds:

- **Triggered.** While an alarm is in progress, the alarm entity is **Triggered** (bit `0x20` of the panel's state code). The web interface has no wording for it.
- **Zone bypass switches**, one per zone. Each command is sent once and only reported as done when the panel's bypass list confirms it. The panel can refuse a bypass (for example while armed); Home Assistant then shows the panel's reason. Disarming clears every bypass, so the switches turn off on their own after a disarm. The switches are configuration entities, so Home Assistant does not expose them to voice assistants unless you choose to.
- **Partition detection.** With one PIN, the integration checks at start-up whether that PIN also reaches partition 2, and adds it if so. A partition the panel lists but doesn't use is ignored.
- **History.** **Sigma Last Event** and **Sigma Last Action** show the newest record of the panel's log, and their `records` attribute holds the latest 30, for a Markdown card. They're read once a minute, and a few times in the half minute after any arm, disarm or bypass (also from the keypad or the app), because the panel writes its log a moment later. For older records, call the **Sigma Alarm: Get alarm history** action (`sigma_connect_ha.get_history`) from **Developer tools → Actions** or a script: it returns one page of events or actions; use **Starting record** for older pages, or a **Date**.

Bypass and history come from [@dimvas243](https://github.com/dimvas243)'s work on AEOLUS 10.3, and both are confirmed on AEOLUS v10.3 (two partitions) and v12.0. The triggered state is not confirmed yet.

A Markdown card for the history:

```yaml
type: markdown
content: |
  | Time | Action |
  |---|---|
  {% for r in state_attr('sensor.sigma_last_action', 'records') or [] -%}
  | {{ r.time }} | {{ r.description }} |
  {% endfor %}
```

The protocol is documented in [docs/tcp-protocol.md](docs/tcp-protocol.md), and how it was checked on a real panel in [docs/reverse-engineering.md](docs/reverse-engineering.md).

## Two partitions

For panels where each partition has its own PIN, such as AEOLUS with the Ixion module. Enter the second partition's PIN as **Alarm PIN – Partition 2**, during setup or under **Configure**.

This adds:

- **Sigma Alarm Partition 2**: a second alarm entity, armed and disarmed independently of partition 1
- partition 2 alarm status, bypassed zones, and zone status and bypass sensors
- a **Sigma Alarm Partition 2** device for these entities, under the panel's device

Battery voltage and mains power belong to the whole panel, so they stay single sensors. Partition 1 keeps its existing entities and entity IDs. With the field empty, nothing changes.

Good to know:

- Over the web interface, the refresh rate is at least 60 seconds, because each check logs in once per partition. Over native TCP the TCP refresh rate applies.
- Commands queue, so one automation can arm or disarm both partitions at once.
- A fully armed partition can't switch straight to perimeter mode. Disarm it first.
- Over the web interface, zone sensors can show as unavailable for a few seconds right after a command, until the next full read.

## One session at a time

The panel allows one session at a time, across the web interface and the TCP port (the S-Mobile app is not affected). While the integration is running, opening the panel's web page in a browser logs the integration out (it logs in again on the next check), and the integration logs your browser out in turn.

To use the panel's web page for a while, disable the integration in Home Assistant, and enable it again when you're done.

## How it works

Sigma does not publish an API. Both connections were reverse-engineered: the web interface for this integration, the TCP protocol by [@dimvas243](https://github.com/dimvas243) ([#8](https://github.com/phoinixgrr/sigma_connect_ha/issues/8)).

### Web interface

1. **GET /login.html** returns a one-time token in a hidden field (`gen_input`). The page also shows the panel model and firmware (for example `AEOLUS v12.0`) and the Ixion version.
2. The password is encrypted with that token by the same algorithm the page's JavaScript uses, ported to Python, and submitted with the username. The keypad PIN follows the same way.
3. The panel issues a session cookie (`SID=...`), used for every later request: selecting the partition, reading the status and zones pages, and the commands.

The commands are endpoints the web interface doesn't show. We found them by probing common paths after logging in:

- `/arm.html`: arm (away)
- `/stay.html`: arm perimeter (stay)
- `/disarm.html`: disarm
- `/done.html`: a hidden menu

![Hidden Menu](./images/hiddenmenu.png "Hidden Menu")

They answer `200 OK` and run the command for a logged-in session. More may exist; feel free to reach out 😎

### Native TCP

A plain-text, line-based protocol on port 5052: the panel greets with `ID:`, the client sends the date, the panel answers with its firmware version, and the client logs in with the keypad PIN. After that the same connection answers status requests with bit masks for the zones and one state code per partition, and accepts `arm=`, `home=` and `disarm=` commands. Details in [docs/tcp-protocol.md](docs/tcp-protocol.md).

## Security

| | Web interface | Native TCP |
|---|---|---|
| Encryption (TLS) | ❌ none | ❌ none |
| Password / PIN on the network | ⚠️ obfuscated with a one-time token, not securely encrypted | ⚠️ PIN sent in plain text |
| Session protection | ❌ anyone with the cookie can use the session | ❌ anyone on the network path can read the connection |

Recommendations:

- **Do not expose your alarm panel to the internet.**
- Keep it on a trusted local network or a separate VLAN.
- Treat both interfaces as legacy: don't rely on them as a security boundary.
- Avoid shared or public Wi-Fi unless the traffic goes through a VPN.

## Feedback

Found a bug or need a feature? Open an issue or a pull request in the [GitHub repository](https://github.com/phoinixgrr/sigma_connect_ha).

## 🐣 Easter egg

This project was developed as a hobby project during **Greek Easter 2025**, which is why you might notice a few red Easter eggs in the logo 🥚🇬🇷. A little nod to the timing, and a reminder that tech and tradition can happily coexist ✨

## Anonymous analytics

To help improve it, the integration can send an anonymous report at start-up, and once a day over native TCP. It never contains your username, password, PINs or zone names, and nothing about the alarm's state. It contains: a random-looking ID for the installation, the Home Assistant, Python and integration versions, the operating system, language and time zone, the panel's address as you entered it (normally a local one, such as `192.168.1.10`), the integration's settings, the number of zones and partitions and whether the partitions have separate PINs, the panel model, firmware and module version, whether the panel answers on its native TCP port (checked without a PIN) and if not, why, and with native TCP how often the connection had short gaps and what caused them. Turn it off anytime with **Send anonymous usage statistics** in the settings.

## Development & testing

### Running the tests

Requires Python 3.11 or newer.

```bash
pip install -r requirements_test.txt
pytest tests/
```

### Simulated panel

`tests/simulator` contains a fake Sigma panel that runs on your machine. Its web interface mimics what the integration relies on: the one-time login token with the encrypted password and PIN, the `SID` session cookie, one active session at a time, the status and zone pages, and the arm, disarm and stay endpoints. It has two styles:

- `classic`: one PIN, partitions selected through `part.cgi`
- `pin_scoped`: one PIN per partition (AEOLUS style)

`tests/simulator/tcp_panel.py` adds the native TCP port to the same fake panel, sharing its partitions, zones, PINs and the one-session rule.

The end-to-end tests run the real coordinator, clients, sensors and alarm entities against it:

- `tests/test_simulated_single_pin.py` records the exact requests and entities of a single-partition setup. If a change makes one of these tests fail, it changes behaviour for single-partition users, so make sure that's intended.
- `tests/test_simulated_two_pin.py` covers two-partition (two PIN) setups.
- `tests/test_native_tcp.py` covers the TCP protocol and the native TCP connection, with one and two partitions.
- `tests/test_zone_controls_and_history.py` covers the zone binary sensors, bypass switches, triggered state, partition detection, history and diagnostics.

The simulator's pages and replies are synthetic: they follow what the integration's parsers expect (and, for TCP, what was seen on a real panel). Passing tests mean the integration's logic is right, not that a specific panel or firmware version works.

### Trying the integration without a panel

```bash
python -m tests.simulator                    # one partition, PIN 1234
python -m tests.simulator --mode pin_scoped  # two partitions, PINs 1234 and 5678
```

Add the integration in a development Home Assistant using the IP address of the machine running the simulator, username `admin`, password `secret` and PIN `1234` (and `5678` as Alarm PIN – Partition 2 for two partitions). The integration always connects to port 5053, so keep the default port. The standalone simulator serves the web interface only, so keep **Connection** on **Web interface**. Anonymous analytics are on by default; turn them off in the settings if you don't want test runs counted.

At the simulator's prompt you can change things as if from the keypad (`arm 1`, `open 1 2`), end the session (`expire`), or cause faults (`empty 2` for an empty zone table, `ignore 1` to ignore the next command, `fail zones.html 3` for HTTP 500s). `status` shows the current state.

### Reproducing a bug

`FakePanel` has switches for common failures: `expire_sessions()`, `empty_zones`, `ignore_commands`, `fail_requests` and `holding_commands()` (a slow panel). `FakeTcpPanel` has `refuse_commands`, `drop_after_command` and `kick()`. Use them to turn a reported problem into a test; the existing tests show how.

### Probing a panel's TCP port

`tools/tcp_probe.py` reads a panel over port 5052 without being able to change anything: it only sends the login and read commands. It shows the firmware, each partition's state and zones (open, bypassed, names), the PGM, temperature and thermostat fields, and the latest actions and events from the panel's log.

```sh
python3 tools/tcp_probe.py 192.168.x.y                    # PIN from ~/.sigma_pin, never printed
python3 tools/tcp_probe.py 192.168.x.y --history 30 --raw
```

Stop Home Assistant's native TCP connection while you use it: the panel allows one TCP session, and refuses the other login with `Acces Denied`. See [docs/reverse-engineering.md](docs/reverse-engineering.md).

## ☕ Support my work

If you find this project helpful and want to support my work, feel free to donate via PayPal:

[https://paypal.me/amaziotis](https://paypal.me/amaziotis)
