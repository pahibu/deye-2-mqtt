FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEYE2MQTT_CONFIG=/config/config.yaml

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY deye2mqtt/ deye2mqtt/

# dialout: access to /dev/ttyUSB* without root
RUN useradd --uid 1000 --no-create-home --groups dialout deye2mqtt
USER deye2mqtt

# The app only shuts down cleanly on SIGINT (KeyboardInterrupt), not on SIGTERM
STOPSIGNAL SIGINT

ENTRYPOINT ["python", "-m", "deye2mqtt"]
