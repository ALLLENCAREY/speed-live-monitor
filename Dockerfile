FROM python:3.12-slim

WORKDIR /app
COPY speed_monitor.py .

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    POLL_INTERVAL=90 \
    STATE_FILE=/data/state.json

VOLUME ["/data"]

CMD ["python", "speed_monitor.py", "--loop"]