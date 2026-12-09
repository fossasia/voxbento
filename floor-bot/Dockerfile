FROM mcr.microsoft.com/playwright/python:v1.40.0-jammy

# Use the archive mirror for Jammy security packages because the rotating
# security mirror can briefly advertise indexes whose package files are gone.
# Keep retries and fail on incomplete indexes rather than installing partially.
RUN sed -i -E 's@https?://(security|ports)\.ubuntu\.com/ubuntu@https://archive.ubuntu.com/ubuntu@g; s@http://archive\.ubuntu\.com/@https://archive.ubuntu.com/@g' /etc/apt/sources.list \
    && apt-get -o Acquire::Retries=3 -o Acquire::https::Timeout=30 update --error-on=any \
    && apt-get -o Acquire::Retries=3 -o Acquire::https::Timeout=30 install -y \
    ffmpeg \
    pulseaudio \
    dbus \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY bot.py .

CMD ["sh", "-c", "pip install --no-cache-dir playwright==1.40.0 && python bot.py"]
