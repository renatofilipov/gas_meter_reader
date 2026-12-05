ARG BUILD_FROM
FROM $BUILD_FROM

# OpenCV, NumPy and the MQTT client from Alpine's packages (prebuilt for the Pi)
RUN apk add --no-cache python3 py3-numpy py3-opencv py3-paho-mqtt

COPY meter_reader.py /app/meter_reader.py
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
