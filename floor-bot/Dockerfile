FROM python:3.15-slim-bookworm

# Keep the floor bot image focused on the only browser it launches.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN printf 'Acquire::Retries "3";\nAcquire::http::Timeout "30";\nAcquire::https::Timeout "30";\n' > /etc/apt/apt.conf.d/80-retries \
    && apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends \
    ffmpeg \
    pulseaudio \
    dbus \
    libatomic1 \
    procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY bot.py .

CMD ["python", "bot.py"]
