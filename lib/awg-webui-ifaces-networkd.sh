#!/bin/bash
# networkd-dispatcher: re-apply AWG policy routing after systemd-networkd
# reconfigures links. netplan apply drops ip rules that are not in netplan,
# and awg-webui-ifaces.service is a RemainAfterExit oneshot, so it does not
# run again unless something restarts it.
set -euo pipefail

if [[ -n "${STATE:-}" && "${STATE}" != "routable" ]]; then
  exit 0
fi

SCRIPT=/usr/local/sbin/awg-webui-iface-routing-apply.sh
ENV_FILE=${AWG_WEBUI_IFACE_ENV:-/etc/awg-uplink-webui/interfaces.env}
[[ -x "$SCRIPT" && -f "$ENV_FILE" ]] || exit 0

# netplan apply marks each NIC routable separately; wait so the second
# address is present before policy routing is rebuilt.
# The apply script serializes concurrent routable events.
sleep 1
"$SCRIPT" apply
