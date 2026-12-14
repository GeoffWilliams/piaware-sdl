ARG BASE_TAG=trixie
FROM docker.io/vascoguita/raspios:${BASE_TAG}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        debhelper devscripts dpkg-dev fakeroot \
        python3 python3-venv ca-certificates && \
    rm -rf /var/lib/apt/lists/*
WORKDIR /build
