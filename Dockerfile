FROM debian:bookworm-slim

# Avoid interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install all required packages in a single layer
RUN apt-get update && apt-get install -y --no-install-recommends \
    rtl-sdr \
    librtlsdr-dev \
    multimon-ng \
    ffmpeg \
    sox \
    libsox-fmt-all \
    netcat-openbsd \
    python3 \
    procps \
    && rm -rf /var/lib/apt/lists/*

# Blacklist the kernel DVB driver that conflicts with rtl-sdr
RUN echo 'blacklist dvb_usb_rtl28xxu' > /etc/modprobe.d/blacklist-rtlsdr.conf

WORKDIR /app

# Copy lookup data
COPY data/ /app/data/

# Copy scripts
COPY scripts/ /app/scripts/
RUN chmod +x /app/scripts/*.sh /app/scripts/*.py

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
