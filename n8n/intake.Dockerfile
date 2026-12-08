FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir 'psycopg[binary]==3.2.9'
WORKDIR /app
COPY scripts/intake.py scripts/intake_service.py /app/
USER 65534:65534
CMD ["python", "intake_service.py"]
