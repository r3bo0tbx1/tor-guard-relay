# syntax=docker/dockerfile:1.29.0
FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS builder
ENV GOTOOLCHAIN=local
RUN sed -i 's/http:/https:/g' /etc/apk/repositories && apk add --no-cache git
WORKDIR /go/src/lyrebird
ARG LYREBIRD_REVISION=0332f937b7406783ce894a9e2d300333a82b4790
RUN git init . && git remote add origin https://gitlab.torproject.org/tpo/anti-censorship/pluggable-transports/lyrebird.git \
 && git fetch --depth 1 origin "$LYREBIRD_REVISION" && git checkout --detach FETCH_HEAD
COPY build/lyrebird/go.mod build/lyrebird/go.sum ./
ARG TARGETOS
ARG TARGETARCH
RUN sha256sum go.mod > /tmp/go.mod.sha256 \
 && go mod download all && go mod verify \
 && sha256sum -c /tmp/go.mod.sha256 \
 && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /usr/bin/lyrebird ./cmd/lyrebird

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS build-tools
RUN sed -i 's/http:/https:/g' /etc/apk/repositories \
 && apk upgrade --no-cache \
 && apk add --no-cache alpine-sdk python3 gnupg libcap-dev libevent-dev libseccomp-dev openssl-dev xz-dev zlib-dev zstd-dev \
 && adduser -D -G abuild build

FROM build-tools AS busybox-builder
COPY build/busybox/ /build/busybox/
WORKDIR /home/build
RUN apk update && apk upgrade
USER build
RUN python3 /build/busybox/source.py
USER root
RUN if [ -f source/version ]; then apk add --no-cache perl linux-headers utmps-dev utmps-static zip; fi
USER build
RUN --network=none sh /build/busybox/build.sh

FROM build-tools AS tor-builder
COPY build/tor/ /build/tor/
USER build
RUN sh /build/tor/build.sh

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc

ARG BUILD_DATE
ARG BUILD_VERSION
ARG TARGETARCH
ARG SOURCE_REVISION=unknown
ARG LYREBIRD_REVISION=0332f937b7406783ce894a9e2d300333a82b4790

LABEL maintainer="rE-Bo0t.bx1 <r3bo0tbx1@brokenbotnet.com>" \
      org.opencontainers.image.title="Tor Guard Relay (Latest)" \
      org.opencontainers.image.description="🧅 Ultra-optimized Tor Guard/Exit/Bridge Relay AIO (Stable)" \
      org.opencontainers.image.version="${BUILD_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="https://github.com/r3bo0tbx1/tor-guard-relay" \
      org.opencontainers.image.documentation="https://github.com/r3bo0tbx1/tor-guard-relay#readme" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.vendor="rE-Bo0t.bx1" \
      org.opencontainers.image.authors="rE-Bo0t.bx1 <r3bo0tbx1@brokenbotnet.com>" \
      org.opencontainers.image.url="https://github.com/r3bo0tbx1/tor-guard-relay" \
      org.opencontainers.image.base.name="docker.io/library/alpine:3.25.0" \
      org.torproject.lyrebird.revision="${LYREBIRD_REVISION}" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"

SHELL ["/bin/ash", "-eo", "pipefail", "-c"]

# Prefer signed Alpine packages. Only a reviewed stale revision can use the offline build.
RUN --mount=type=bind,from=busybox-builder,source=/home/build/output,target=/tmp/busybox-package \
    --mount=type=bind,source=build/busybox/install.sh,target=/tmp/install-busybox.sh \
    sed -i 's/http:/https:/g' /etc/apk/repositories \
 && apk update && apk upgrade \
 && sh /tmp/install-busybox.sh 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && rm -rf /var/cache/apk/*

COPY --from=tor-builder /home/build/output/ /tmp/tor-package/
RUN set -eux \
 && { deluser klogd || true; } \
 && addgroup -g 101 -S tor \
 && adduser -u 100 -S -D -H -h /var/lib/tor -G tor -s /sbin/nologin tor \
 && cp /tmp/tor-package/relay-tor-source.rsa.pub /etc/apk/keys/ \
 && apk add --no-cache /tmp/tor-package/tor-*.apk tini \
 && rm -f /etc/apk/keys/relay-tor-source.rsa.pub \
 && rm -rf /tmp/tor-package \
 && mkdir -p /var/lib/tor /var/log/tor /run/tor /etc/tor \
 && chown -R tor:tor /var/lib/tor /var/log/tor /run/tor /etc/tor \
 && chmod 700 /var/lib/tor \
 && chmod 755 /var/log/tor /run/tor /etc/tor \
 && rm -f /etc/tor/torrc \
 && printf "Version: %s\nBuild Date: %s\nArchitecture: %s\n" \
    "${BUILD_VERSION:-unversioned}" "${BUILD_DATE:-unknown}" "${TARGETARCH:-amd64}" > /build-info.txt \
 && rm -rf /var/cache/apk/*

COPY --from=builder /usr/bin/lyrebird /usr/bin/lyrebird

COPY lib/ /usr/local/lib/relay/
COPY tools/doctor tools/config /usr/local/bin/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY healthcheck.sh /usr/local/bin/healthcheck.sh
COPY tools/status /usr/local/bin/status
COPY tools/health /usr/local/bin/health
COPY tools/refresh /usr/local/bin/refresh
COPY tools/fingerprint /usr/local/bin/fingerprint
COPY tools/bridge-line /usr/local/bin/bridge-line
COPY tools/gen-auth /usr/local/bin/gen-auth
COPY tools/gen-family /usr/local/bin/gen-family

RUN set -eux \
 && chmod +x /usr/local/bin/doctor /usr/local/bin/config /usr/local/bin/docker-entrypoint.sh \
              /usr/local/bin/healthcheck.sh \
              /usr/local/bin/status \
              /usr/local/bin/health \
              /usr/local/bin/refresh \
              /usr/local/bin/fingerprint \
              /usr/local/bin/bridge-line \
              /usr/local/bin/gen-auth \
              /usr/local/bin/gen-family \
 && echo "🧩 Registered diagnostic tools:" \
 && ls -lh /usr/local/bin/status /usr/local/bin/health /usr/local/bin/refresh /usr/local/bin/fingerprint /usr/local/bin/bridge-line

ENV TOR_DATA_DIR=/var/lib/tor \
    TOR_LOG_DIR=/var/log/tor \
    TOR_CONFIG=/etc/tor/torrc \
    TOR_RELAY_MODE=guard \
    TOR_NICKNAME="" \
    TOR_CONTACT_INFO="" \
    TOR_ORPORT=9001 \
    TOR_OBFS4_PORT=9002 \
    TOR_BANDWIDTH_RATE="" \
    TOR_BANDWIDTH_BURST="" \
    TOR_EXIT_POLICY="" \
    PATH="/usr/local/bin:$PATH"

RUN rm -rf /usr/share/man /tmp/* /var/tmp/* /root/.cache/*

USER tor

EXPOSE 9001 9002

HEALTHCHECK --interval=5m --timeout=15s --start-period=30s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["tor", "-f", "/etc/tor/torrc"]
