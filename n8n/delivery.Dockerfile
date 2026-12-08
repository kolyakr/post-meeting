FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY scripts/delivery_service.py scripts/delivery_cycle.py scripts/linear_worker.py scripts/slack_worker.py scripts/replay.py scripts/fixture.py /app/scripts/
CMD ["python3", "-u", "scripts/delivery_service.py"]
