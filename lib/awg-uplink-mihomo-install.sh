#!/usr/bin/env bash
# Install pinned MetaCubeX/mihomo used by georouting. GPL-3.0 binary, downloaded at install time.
set -euo pipefail

MIHOMO_VERSION="${AWG_MIHOMO_VERSION:-v1.19.36}"
DEST="${AWG_MIHOMO_BIN:-/usr/local/bin/mihomo}"
ARCH="$(uname -m)"

case "$ARCH" in
  x86_64|amd64)
    ASSET="mihomo-linux-amd64-${MIHOMO_VERSION}.gz"
    SHA256="05b3d60ccfd828ce62f5b70e1e24f15b8e4cda312e4795d82775ed3ce0c0ffcf"
    ;;
  aarch64|arm64)
    ASSET="mihomo-linux-arm64-${MIHOMO_VERSION}.gz"
    SHA256="8ded8c0519e8c10cecdc0e41f1317e798c47947f7337c91a562600ab3ce60925"
    ;;
  *)
    echo "awg-uplink-mihomo-install: unsupported architecture: $ARCH" >&2
    exit 1
    ;;
esac

URL="https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/${ASSET}"

if [[ -x "$DEST" ]]; then
  have="$("$DEST" -v 2>/dev/null || true)"
  if [[ "$have" == *"${MIHOMO_VERSION#v}"* ]]; then
    echo "awg-uplink-mihomo-install: already installed ($have)"
    exit 0
  fi
fi

tmp="$(mktemp -d)"
cleanup() { rm -rf -- "$tmp"; }
trap cleanup EXIT

echo "awg-uplink-mihomo-install: downloading ${ASSET}"
curl -fsSL --retry 4 --retry-delay 2 -o "$tmp/$ASSET" "$URL"
echo "${SHA256}  $tmp/$ASSET" | sha256sum -c -
gzip -dc "$tmp/$ASSET" > "$tmp/mihomo"
chmod 755 "$tmp/mihomo"
install -d -m 755 "$(dirname "$DEST")"
install -m 755 "$tmp/mihomo" "$DEST"
"$DEST" -v
