FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    tar \
    ca-certificates \
    libssl-dev \
    netcat-openbsd \
    curl \
    && rm -rf /var/lib/apt/lists/*

ARG OPEND_VERSION=10.1.6108
ARG OPEND_URL=https://softwaredownload.futunn.com/Futu_OpenD_${OPEND_VERSION}_Ubuntu18.04.tar.gz

RUN mkdir -p /opt/opend /data/opend /data/logs && \
    wget -qO /tmp/opend.tar.gz "${OPEND_URL}" && \
    tar -xzf /tmp/opend.tar.gz -C /tmp && \
    rm /tmp/opend.tar.gz && \
    INNER=$(find /tmp -maxdepth 3 -type f -name "FutuOpenD" -exec dirname {} \; | head -1) && \
    if [ -z "$INNER" ] || [ ! -d "$INNER" ]; then \
        echo "ERROR: Could not locate extracted FutuOpenD binary." && exit 1; \
    fi && \
    cp -r "$INNER"/. /opt/opend/ && \
    rm -rf /tmp/Futu_OpenD_* /tmp/moomoo_OpenD_* && \
    chmod +x /opt/opend/FutuOpenD /opt/opend/FTWebSocket /opt/opend/FTUpdate 2>/dev/null || true

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /opt/opend

EXPOSE 11111

ENTRYPOINT ["/entrypoint.sh"]
