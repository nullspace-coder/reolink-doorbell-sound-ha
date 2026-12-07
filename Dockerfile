ARG BUILD_FROM=python:3.12-slim-bookworm
FROM ${BUILD_FROM}

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg espeak-ng \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/ /app/
RUN pip install --no-cache-dir /app
ENV DOORBELL_SOUNDS_FFMPEG=/usr/bin/ffmpeg PYTHONUNBUFFERED=1
COPY run.py /run.py
CMD ["python", "/run.py"]
