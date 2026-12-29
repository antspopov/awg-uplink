#!/usr/bin/env bash
# Install AmneziaVPN (amnezia-awg2) and AmneziaDNS the same way the Amnezia app does.
# Existing amnezia-awg, amnezia-awg2, and amnezia-dns containers are kept as-is:
# they are not recreated, rebuilt, or reconfigured, and peers are not wiped.
set -euo pipefail

log() { echo "[awg-uplink-amnezia-install] $*"; }
die() { echo "[awg-uplink-amnezia-install] ERROR: $*" >&2; exit 1; }

PLAN_ONLY=0
if [[ "${1:-}" == "--plan" ]]; then
  PLAN_ONLY=1
fi

need_root() {
  [[ ${EUID:-0} -eq 0 ]] || die "run as root"
}

container_exists() {
  docker inspect -f '{{.Id}}' "$1" >/dev/null 2>&1
}

container_running() {
  [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || true)" == "true" ]]
}

ensure_docker() {
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: docker is missing or not running"
    return 0
  fi
  if ! command -v apt-get >/dev/null 2>&1; then
    die "docker is required and apt-get is not available"
  fi
  log "Installing Docker (docker.io), same runtime the Amnezia app uses..."
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y >/dev/null
  apt-get install -y docker.io >/dev/null
  systemctl enable --now docker >/dev/null 2>&1 || true
  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if docker info >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  die "docker did not start"
}

ensure_network() {
  if docker network inspect amnezia-dns-net >/dev/null 2>&1; then
    log "keep network amnezia-dns-net"
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: create network amnezia-dns-net"
    return 0
  fi
  log "Creating Docker network amnezia-dns-net (172.29.172.0/24, bridge amn0)"
  docker network create \
    --driver bridge \
    --subnet=172.29.172.0/24 \
    --opt com.docker.network.bridge.name=amn0 \
    amnezia-dns-net >/dev/null
}

keep_or_start() {
  local name="$1"
  if container_running "$name"; then
    log "keep $name (already exists, not recreating)"
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: start existing $name without recreate"
    return 0
  fi
  log "keep $name (already exists, not recreating); starting stopped container"
  docker start "$name" >/dev/null
}

connect_dns_net() {
  local name="$1"
  container_exists "$name" || return 0
  docker network inspect amnezia-dns-net >/dev/null 2>&1 || return 0
  if docker inspect -f '{{json .NetworkSettings.Networks}}' "$name" 2>/dev/null | grep -q 'amnezia-dns-net'; then
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: connect existing $name to amnezia-dns-net"
    return 0
  fi
  log "Connecting existing $name to amnezia-dns-net"
  docker network connect amnezia-dns-net "$name" >/dev/null 2>&1 || log "warning: could not connect $name to amnezia-dns-net"
}

write_dns_dockerfile() {
  local dir=/opt/amnezia/amnezia-dns
  install -d -m 755 "$dir"
  cat >"$dir/Dockerfile" <<'EOF'
FROM mvance/unbound:latest

LABEL maintainer="AmneziaVPN"

RUN echo " \n\
domain-insecure: \"coin.\"\n\
domain-insecure: \"emc.\"\n\
domain-insecure: \"lib.\"\n\
domain-insecure: \"bazar.\"\n\
domain-insecure: \"enum.\"\n\
\n\
stub-zone:\n\
   name: coin.\n\
   stub-host: seed1.emercoin.com\n\
   stub-host: seed2.emercoin.com\n\
   stub-first: yes\n\
\n\
stub-zone:\n\
   name: emc.\n\
   stub-host: seed1.emercoin.com\n\
   stub-host: seed2.emercoin.com\n\
   stub-first: yes\n\
\n\
stub-zone:\n\
   name: lib.\n\
   stub-host: seed1.emercoin.com\n\
   stub-host: seed2.emercoin.com\n\
   stub-first: yes\n\
\n\
stub-zone:\n\
   name: bazar.\n\
   stub-host: seed1.emercoin.com\n\
   stub-host: seed2.emercoin.com\n\
   stub-first: yes\n\
\n\
stub-zone:\n\
   name: enum.\n\
   stub-host: seed1.emercoin.com\n\
   stub-host: seed2.emercoin.com\n\
   stub-first: yes\n\
\n\
forward-zone:\n\
   name: .\n\
   forward-tls-upstream: yes\n\
   forward-addr: 1.1.1.1@853  #cloudflare-dns.com\n\
   forward-addr: 1.0.0.1@853  #cloudflare-dns.com\n\
" | tee /opt/unbound/etc/unbound/forward-records.conf
EOF
}

write_awg_dockerfile() {
  local dir=/opt/amnezia/amnezia-awg2
  install -d -m 755 "$dir"
  cat >"$dir/Dockerfile" <<'EOF'
FROM amneziavpn/amneziawg-go:latest

LABEL maintainer="AmneziaVPN"

RUN apk add --no-cache bash curl dumb-init
RUN apk --update upgrade --no-cache

RUN mkdir -p /opt/amnezia
RUN echo -e "#!/bin/bash\ntail -f /dev/null" > /opt/amnezia/start.sh
RUN chmod a+x /opt/amnezia/start.sh

RUN echo -e " \n\
  fs.file-max = 51200 \n\
  \n\
  net.core.rmem_max = 67108864 \n\
  net.core.wmem_max = 67108864 \n\
  net.core.netdev_max_backlog = 250000 \n\
  net.core.somaxconn = 4096 \n\
  \n\
  net.ipv4.tcp_syncookies = 1 \n\
  net.ipv4.tcp_tw_reuse = 1 \n\
  net.ipv4.tcp_tw_recycle = 0 \n\
  net.ipv4.tcp_fin_timeout = 30 \n\
  net.ipv4.tcp_keepalive_time = 1200 \n\
  net.ipv4.ip_local_port_range = 10000 65000 \n\
  net.ipv4.tcp_max_syn_backlog = 8192 \n\
  net.ipv4.tcp_max_tw_buckets = 5000 \n\
  net.ipv4.tcp_fastopen = 3 \n\
  net.ipv4.tcp_mem = 25600 51200 102400 \n\
  net.ipv4.tcp_rmem = 4096 87380 67108864 \n\
  net.ipv4.tcp_wmem = 4096 65536 67108864 \n\
  net.ipv4.tcp_mtu_probing = 1 \n\
  net.ipv4.tcp_congestion_control = hybla \n\
  " | sed -e 's/^\s\+//g' | tee -a /etc/sysctl.conf && \
  mkdir -p /etc/security && \
  echo -e " \n\
  * soft nofile 51200 \n\
  * hard nofile 51200 \n\
  " | sed -e 's/^\s\+//g' | tee -a /etc/security/limits.conf

ENTRYPOINT [ "dumb-init", "/opt/amnezia/start.sh" ]
CMD [ "" ]
EOF
}

install_dns() {
  if container_exists amnezia-dns; then
    keep_or_start amnezia-dns
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: install amnezia-dns"
    return 0
  fi
  log "Installing AmneziaDNS container amnezia-dns"
  write_dns_dockerfile
  docker build --pull -t amnezia-dns /opt/amnezia/amnezia-dns >/dev/null
  docker run -d \
    --log-driver none \
    --restart always \
    --network amnezia-dns-net \
    --ip=172.29.172.254 \
    --name amnezia-dns \
    amnezia-dns >/dev/null
}

rand_jc() {
  echo $((4 + RANDOM % 3))
}

wg_key() {
  python3 - <<'PY'
import base64
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
priv = X25519PrivateKey.generate()
raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
print(base64.b64encode(raw).decode())
PY
}

configure_new_awg2() {
  local jc jmin jmax hp
  jc=$(rand_jc)
  jmin=10
  jmax=50
  hp=$(wg_key)
  docker exec -i amnezia-awg2 bash -s -- "$jc" "$jmin" "$jmax" "$hp" <<'EOF'
set -euo pipefail
JC="$1"
JMIN="$2"
JMAX="$3"
HP="$4"
mkdir -p /opt/amnezia/awg
cd /opt/amnezia/awg
if command -v awg >/dev/null 2>&1; then
  PRIV=$(awg genkey)
  PUB=$(printf '%s' "$PRIV" | awg pubkey)
  PSK=$(awg genpsk)
else
  echo "awg is missing in the container" >&2
  exit 1
fi
printf '%s\n' "$PRIV" > /opt/amnezia/awg/wireguard_server_private_key.key
printf '%s\n' "$PUB" > /opt/amnezia/awg/wireguard_server_public_key.key
printf '%s\n' "$PSK" > /opt/amnezia/awg/wireguard_psk.key
chmod 600 /opt/amnezia/awg/wireguard_server_private_key.key /opt/amnezia/awg/wireguard_psk.key
cat > /opt/amnezia/awg/awg0.conf <<CONF
[Interface]
PrivateKey = $PRIV
Address = 10.8.1.0/24
ListenPort = 55424
Jc = $JC
Jmin = $JMIN
Jmax = $JMAX
S1 = 12
S2 = 12
S3 = 12
S4 = 12
H1 = 1
H2 = 2
H3 = 3
H4 = 4
HeaderProtectionKey = $HP
RekeyAfterTime = 100-120
RekeyTimeout = 3-7
RejectAfterTime = 150-180
KeepaliveTimeout = 5-15
MaxHandshakeAttempts = 15-20
RandomTrailers = on
DisableCookies = on
CONF
printf '%s\n' '[]' > /opt/amnezia/awg/clientsTable
chmod 600 /opt/amnezia/awg/awg0.conf /opt/amnezia/awg/clientsTable
EOF
}

upload_awg2_start() {
  local tmp
  tmp=$(mktemp)
  cat >"$tmp" <<'EOF'
#!/bin/bash
echo "Container startup"
awg-quick down /opt/amnezia/awg/awg0.conf || true
if [ -f /opt/amnezia/awg/awg0.conf ]; then (awg-quick up /opt/amnezia/awg/awg0.conf); fi
iptables -A INPUT -i awg0 -j ACCEPT
iptables -A FORWARD -i awg0 -j ACCEPT
iptables -A OUTPUT -o awg0 -j ACCEPT
iptables -A FORWARD -i awg0 -o eth0 -s 10.8.1.0/24 -j ACCEPT
iptables -A FORWARD -i awg0 -o eth1 -s 10.8.1.0/24 -j ACCEPT
iptables -A FORWARD -m state --state ESTABLISHED,RELATED -j ACCEPT
iptables -t nat -A POSTROUTING -s 10.8.1.0/24 -o eth0 -j MASQUERADE
iptables -t nat -A POSTROUTING -s 10.8.1.0/24 -o eth1 -j MASQUERADE
tail -f /dev/null
EOF
  docker cp "$tmp" amnezia-awg2:/opt/amnezia/start.sh >/dev/null
  rm -f "$tmp"
  docker exec -d amnezia-awg2 sh -c "chmod a+x /opt/amnezia/start.sh && /opt/amnezia/start.sh" >/dev/null
}

install_awg2() {
  if container_exists amnezia-awg2; then
    keep_or_start amnezia-awg2
    connect_dns_net amnezia-awg2
    return 0
  fi
  if container_exists amnezia-awg; then
    log "amnezia-awg2 is missing; keeping existing amnezia-awg and not installing a second VPN container"
    keep_or_start amnezia-awg
    connect_dns_net amnezia-awg
    return 0
  fi
  if [[ $PLAN_ONLY -eq 1 ]]; then
    log "plan: install amnezia-awg2"
    return 0
  fi
  if command -v ss >/dev/null 2>&1 && ss -uln | grep -qE ':55424\b'; then
    die "UDP port 55424 is already in use; not creating amnezia-awg2"
  fi
  log "Installing AmneziaWG container amnezia-awg2"
  write_awg_dockerfile
  docker build --pull -t amnezia-awg2 /opt/amnezia/amnezia-awg2 >/dev/null
  docker run -d \
    --log-driver none \
    --restart always \
    --privileged \
    --cap-add=NET_ADMIN \
    --cap-add=SYS_MODULE \
    -p 55424:55424/udp \
    -v /lib/modules:/lib/modules \
    --sysctl="net.ipv4.conf.all.src_valid_mark=1" \
    --name amnezia-awg2 \
    amnezia-awg2 >/dev/null
  docker network connect amnezia-dns-net amnezia-awg2 >/dev/null 2>&1 || true
  configure_new_awg2
  upload_awg2_start
}

keep_legacy_awg() {
  if container_exists amnezia-awg; then
    keep_or_start amnezia-awg
    connect_dns_net amnezia-awg
  fi
}

# After AmneziaDNS is present, turn the DoT/DoH lock on once.
# If the operator already switched it off in the panel, leave it off.
enable_dns_transport_lock_default() {
  if [[ $PLAN_ONLY -eq 1 ]]; then
    return 0
  fi
  container_exists amnezia-dns || return 0
  local cfg_dir="${AWG_WEBUI_CFG_DIR:-/etc/awg-uplink-webui}"
  local decision
  decision=$(
    AWG_WEBUI_CFG_DIR="$cfg_dir" python3 - <<'PY'
import json
import os
from pathlib import Path

cfg_dir = Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))
path = cfg_dir / "dns.json"

def coerce(val, default=False):
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(int(val))
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
    return default

raw = {}
if path.exists():
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        print("skip")
        raise SystemExit(0)
    if not isinstance(loaded, dict):
        print("skip")
        raise SystemExit(0)
    raw = loaded

manual = coerce(raw.get("dns_transport_lock_manual"), False)
enabled = coerce(raw.get("dns_transport_lock_enabled"), False)
defaulted = coerce(raw.get("dns_transport_lock_defaulted"), False)

if manual and not enabled:
    raw["dns_transport_lock_enabled"] = False
    raw["dns_transport_lock_defaulted"] = True
    action = "keep-off"
elif enabled:
    raw["dns_transport_lock_enabled"] = True
    raw["dns_transport_lock_defaulted"] = True
    action = "keep-on"
elif defaulted:
    # Default was already applied. A later off switch stays off even if the
    # manual flag was lost by an older writer.
    raw["dns_transport_lock_enabled"] = False
    action = "keep-off"
else:
    raw["dns_transport_lock_enabled"] = True
    raw["dns_transport_lock_defaulted"] = True
    action = "enable"

cfg_dir.mkdir(parents=True, exist_ok=True)
tmp = path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
tmp.chmod(0o600)
tmp.replace(path)
print(action)
PY
  ) || {
    log "warning: не удалось записать настройку блокировки DNS-транспорта"
    return 0
  }
  case "$decision" in
    keep-off)
      log "DNS transport lock stays off (operator choice)"
      ;;
    keep-on)
      log "DNS transport lock already enabled"
      ;;
    enable)
      log "Enabling DNS transport lock after AmneziaDNS"
      ;;
    *)
      log "warning: DNS transport lock default skipped"
      return 0
      ;;
  esac
  if command -v systemctl >/dev/null 2>&1; then
    systemctl enable awg-uplink-dns-transport-lock.service >/dev/null 2>&1 || true
    systemctl restart awg-uplink-dns-transport-lock.service >/dev/null 2>&1 \
      || log "warning: не удалось применить блокировку DNS-транспорта"
  fi
}

need_root
ensure_docker
if [[ $PLAN_ONLY -eq 1 ]] && ! command -v docker >/dev/null 2>&1; then
  log "plan: install docker, amnezia-dns, and amnezia-awg2"
  exit 0
fi
if docker info >/dev/null 2>&1; then
  sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
  ensure_network
  install_dns
  enable_dns_transport_lock_default
  keep_legacy_awg
  install_awg2
  log "Amnezia install/reuse finished"
else
  log "plan: docker daemon is not available"
fi
