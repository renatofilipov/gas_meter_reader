#!/usr/bin/with-contenv bashio
# Writes the reader's settings from the add-on Configuration tab, then runs it.

OUT=/share/gas_meter_reader      # debug.jpg, last_image.jpg, calibration.json, state.json
mkdir -p "$OUT"

cat > /app/meter_reader.ini <<INI
[camera]
image_url = $(bashio::config 'image_url')
rotate_degrees = $(bashio::config 'rotate_degrees')
timeout_seconds = 15

[dials]
directions = ccw, cw, ccw, cw
positions =
angle_offsets = 0, 0, 0, 0
dark_fraction = $(bashio::config 'dark_fraction')

[reading]
decimals = 1

[mqtt]
enabled = true
host = $(bashio::config 'mqtt_host')
port = $(bashio::config 'mqtt_port')
username = $(bashio::config 'mqtt_username')
password = $(bashio::config 'mqtt_password')
topic = $(bashio::config 'mqtt_topic')
client_id = gasmeter_local_reader

[run]
interval_minutes = $(bashio::config 'interval_minutes')
debug_image = ${OUT}/debug.jpg
last_image = ${OUT}/last_image.jpg
state_file = ${OUT}/state.json
calibration_file = ${OUT}/calibration.json
history_file = ${OUT}/history.json

[plausibility]
enabled = true
max_rate_per_hour = $(bashio::config 'max_gas_per_hour')
tolerance = 0.3
reanchor_after = 3
INI

bashio::log.info "Reading $(bashio::config 'image_url') every $(bashio::config 'interval_minutes') minutes"
bashio::log.info "Publishing to $(bashio::config 'mqtt_host'):$(bashio::config 'mqtt_port') topic $(bashio::config 'mqtt_topic')"
bashio::log.info "Debug images and calibration: ${OUT} (Samba share 'share')"

exec python3 -u /app/meter_reader.py --config /app/meter_reader.ini
