#!/usr/bin/env bash
# Download awg-uplink from GitHub (branch or tag) and run bootstrap in update-only mode.
# Preserves /etc/awg-uplink-webui (credentials, JSON) and nginx/TLS — bootstrap skips those in --update-files-only.
set -euo pipefail

REPO="${1:-antspopov/awg-uplink}"
configured_channel=""
if [[ -f /opt/awg-uplink/UPDATE_CHANNEL ]]; then
  configured_channel=$(tr -d '[:space:]' </opt/awg-uplink/UPDATE_CHANNEL | tr '[:upper:]' '[:lower:]')
fi
if [[ "$configured_channel" == "develop" ]]; then
  configured_channel="dev"
fi
if [[ "$configured_channel" != "dev" && "$configured_channel" != "main" ]]; then
  configured_channel="${AWG_UPLINK_UPDATE_BRANCH:-${2:-dev}}"
  configured_channel=$(printf '%s' "$configured_channel" | tr '[:upper:]' '[:lower:]')
  if [[ "$configured_channel" == "develop" ]]; then
    configured_channel="dev"
  fi
  if [[ "$configured_channel" != "main" ]]; then
    configured_channel="dev"
  fi
fi
REF="$configured_channel"
LOG="${AWG_WEBUI_UPDATE_LOG:-/var/lib/awg-uplink-webui/self-update.log}"

if [[ ${EUID:-0} -ne 0 ]]; then
  echo "awg-webui-self-update: root required" >&2
  exit 1
fi

install -d -m 700 /var/lib/awg-uplink-webui
exec >>"$LOG" 2>&1

echo "=== $(date -Is) self-update start repo=${REPO} ref=${REF} ==="

TMP=$(mktemp -d "/tmp/awg-webui-src.XXXXXX")
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT

URL="https://codeload.github.com/${REPO}/tar.gz/${REF}"
echo "Fetching ${URL}"
curl -fsSL -o "$TMP/archive.tgz" "$URL"

tar -xzf "$TMP/archive.tgz" -C "$TMP"
TOP=$(find "$TMP" -mindepth 1 -maxdepth 1 -type d ! -name '*.tgz' | head -1)
[[ -n "$TOP" ]] || { echo "empty extract"; exit 1; }
[[ -f "$TOP/awg-webui-bootstrap.sh" ]] || { echo "missing awg-webui-bootstrap.sh in archive"; exit 1; }

export AWG_UPLINK_UPDATE_BRANCH="$REF"
export AWG_UPLINK_REPO="$REPO"

normalize_commit() {
  local sha
  sha=$(printf '%s' "${1:-}" | tr -cd '0-9a-fA-F')
  if [[ ${#sha} -ge 7 ]]; then
    printf '%s\n' "$sha"
  fi
}

resolve_branch_commit() {
  local repo="$1" ref="$2" sha="" atom=""
  sha=$(normalize_commit "${AWG_UPLINK_COMMIT:-}")
  if [[ -n "$sha" ]]; then
    printf '%s\n' "$sha"
    return 0
  fi
  if command -v git >/dev/null 2>&1; then
    sha=$(git ls-remote "https://github.com/${repo}.git" "refs/heads/${ref}" 2>/dev/null | awk '{print $1; exit}')
    sha=$(normalize_commit "$sha")
    if [[ -n "$sha" ]]; then
      printf '%s\n' "$sha"
      return 0
    fi
  fi
  atom=$(curl -fsSL -A "awg-uplink-webui-update/1.0" \
    "https://github.com/${repo}/commits/${ref}.atom?t=$(date +%s)" 2>/dev/null || true)
  if [[ -n "$atom" ]]; then
    sha=$(printf '%s' "$atom" | python3 -c '
import re, sys
m = re.search(r"Grit::Commit/([0-9a-fA-F]{7,40})", sys.stdin.read())
print(m.group(1) if m else "")
' 2>/dev/null || true)
    sha=$(normalize_commit "$sha")
    if [[ -n "$sha" ]]; then
      printf '%s\n' "$sha"
      return 0
    fi
  fi
  # Commits API only when the feed and git did not already provide the SHA.
  sha=$(
    curl -fsSL -H "Accept: application/vnd.github+json" -H "User-Agent: awg-uplink-webui-update/1.0" \
      "https://api.github.com/repos/${repo}/commits/${ref}" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin).get("sha",""))' 2>/dev/null || true
  )
  normalize_commit "$sha"
}

COMMIT=$(resolve_branch_commit "$REPO" "$REF" || true)
if [[ -n "$COMMIT" ]]; then
  export AWG_UPLINK_COMMIT="$COMMIT"
  echo "Resolved ${REF} commit ${COMMIT:0:7}"
fi

export AWG_WEBUI_RESTART_DEFER=1
DEBIAN_FRONTEND=noninteractive bash "$TOP/awg-webui-bootstrap.sh" --update-files-only --install-deps
rc=$?
if [[ $rc -ne 0 ]]; then
  echo "bootstrap --update-files-only failed with exit $rc"
  exit "$rc"
fi

echo "=== $(date -Is) self-update finished OK ==="
