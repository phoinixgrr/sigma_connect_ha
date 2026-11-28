# How the TCP protocol was investigated

Sigma does not publish the port 5052 protocol. This is what was done, including the part that turned out to be a
dead end, so it can be checked or repeated. The protocol itself is in [tcp-protocol.md](tcp-protocol.md).

Only protocol facts are written down in this repository. No app code, assets or APK are redistributed.

## 1. Find the app on the phone

```sh
adb devices -l
adb shell pm list packages | grep -i -E "sigma|smobile"
adb shell dumpsys package gr.sigmasec.smobilecloud | grep -E "versionName|versionCode"
```

The phone has **S-Mobile Cloud**, package `gr.sigmasec.smobilecloud`, version 1.7.2 (code 40). No other Sigma app
was installed.

## 2. Pull it

```sh
mkdir smobile && cd smobile
adb shell pm path gr.sigmasec.smobilecloud      # base.apk plus split_config.*.apk
adb pull <path>/base.apk
adb pull <path>/split_config.arm64_v8a.apk      # and the other splits
```

Do this in a fresh directory and treat the APK as untrusted data: do not run anything from inside it.

## 3. Find out how it is built

```sh
unzip -l split_config.arm64_v8a.apk | grep "^.*lib/"
unzip -l base.apk | grep -E "flutter_assets|index.android.bundle|assets/public"
```

The 29 MB native split is only libVLC, for the camera views. There is no `libflutter.so` (as in KS Fit) and no
React Native bundle. `base.apk` has `assets/public/` full of Angular bundles (`main-es2015.*.js` and numbered chunks)
plus `capacitor` and `cordova` Java packages: an **Ionic/Capacitor** app. The logic is JavaScript.

## 4. Decompile anyway, then read the JavaScript

```sh
jadx -q -j 6 --no-res -d out base.apk      # about 6000 classes, under 10 seconds
unzip -q base.apk 'assets/public/*-es2015*.js' 'assets/public/plugins/*' 'assets/public/assets/i18n/*' -d js
```

jadx confirms there is no app logic in Java: the vendor packages hold only `MainActivity` and resources. The
Cordova plugins are HTTP, device, file, fingerprint, push, network information, settings, screen orientation and
VLC. There is **no TCP socket plugin**, so the app cannot open port 5052 at all.

The JavaScript has none of the protocol strings seen on the wire:

```sh
grep -l -E "PARMASK|ZonesStart|5052|code=" js/assets/public/*.js     # nothing
grep -ohE "https?://[a-zA-Z0-9._:/-]+" js/assets/public/*.js | sort -u
```

The only backend is `https://cloud.sigmasec.eu:3001/`: a REST API with a bearer token, plus a socket.io connection
to the same host for live updates. Adding a system asks for a **Cloud ID** and a user password, never an address or
port. So the panel connects out to Sigma's cloud, and the cloud relays. This app does not contain the local
protocol. That was the dead end.

## 5. What the app still tells you

The cloud's data model mirrors the panel, so the app explains what values mean:

- `grep -ohE '\.(post|get)\("[a-zA-Z0-9_/-]+' js/assets/public/*.js` lists the API: `user/login`,
  `user/addSystem`, `system/checkOnline`, `system/change`, `system/sectionHistory`, `system/editZone`,
  `system/editPgms`, `system/editThermostat`, and a few more. The `edit*` endpoints match the `PGM`, `THERM` and
  `TEMP` fields of the TCP status block.
- `system/change` carries `{serial_number, change: {entity, type, id, ...}}` with these entities: `section` (a
  partition, `state`), `zone` (`bypass`, `"1"` or `"2"`), `pgm` (`state`, `"1"` or `"2"`), `thermostat` (manual or
  automatic) and `emergency` (fire and other emergency keys).
- Partition states are three-character codes. Search for `"001","011","100"` to find the icon, colour and label
  functions: `000` disarmed; `001`, `011`, `100` armed; `010`, `101`, `110`, `111` stay armed. The arm, disarm and
  stay buttons send `001`, `000` and `010`. A separate `alarm` flag marks an alarm in progress.
- `assets/i18n/en.json` has the texts, for example "Open Zones! You can't arm the partition", which matches the
  panel's `ERROR:` reply for open zones.

## 6. Read the protocol from the panel itself

With no local app to read, the protocol came from two places: the fork's notes and tests, and the panel. The fork's
author studied Sigma's older **S-Mobile** app, a different app from S-Mobile Cloud, which connects to port 5052
directly. Issue #8 does not say how it was read. Pulling and decompiling S-Mobile the same way would be the next
step for the open questions. `tools/tcp_probe.py` replays the read-only part:

```sh
python3 tools/tcp_probe.py 192.168.x.y --handshake-only    # no PIN: prompt, date, firmware version, close
```

To log in, put the keypad PIN in a file only you can read, so it never appears on screen or in shell history:

```sh
read -s "PIN?Sigma keypad PIN: " && print -r -- "$PIN" > ~/.sigma_pin && chmod 600 ~/.sigma_pin; unset PIN
python3 tools/tcp_probe.py 192.168.x.y
rm ~/.sigma_pin
```

The probe refuses to send anything except the date, the PIN, `status`, `partition=N`, `zones=N` and the history
reads `event_from=N,START` and `action_from=N,START`. It cannot arm, disarm or bypass. It prints:

- the firmware version and the partitions the panel defines (`PARMASK`)
- each partition's state byte with its meaning (confirmed values, or marked as a guess), and how many zones are
  defined, open and bypassed; a partition without zones is reported as not in use
- each zone with its name and whether it is open or bypassed, and the response times
- the PGM output, temperature and thermostat fields (shown raw while their encoding is unknown), and any extra
  field the panel sends after the status block (some firmware sends `ALARM=`)
- the latest 10 actions and events from the panel's log; `--history N` for more, `--history 0` to skip

Add `--raw` to also print each status block, which you need to settle the open questions about `PART`.

Zone names, the action log and the status a PIN can read depend on the PIN's partition: a PIN for partition 2 can
read partition 1's status but gets an empty zone list and no actions for it.

**Stop Home Assistant's native TCP connection first** (set **Connection** to **Web interface**, or disable the
integration), or run the probe when nothing else is connected. While another TCP session is open, the panel answers
a second login with `ERROR: Acces Denied`, the same reply as for a wrong PIN.

To find the panel, scan for the web port; the TCP port is on the same address:

```sh
python3 - <<'EOF'
import socket
for i in range(1, 255):
    s = socket.socket(); s.settimeout(0.3)
    if s.connect_ex((f"192.168.1.{i}", 5053)) == 0: print(f"192.168.1.{i}")
    s.close()
EOF
```

## 7. Check it against the web interface

Every zone the probe reported as open was open on the integration's web sensors at the same moment, and all the
others were closed there too. The zone names matched the existing entity names (`KATΩ KEYPAD` and
`sensor.sigma_zone_01_kato_keypad_status`).

## Things worth knowing

- A TCP login ends the integration's web session on port 5053. The integration recovers on its next poll, but
  expect one `Session reuse failed` warning per probe run, and do not poll both ports continuously.
- Two TCP sessions do not mix: while one is open, the panel refuses the other's login with `ERROR: Acces Denied`
  (spelled that way), the reply it also gives for a wrong PIN. **live**
- On a panel with two partitions defined, a PIN can be limited to one of them. `partition=2` then answers with
  partition 1 without an error, so always check the `Partition:` line.
- Legal note: this is interoperability work on a panel the author owns. It is not affiliated with or endorsed by
  Sigma Security.
