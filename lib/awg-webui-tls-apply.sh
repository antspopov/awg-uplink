#!/usr/bin/env bash
# Apply the panel HTTPS certificate and nginx reverse proxy.
# Modes: self-signed (placeholder SNI) or letsencrypt (existing certbot webroot flow).
set -euo pipefail

CFG_DIR=${AWG_WEBUI_CFG_DIR:-/etc/awg-uplink-webui}
SELF_SIGNED_CERT_DIR="/etc/ssl/awg-uplink-webui"
NGINX_SITE_PATH="/etc/nginx/sites-available/awg-uplink-webui.conf"
NGINX_SITE_LINK="/etc/nginx/sites-enabled/awg-uplink-webui.conf"
WEBUI_DOMAIN=""
TLS_MODE="self-signed"
WEBUI_MASK_PORT="${AWG_UI_MASK_PORT:-5000}"
WEBUI_NTFY_PORT="${AWG_UI_NTFY_PORT:-5001}"
WEBUI_KEEP_PORT=""

log() { echo "[awg-webui-tls-apply] $*"; }
die() { echo "[awg-webui-tls-apply] ERROR: $*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: awg-webui-tls-apply.sh --domain NAME --mode self-signed|letsencrypt [--mask-port N] [--ntfy-port N] [--keep-port N]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) WEBUI_DOMAIN=${2:-}; shift 2 ;;
    --mode) TLS_MODE=${2:-}; shift 2 ;;
    --mask-port) WEBUI_MASK_PORT=${2:-}; shift 2 ;;
    --ntfy-port) WEBUI_NTFY_PORT=${2:-}; shift 2 ;;
    --keep-port) WEBUI_KEEP_PORT=${2:-}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

TLS_MODE=$(printf '%s' "$TLS_MODE" | tr '[:upper:]' '[:lower:]')
WEBUI_DOMAIN=${WEBUI_DOMAIN// /}
[[ -n "$WEBUI_DOMAIN" ]] || die "domain is required"
[[ "$TLS_MODE" == "self-signed" || "$TLS_MODE" == "letsencrypt" || "$TLS_MODE" == "le" ]] || die "mode must be self-signed or letsencrypt"
[[ "$TLS_MODE" == "le" ]] && TLS_MODE="letsencrypt"
[[ "$WEBUI_MASK_PORT" =~ ^[0-9]+$ ]] || die "invalid mask port"
[[ "$WEBUI_NTFY_PORT" =~ ^[0-9]+$ ]] || die "invalid ntfy port"
if [[ -n "$WEBUI_KEEP_PORT" ]]; then
  [[ "$WEBUI_KEEP_PORT" =~ ^[0-9]+$ ]] || die "invalid keep port"
fi
[[ ${EUID:-0} -eq 0 ]] || die "run as root"

panel_https_redirect() {
  if [[ "$WEBUI_MASK_PORT" == "443" ]]; then
    printf '%s' 'https://$host$request_uri'
  else
    printf '%s' "https://\$host:${WEBUI_MASK_PORT}\$request_uri"
  fi
}

write_nginx_config() {
  local cert_path=$1
  local key_path=$2
  local redirect
  redirect=$(panel_https_redirect)
  install -d -m 755 /var/www/certbot
  cat >"$NGINX_SITE_PATH" <<EOF
map \$http_upgrade \$connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    listen [::]:80;
    server_name $WEBUI_DOMAIN;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 ${redirect};
    }
}

server {
    listen ${WEBUI_MASK_PORT} ssl;
    listen [::]:${WEBUI_MASK_PORT} ssl;
    server_name $WEBUI_DOMAIN;

    ssl_certificate $cert_path;
    ssl_certificate_key $key_path;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_connect_timeout 300s;
        proxy_send_timeout 300s;
        proxy_read_timeout 300s;
        send_timeout 300s;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
EOF
  if [[ -n "$WEBUI_KEEP_PORT" && "$WEBUI_KEEP_PORT" != "$WEBUI_MASK_PORT" ]]; then
    cat >>"$NGINX_SITE_PATH" <<EOF

server {
    listen ${WEBUI_KEEP_PORT} ssl;
    listen [::]:${WEBUI_KEEP_PORT} ssl;
    server_name $WEBUI_DOMAIN;

    ssl_certificate $cert_path;
    ssl_certificate_key $key_path;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_connect_timeout 300s;
        proxy_send_timeout 300s;
        proxy_read_timeout 300s;
        send_timeout 300s;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
EOF
  fi
  cat >>"$NGINX_SITE_PATH" <<EOF

server {
    listen ${WEBUI_NTFY_PORT} ssl;
    listen [::]:${WEBUI_NTFY_PORT} ssl;
    server_name $WEBUI_DOMAIN;

    ssl_certificate $cert_path;
    ssl_certificate_key $key_path;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    location / {
        proxy_pass http://127.0.0.1:8093/;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_redirect off;
        proxy_set_header Host \$http_host;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$connection_upgrade;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_connect_timeout 3m;
        proxy_send_timeout 3m;
        proxy_read_timeout 3m;
        client_max_body_size 0;
    }
}
EOF
  ln -sf "$NGINX_SITE_PATH" "$NGINX_SITE_LINK"
  rm -f /etc/nginx/sites-enabled/default
}

cert_is_reusable() {
  local cert_path=$1
  local host=$2
  [[ -f "$cert_path" ]] || return 1
  openssl x509 -in "$cert_path" -noout -checkend 0 >/dev/null 2>&1 || return 1
  openssl x509 -in "$cert_path" -noout -checkend $((30 * 24 * 3600)) >/dev/null 2>&1 || return 1
  openssl x509 -in "$cert_path" -noout -checkhost "$host" >/dev/null 2>&1 || return 1
  return 0
}

setup_self_signed_cert() {
  local cert_path="$SELF_SIGNED_CERT_DIR/fullchain.pem"
  local key_path="$SELF_SIGNED_CERT_DIR/privkey.pem"
  install -d -m 700 "$SELF_SIGNED_CERT_DIR"
  if [[ -f "$key_path" ]] && cert_is_reusable "$cert_path" "$WEBUI_DOMAIN"; then
    log "Keeping existing self-signed certificate for $WEBUI_DOMAIN"
    write_nginx_config "$cert_path" "$key_path"
    return
  fi
  log "Generating self-signed certificate for $WEBUI_DOMAIN..."
  openssl req -x509 -nodes -newkey rsa:2048 \
    -keyout "$key_path" \
    -out "$cert_path" \
    -days 825 \
    -subj "/CN=$WEBUI_DOMAIN" >/dev/null 2>&1
  chmod 600 "$key_path"
  chmod 644 "$cert_path"
  write_nginx_config "$cert_path" "$key_path"
}

setup_letsencrypt_cert() {
  local cert_path="/etc/letsencrypt/live/$WEBUI_DOMAIN/fullchain.pem"
  local key_path="/etc/letsencrypt/live/$WEBUI_DOMAIN/privkey.pem"
  if [[ -f "$key_path" ]] && cert_is_reusable "$cert_path" "$WEBUI_DOMAIN"; then
    log "Keeping existing Let's Encrypt certificate for $WEBUI_DOMAIN"
    write_nginx_config "$cert_path" "$key_path"
    return
  fi
  install -d -m 755 /var/www/certbot

  cat >"$NGINX_SITE_PATH" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $WEBUI_DOMAIN;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 200 "ACME challenge endpoint ready\n";
        add_header Content-Type text/plain;
    }
}
EOF
  ln -sf "$NGINX_SITE_PATH" "$NGINX_SITE_LINK"
  rm -f /etc/nginx/sites-enabled/default

  nginx -t >/dev/null
  systemctl restart nginx

  log "Requesting Let's Encrypt certificate for $WEBUI_DOMAIN..."
  certbot certonly --webroot -w /var/www/certbot -d "$WEBUI_DOMAIN" \
    --non-interactive --agree-tos --register-unsafely-without-email --keep-until-expiring

  [[ -f "$cert_path" && -f "$key_path" ]] || die "Let's Encrypt certificate files not found after certbot run"
  systemctl enable certbot.timer >/dev/null 2>&1 || true
  systemctl start certbot.timer >/dev/null 2>&1 || true
  write_nginx_config "$cert_path" "$key_path"
}

systemctl enable nginx >/dev/null 2>&1 || true
if [[ "$TLS_MODE" == "letsencrypt" ]]; then
  setup_letsencrypt_cert
else
  setup_self_signed_cert
fi
nginx -t >/dev/null || die "nginx configuration test failed"
systemctl restart nginx
log "nginx HTTPS ready ($TLS_MODE, $WEBUI_DOMAIN)"
