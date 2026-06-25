FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev ffmpeg && rm -rf /var/lib/apt/lists/*

COPY api/requirements.txt /tmp/api_requirements.txt
RUN pip install --no-cache-dir -r /tmp/api_requirements.txt

COPY worker/requirements.txt /tmp/worker_requirements.txt
RUN pip install --no-cache-dir -r /tmp/worker_requirements.txt

COPY api/ /app/api/
COPY worker/ /app/worker/
COPY config.py /app/config.py
COPY email_service.py /app/email_service.py

CMD ["python", "worker/worker.py"]
