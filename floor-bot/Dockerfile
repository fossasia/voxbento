FROM python:3.12-slim-bookworm

# Keep the floor bot image focused on the only browser it launches.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
    ffmpeg \
    pulseaudio \
    dbus \
    libatomic1 \
    procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY bot.py .

RUN pip install --no-cache-dir playwright==1.66.0 \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

CMD ["python", "bot.py"]
