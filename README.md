# Offline gas meter reader

Reads the 4 dials of your AC-250 gas meter from the ESP32-CAM image **on your own
computer**: no AI service, no internet, no cost. One reading takes well under a
second. It follows the same rules as the Claude prompt:

- dials 1 and 3 turn counterclockwise, dials 2 and 4 clockwise
- the narrow end of each pointer is the tip: it separates each pointer's thin
  tail from its wide body by shape, and measures the tail's direction
- each dial is cross-checked against the dial to its right, so a pointer that
  *looks* like it's on a number is resolved correctly
- if a tip and counterweight get mixed up, the cross-check spots it and corrects it
- the last dial gives the decimal (e.g. 1525.2)
- every reading gets a confidence (high / medium / low)

Results go to Home Assistant over MQTT. The included automation checks them and
spreads the usage hour by hour on the Energy dashboard, exactly like the Claude
version, using the same helpers and the same statistic, so your history continues.

## Files

| File | What it is |
|---|---|
| `meter_reader.py` | the program |
| `meter_reader.example.ini` | settings template: copy it to `meter_reader.ini` |
| `meter_reader.ini` | your settings with the MQTT password (not in git) |
| `requirements.txt` | Python packages it needs |
| `home_assistant_automation.yaml` | the new Home Assistant automation |
| `com.gasmeter.reader.plist` | keeps it running on a Mac (optional) |

Created automatically while running: `debug.jpg` (the last image with the dials
and pointer lines drawn on it), `last_image.jpg` (the original camera image of
the last run, handy for testing with `--file`), `state.json` (the last result)
and `calibration.json` (where the dials are).

## 1. Install (Mac)

1. The files live in `/Users/renato/Servidor/RaspberryPI/gas_meter_reader`.
2. In Terminal:
   ```bash
   cd /Users/renato/Servidor/RaspberryPI/gas_meter_reader
   pip3 install --user -r requirements.txt
   ```
3. Create your settings file (it is excluded from git so your password stays private):
   ```bash
   cp meter_reader.example.ini meter_reader.ini
   ```
   Then edit `meter_reader.ini`:
   - `password`: your MQTT password (the one that worked in your Python test)
   - `image_url` is already set to `http://192.168.68.121/img_tmp/raw.jpg`

## 2. First test

```bash
cd /Users/renato/Servidor/RaspberryPI/gas_meter_reader
python3 meter_reader.py --once --no-mqtt
```

This reads `raw.jpg` from the camera but doesn't send anything to Home Assistant.
It prints the result, for example:

```
"reading": 1525.2, "confidence": "high", ...
```

Open `debug.jpg`. You should see:

- the 4 dials **upright** with blue circles exactly on the dial rings
- a yellow line along each pointer's **narrow tip**
- each dial's position above it, and the reading in the top-left corner

If the image is upside down, change `rotate_degrees` in the ini file (180 ↔ 0).
If the circles are on the wrong things, run `python3 meter_reader.py --calibrate`
on a clear image. The first high-confidence reading saves the dial positions in
`calibration.json`, and later runs only fine-tune them.

## 3. Home Assistant

1. **Disable the Claude automation** ("Gas meter - read with Claude"). It writes
   to the same helpers, so the two shouldn't run together.
2. Create a new automation, open **⋮ → Edit in YAML**, paste
   `home_assistant_automation.yaml`, and save.
3. Make sure `input_number.gas_meter_claude` and `input_datetime.gas_meter_claude_time`
   hold your last correct reading and its time. They already do if the Claude
   version was working.

The Energy dashboard keeps using **Gas meter (Claude, hourly)**, so nothing
changes there.

## Running on Home Assistant OS (Raspberry Pi) - recommended

Home Assistant OS has no `apt`/`sudo`, so the reader runs as a **local add-on**
(folder `homeassistant_addon/gas_meter_reader`). Home Assistant builds it on the
Pi, starts it on boot, restarts it if it stops, and shows its logs.

1. Install the **Samba share** add-on (Settings > Add-ons > Add-on Store), set a
   username/password in its Configuration tab and start it.
2. On the Mac: Finder > Go > Connect to Server > `smb://homeassistant.local`,
   open the **addons** share and copy the folder
   `homeassistant_addon/gas_meter_reader` into it.
3. Settings > Add-ons > Add-on Store > ⋮ > **Check for updates**. "Gas Meter
   Reader" appears under **Local add-ons**. Open it and click **Install**
   (it builds on the Pi; this takes a few minutes the first time).
4. **Configuration** tab: enter the MQTT password (everything else is preset;
   `core-mosquitto` is the Mosquitto add-on). Save.
5. **Info** tab: turn on *Start on boot* and *Watchdog*, then **Start**.
6. **Log** tab: a reading appears right away, then every full hour.
7. Optional: copy your `calibration.json` into the **share** share, folder
   `gas_meter_reader`, so it uses the dial positions you already have.

`debug.jpg` and `last_image.jpg` are in the **share** share, folder `gas_meter_reader`.

**After changing `meter_reader.py`:** copy it into
`homeassistant_addon/gas_meter_reader/` too, raise `version` in its
`config.yaml`, and click **Update** (or **Rebuild**) in the add-on.

## 4. Keep it running (Mac / Linux)

**Mac (starts automatically, also after a restart):**
```bash
cp /Users/renato/Servidor/RaspberryPI/gas_meter_reader/com.gasmeter.reader.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.gasmeter.reader.plist
```
It takes a reading every full hour (`interval_minutes = 60`) and logs to `reader.log`.
To stop it: `launchctl unload ~/Library/LaunchAgents/com.gasmeter.reader.plist`.
The Mac has to be on and awake. A computer that's always on (Raspberry Pi, NAS,
mini PC) is better.

**Linux / Raspberry Pi:** install the packages the same way, then add to `crontab -e`:
```
0 * * * * cd /home/pi/meter_reader && /usr/bin/python3 meter_reader.py --once >> reader.log 2>&1
```

Home Assistant's Energy statistics are hourly, so one reading per hour is
enough. In continuous mode a low-confidence reading is retried after 5 minutes
(up to 2 times) within the same hour.

## Troubleshooting

| You see | Do this |
|---|---|
| `could not find the 4 dials` | Check `debug.jpg`. Wrong rotation? Image dark? Then `--calibrate` on a clear image. |
| `pointer not found on dial(s) X` | Glare or a very dark image. Improve the lighting, or try `dark_fraction = 0.6`. |
| One dial is always off by the same small amount | Set `angle_offsets` for that dial (degrees, + = clockwise). 36° = one digit. |
| `confidence: low` now and then | Normal: the reader retries after 5 minutes; if all tries fail, Home Assistant skips that hour and spreads the usage over the next one. A reading is low when a dial disagrees with its neighbour (`cross_check_error` above 0.45), or when the program's measurements of the dial 4 pointer differ by more than 3° (`angle_spread`), e.g. because of glare. Dials 1–3 are checked against their neighbour instead, so they only need `angle_spread` under 10°. |
| `first reading after a fresh start` | Normal after installing or deleting `history.json`: the first reading is only trusted once the next one (5 minutes later) agrees with it. |
| `implausible: ... vs last trusted reading ...` | The reading went down or jumped up more than any home can use (usually a pointer's counterweight taken for its tip). The reading is marked low and skipped. If the meter was really changed, delete `history.json`; otherwise the program trusts new readings by itself after 3 consistent ones. |
| A dial looks a little different from what you see on the meter | The photo is a snapshot: dial 4 keeps turning (one step = 100 cu ft), so compare with `last_image.jpg` rather than the meter itself. |
| Home Assistant gets nothing | Check `reader.log` for `MQTT publish failed`, and the MQTT host and password. |

Read a saved image instead of the camera: `python3 meter_reader.py --file photo.jpg`
(add `--no-mqtt` to test without sending the result to Home Assistant).
