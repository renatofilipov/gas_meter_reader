# Gas Meter Reader add-on

Reads the 4 dials of the AC-250 gas meter from the ESP32-CAM image (AI-on-the-edge
`raw.jpg`) **offline** every full hour (10:00, 11:00, ...), matching Home Assistant's
hourly Energy statistics, and publishes the result to MQTT topic `gasmeter_local/reading`.

## Configuration

| Option | Default | Meaning |
|---|---|---|
| `image_url` | `http://192.168.68.121/img_tmp/raw.jpg` | camera image |
| `rotate_degrees` | `180` | raw.jpg is upside down |
| `interval_minutes` | `60` | how often to read (60 = every full hour). A low-confidence reading is retried after 5 minutes, up to 2 times |
| `mqtt_host` | `core-mosquitto` | the Mosquitto add-on (works from inside Home Assistant) |
| `mqtt_port` | `1883` | |
| `mqtt_username` / `mqtt_password` | `mqtt-gas` / empty | **fill in the password** |
| `mqtt_topic` | `gasmeter_local/reading` | must match the Home Assistant automation |
| `dark_fraction` | `0.55` | raise to 0.6 if pointers look broken up in debug.jpg |
| `max_gas_per_hour` | `1.5` | most gas (CCF) your home can use in an hour. A reading that goes down, or rises faster than this since the last trusted reading, is re-checked and otherwise marked low |

## Files

Everything the reader produces is in the **share** folder (Samba share `share`,
folder `gas_meter_reader`):

- `debug.jpg`: last image with the detected dials and pointer lines
- `last_image.jpg`: original camera image of the last reading
- `calibration.json`: saved dial positions (delete it to re-detect the dials
  after moving the camera)
- `state.json`: last result
- `history.json`: last trusted reading, used for the plausibility check (delete
  it if you replace the meter)

## Logs

The **Log** tab shows one line per reading with the value, the confidence and
any error.
