#!/usr/bin/env bash
# Build the piaware-sdl .deb inside a Raspberry Pi OS (trixie) container with podman.
#
#   ./build.sh                 # arm64, installs build deps each run
#   ARCH=armhf ./build.sh      # 32-bit (arm/v7)
#   PREBUILT=1 ./build.sh      # use the pre-baked image from the Containerfile
#
# On x86_64 hosts, register qemu binfmt once:
#   podman run --rm --privileged docker.io/multiarch/qemu-user-static --reset -p yes
set -euo pipefail

ARCH="${ARCH:-arm64}"
PREBUILT="${PREBUILT:-0}"
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUTDIR="${PROJECT_DIR}/dist"

case "$ARCH" in
    arm64) PLATFORM="linux/arm64";  BASE_TAG="trixie" ;;
    armhf) PLATFORM="linux/arm/v7"; BASE_TAG="armhf-trixie" ;;
    *) echo "Unknown ARCH '$ARCH' (use arm64 or armhf)" >&2; exit 1 ;;
esac

mkdir -p "$OUTDIR"

if [ "$PREBUILT" = "1" ]; then
    IMAGE="piaware-sdl-build:${ARCH}"
    podman build --platform "$PLATFORM" --build-arg BASE_TAG="$BASE_TAG" \
        -t "$IMAGE" -f "${PROJECT_DIR}/Containerfile" "$PROJECT_DIR"
    INSTALL_DEPS=""
else
    IMAGE="docker.io/vascoguita/raspios:${BASE_TAG}"
    INSTALL_DEPS="apt-get update && apt-get install -y --no-install-recommends \
        debhelper devscripts dpkg-dev fakeroot \
        python3 python3-venv ca-certificates &&"
fi

podman run --rm --platform "$PLATFORM" \
    -v "${PROJECT_DIR}":/build:Z -w /build "$IMAGE" \
    bash -euo pipefail -c "
        export DEBIAN_FRONTEND=noninteractive
        ${INSTALL_DEPS}
        dpkg-buildpackage -b -us -uc
        mkdir -p /build/dist
        cp /*.deb /build/dist/
        cp /*.buildinfo /*.changes /build/dist/ 2>/dev/null || true
    "

ls -1 "${OUTDIR}"/*.deb
