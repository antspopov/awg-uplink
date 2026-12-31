#!/usr/bin/env python3
"""Per-user outbound routing for inbound AmneziaVPN clients (/32 on the WG subnet).

Stores route choice in amnezia-client-routes.json, applies ip rules and SNAT,
and feeds per-source TPROXY policy to awg-uplink-mihomo-apply.py.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROUTE_COMMON = "common"
ROUTE_EGRESS = "egress"
ROUTE_TUNNEL = "tunnel"
ROUTE_GEO = "geo"
VALID_ROUTES = frozenset({ROUTE_COMMON, ROUTE_EGRESS, ROUTE_TUNNEL, ROUTE_GEO})

ROUTE_UI_LABELS: dict[str, str] = {
    ROUTE_COMMON: "Как на шлюзе",
    ROUTE_EGRESS: "Через egress",
    ROUTE_TUNNEL: "Через туннель",
    ROUTE_GEO: "Геомаршрутизация",
}

# Per-client ip rules must run before docker bridge «from <CIDR>» (DOCKER_SRC_PRIO_START).
CLIENT_RULE_PRIO_FLOOR = 63
DOCKER_SRC_PRIO_DEFAULT = 73
EGRESS_NAT_COMMENT = "awg-amnezia-client-egress-snat"
INGRESS_NAT_COMMENT = "awg-amnezia-client-ingress-snat"
TUNNEL_NAT_COMMENT = "awg-amnezia-client-tunnel-snat"
COMMON_WG_EGRESS_NAT_COMMENT = "awg-amnezia-client-common-wg-egress-snat"
COMMON_WG_INGRESS_NAT_COMMENT = "awg-amnezia-client-common-wg-ingress-snat"
COMMON_WG_TUNNEL_NAT_COMMENT = "awg-amnezia-client-common-wg-tunnel-snat"
LOCAL_DNAT_COMMENT = "awg-amnezia-client-local-dnat"
CONTAINER_MASQUERADE_OIFS = ("eth0", "eth1")
IFACE_APPLY_STATE = Path("/run/awg-webui-ifaces.state")
DEFAULT_WG_SUBNET = "10.8.1.0/24"
AMNEZIA_NET = "amnezia-dns-net"
AMNEZIA_BRIDGE = "amn0"
AMNEZIA_VPN_CONTAINERS = ("amnezia-awg2", "amnezia-awg")
STATE_FILE = Path("/run/awg-amnezia-client-routing.state")
POLICY_SNAPSHOT = Path("/run/awg-amnezia-client-routing.policy.json")

_IPV4_HOST_RE = re.compile(
    r"^(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
    r"(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}$"
)


def cfg_dir() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))


def routes_path() -> Path:
    return cfg_dir() / "amnezia-client-routes.json"


def iface_env_path() -> Path:
    return Path(os.environ.get("AWG_WEBUI_IFACE_ENV", str(cfg_dir() / "interfaces.env")))


def user_key(container: str, client_id: str) -> str:
    return f"{container.strip()}:{client_id.strip()}"


def normalize_route(raw: str | None) -> str:
    mode = str(raw or ROUTE_COMMON).strip().lower()
    if mode in ("georouting", "geo"):
        return ROUTE_GEO
    if mode not in VALID_ROUTES:
        return ROUTE_COMMON
    return mode


def load_routes_doc() -> dict:
    path = routes_path()
    if not path.exists():
        return {"version": 1, "routes": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "routes": {}}
    if not isinstance(data, dict):
        return {"version": 1, "routes": {}}
    routes = data.get("routes")
    if not isinstance(routes, dict):
        data["routes"] = {}
    return data


def save_routes_doc(doc: dict) -> None:
    path = routes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="amnezia-client-routes-", suffix=".json", dir=str(path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def route_for_user(container: str, client_id: str) -> str:
    doc = load_routes_doc()
    entry = doc.get("routes", {}).get(user_key(container, client_id))
    if isinstance(entry, dict):
        return normalize_route(entry.get("route"))
    return ROUTE_COMMON


def set_user_route(container: str, client_id: str, route: str, address: str = "") -> dict:
    route = normalize_route(route)
    doc = load_routes_doc()
    routes = doc.setdefault("routes", {})
    key = user_key(container, client_id)
    host = ""
    if route == ROUTE_COMMON:
        routes.pop(key, None)
    else:
        host = normalize_client_host(address)
        routes[key] = {"route": route, "address": host}
    save_routes_doc(doc)
    return {"ok": True, "container": container, "id": client_id, "route": route, "address": host}


def delete_user_route(container: str, client_id: str) -> None:
    doc = load_routes_doc()
    routes = doc.get("routes", {})
    if not isinstance(routes, dict):
        return
    routes.pop(user_key(container, client_id), None)
    save_routes_doc(doc)


def sync_addresses_from_status(status: dict) -> None:
    """Refresh stored /32 addresses from a status payload (no route changes)."""
    if not isinstance(status, dict):
        return
    doc = load_routes_doc()
    routes = doc.get("routes")
    if not isinstance(routes, dict) or not routes:
        return
    touched = False
    by_id: dict[str, str] = {}
    for block in status.get("containers") or []:
        if not isinstance(block, dict):
            continue
        container = str(block.get("name") or "").strip()
        for user in block.get("users") or []:
            if not isinstance(user, dict):
                continue
            cid = str(user.get("id") or "").strip()
            host = normalize_client_host(str(user.get("address") or ""))
            if container and cid and host:
                by_id[user_key(container, cid)] = host
    for key, entry in list(routes.items()):
        if not isinstance(entry, dict):
            continue
        host = by_id.get(key)
        if host and entry.get("address") != host:
            entry["address"] = host
            touched = True
    if touched:
        save_routes_doc(doc)


def enrich_users_with_routes(status: dict) -> dict:
    if not isinstance(status, dict):
        return status
    for block in status.get("containers") or []:
        if not isinstance(block, dict):
            continue
        container = str(block.get("name") or "").strip()
        users = block.get("users")
        if not isinstance(users, list):
            continue
        for user in users:
            if not isinstance(user, dict):
                continue
            cid = str(user.get("id") or "").strip()
            user["route"] = route_for_user(container, cid)
            user["route_label"] = ROUTE_UI_LABELS.get(user["route"], user["route"])
    return status


def normalize_client_host(address: str) -> str:
    text = (address or "").strip().split("/", 1)[0].strip()
    if not _IPV4_HOST_RE.match(text):
        return ""
    return text


def load_iface_apply_state() -> dict[str, str]:
    """Values written by awg-webui-iface-routing-apply.sh save_state (after apply)."""
    if not IFACE_APPLY_STATE.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in IFACE_APPLY_STATE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key.strip()] = val.strip().strip("'\"")
    return out


def docker_src_prio_start(env: dict[str, str], iface_state: dict[str, str] | None = None) -> int:
    iface_state = iface_state if iface_state is not None else load_iface_apply_state()
    for src in (iface_state, env):
        raw = str(src.get("DOCKER_SRC_PRIO_START") or "").strip()
        if raw.isdigit():
            return int(raw)
    return DOCKER_SRC_PRIO_DEFAULT


def plan_client_rule_priorities(docker_prio_start: int, count: int) -> list[int]:
    """Descending priorities strictly below docker bridge CIDR rules."""
    if count <= 0:
        return []
    base = max(docker_prio_start - 1, CLIENT_RULE_PRIO_FLOOR + 1)
    prios: list[int] = []
    for idx in range(count):
        prio = base - idx
        if prio < CLIENT_RULE_PRIO_FLOOR:
            break
        prios.append(prio)
    if len(prios) < count:
        raise ValueError("too many per-client ip rules for priority range")
    return prios


def first_ipv4_on_dev(dev: str) -> str:
    proc = run(["ip", "-4", "-o", "addr", "show", "dev", dev], check=False)
    for line in (proc.stdout or "").splitlines():
        for part in line.split():
            if "/" in part and _IPV4_HOST_RE.match(part.split("/")[0]):
                return part.split("/")[0]
    return ""


def plan_snat_targets(
    policy: RoutingPolicy,
    env: dict[str, str],
    *,
    tunnel_src: str,
    tunnel_iface: str,
) -> list[tuple[str, str, str, str]]:
    """Return (host, snat_ip, oif, kind) where kind is eg|ing|tun."""
    oif = env.get("EGRESS_DEV", "")
    egress_ip = env.get("EGRESS_IP", "")
    ingress_ip = env.get("INGRESS_IP", "")
    ingress_enabled = env.get("INGRESS_ENABLED", "0") == "1" and ingress_ip and ingress_ip != egress_ip
    ingress_dev = env.get("INGRESS_DEV", oif)
    out: list[tuple[str, str, str, str]] = []
    egress_set = set(policy.egress_rule_hosts)
    tunnel_set = set(policy.tunnel_rule_hosts)
    for host in policy.egress_rule_hosts:
        if egress_ip and oif:
            out.append((host, egress_ip, oif, "eg"))
        if ingress_enabled and ingress_dev:
            out.append((host, ingress_ip, ingress_dev, "ing"))
    for host in policy.tunnel_rule_hosts:
        if host in egress_set:
            continue
        if tunnel_src and tunnel_iface:
            out.append((host, tunnel_src, tunnel_iface, "tun"))
        if ingress_enabled and ingress_dev:
            out.append((host, ingress_ip, ingress_dev, "ing"))
    return out


def nat_comment_for_kind(kind: str) -> str:
    if kind == "ing":
        return INGRESS_NAT_COMMENT
    if kind == "tun":
        return TUNNEL_NAT_COMMENT
    return EGRESS_NAT_COMMENT


def read_env(path: Path | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    path = path or iface_env_path()
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key.strip()] = val.strip().strip("'\"")
    return out


def global_route_mode(env: dict[str, str], iface_json: dict | None = None) -> str:
    iface_json = iface_json or {}
    mode = str(iface_json.get("route_mode") or env.get("ROUTE_MODE") or "egress").strip().lower()
    if mode == "georouting":
        return ROUTE_GEO
    if mode not in (ROUTE_EGRESS, ROUTE_TUNNEL):
        return ROUTE_EGRESS
    return mode


def effective_common_kernel_mode(env: dict[str, str], global_mode: str) -> str:
    """Kernel path for «Как на шлюзе»: mirrors docker bridge under georouting (ROUTE_MODE in env)."""
    if global_mode == ROUTE_GEO:
        base = str(env.get("ROUTE_MODE") or "egress").strip().lower()
        return ROUTE_TUNNEL if base == "tunnel" else ROUTE_EGRESS
    if global_mode == ROUTE_TUNNEL:
        return ROUTE_TUNNEL
    return ROUTE_EGRESS


def tunnel_iface_is_up(iface: str) -> bool:
    proc = run(["ip", "link", "show", "dev", iface], check=False)
    return proc.returncode == 0 and "UP" in (proc.stdout or "")


def common_wg_tunnel_snat_needed(
    global_mode: str,
    kernel_mode: str,
    tunnel_iface: str,
    tunnel_src: str,
    *,
    tunnel_up: bool | None = None,
) -> bool:
    """Tunnel-iface SNAT for WG subnet: always in tunnel kernel mode; under geo whenever tunnel is up."""
    if not tunnel_src or not tunnel_iface:
        return False
    if kernel_mode == ROUTE_TUNNEL:
        return True
    if global_mode == ROUTE_GEO:
        up = tunnel_up if tunnel_up is not None else tunnel_iface_is_up(tunnel_iface)
        return up
    return False


@dataclass(frozen=True)
class ClientOverride:
    container: str
    client_id: str
    host: str
    route: str


def collect_overrides(doc: dict | None = None) -> list[ClientOverride]:
    doc = doc or load_routes_doc()
    routes = doc.get("routes")
    if not isinstance(routes, dict):
        return []
    out: list[ClientOverride] = []
    for key, entry in routes.items():
        if not isinstance(entry, dict):
            continue
        route = normalize_route(entry.get("route"))
        if route == ROUTE_COMMON:
            continue
        host = normalize_client_host(str(entry.get("address") or ""))
        if not host:
            continue
        if ":" not in key:
            continue
        container, client_id = key.split(":", 1)
        if not container or not client_id:
            continue
        out.append(ClientOverride(container.strip(), client_id.strip(), host, route))
    out.sort(key=lambda item: (item.host, item.container, item.client_id))
    return out


@dataclass(frozen=True)
class RoutingPolicy:
    global_mode: str
    overrides: list[ClientOverride]
    bypass_tproxy_hosts: tuple[str, ...]
    force_tproxy_hosts: tuple[str, ...]
    egress_rule_hosts: tuple[str, ...]
    tunnel_rule_hosts: tuple[str, ...]

    def any_geo(self) -> bool:
        if self.global_mode == ROUTE_GEO:
            return True
        return any(item.route == ROUTE_GEO for item in self.overrides)

    def mihomo_needed(self) -> bool:
        return self.any_geo()


def build_routing_policy(
    overrides: list[ClientOverride],
    global_mode: str,
) -> RoutingPolicy:
    bypass: list[str] = []
    force: list[str] = []
    egress_rules: list[str] = []
    tunnel_rules: list[str] = []
    for item in overrides:
        if item.route == ROUTE_EGRESS:
            if global_mode == ROUTE_GEO:
                bypass.append(item.host)
            egress_rules.append(item.host)
        elif item.route == ROUTE_TUNNEL:
            if global_mode == ROUTE_GEO:
                bypass.append(item.host)
            tunnel_rules.append(item.host)
        elif item.route == ROUTE_GEO:
            if global_mode != ROUTE_GEO:
                force.append(item.host)
    return RoutingPolicy(
        global_mode=global_mode,
        overrides=overrides,
        bypass_tproxy_hosts=tuple(sorted(set(bypass))),
        force_tproxy_hosts=tuple(sorted(set(force))),
        egress_rule_hosts=tuple(sorted(set(egress_rules))),
        tunnel_rule_hosts=tuple(sorted(set(tunnel_rules))),
    )


def write_policy_snapshot(policy: RoutingPolicy) -> None:
    payload = {
        "global_mode": policy.global_mode,
        "bypass_tproxy_hosts": list(policy.bypass_tproxy_hosts),
        "force_tproxy_hosts": list(policy.force_tproxy_hosts),
        "egress_rule_hosts": list(policy.egress_rule_hosts),
        "tunnel_rule_hosts": list(policy.tunnel_rule_hosts),
        "mihomo_needed": policy.mihomo_needed(),
    }
    POLICY_SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="amnezia-client-policy-", suffix=".json", dir=str(POLICY_SNAPSHOT.parent))
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, POLICY_SNAPSHOT)
    finally:
        tmp_path.unlink(missing_ok=True)


def load_policy_snapshot() -> dict:
    if not POLICY_SNAPSHOT.is_file():
        return {}
    try:
        data = json.loads(POLICY_SNAPSHOT.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def run(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def _table_default_egress(env: dict[str, str], table: str) -> None:
    dev = env.get("EGRESS_DEV", "")
    ip = env.get("EGRESS_IP", "")
    gw = env.get("EGRESS_GW", "")
    if not dev or not ip:
        return
    if gw:
        run(["ip", "-4", "route", "replace", "default", "via", gw, "dev", dev, "src", ip, "table", table], check=False)
    else:
        run(["ip", "-4", "route", "replace", "default", "dev", dev, "src", ip, "table", table], check=False)


def _table_default_tunnel(env: dict[str, str], table: str) -> bool:
    iface = env.get("TUNNEL_IFACE", "awg-uplink")
    if not tunnel_iface_is_up(iface):
        return False
    src_proc = run(["ip", "-4", "-o", "addr", "show", "dev", iface], check=False)
    src = ""
    for line in (src_proc.stdout or "").splitlines():
        parts = line.split()
        for part in parts:
            if "/" in part and _IPV4_HOST_RE.match(part.split("/")[0]):
                src = part.split("/")[0]
                break
        if src:
            break
    if src:
        run(
            ["ip", "-4", "route", "replace", "default", "dev", iface, "src", src, "table", table],
            check=False,
        )
    else:
        run(["ip", "-4", "route", "replace", "default", "dev", iface, "table", table], check=False)
    return True


def teardown_saved(state_path: Path = STATE_FILE) -> None:
    if not state_path.is_file():
        return
    data: dict[str, str] = {}
    for raw in state_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or "=" not in line:
            continue
        key, val = line.split("=", 1)
        data[key.strip()] = val.strip().strip("'\"")
    teardown_client_override_kernel(
        ip_rules=[item for item in (data.get("IP_RULES") or "").split() if item],
        snat_rules=[item for item in (data.get("SNAT_RULES") or "").split() if item],
        common_wg_snat=str(data.get("COMMON_WG_SNAT") or ""),
        common_ip_rule=str(data.get("COMMON_WG_IP_RULE") or "").strip(),
        wg_route=str(data.get("WG_SUBNET_ROUTE") or ""),
        policy_table_routes=[item for item in (data.get("POLICY_TABLE_ROUTES") or "").split() if item],
        local_dnat_rules=[item for item in (data.get("LOCAL_DNAT_RULES") or "").split() if item],
    )
    wg_for_masq = str(data.get("WG_SUBNET_FOR_MASQ") or DEFAULT_WG_SUBNET).strip()
    for container in [c for c in str(data.get("MASQUERADE_CONTAINERS") or "").split() if c]:
        restore_container_wg_masquerade(container, wg_for_masq)
    state_path.unlink(missing_ok=True)


def wg_subnet_from_env(env: dict[str, str]) -> str:
    raw = str(env.get("AMNEZIA_WG_SUBNET") or DEFAULT_WG_SUBNET).strip()
    try:
        return str(ipaddress.ip_network(raw, strict=False))
    except ValueError:
        return DEFAULT_WG_SUBNET


def container_network_inspect_template(network: str = AMNEZIA_NET) -> str:
    """Go template for docker inspect -f. Must keep {{ }}; an f-string would collapse them."""
    net = str(network or AMNEZIA_NET).strip() or AMNEZIA_NET
    return '{{(index .NetworkSettings.Networks "' + net + '").IPAddress}}'


def collapsed_inspect_template_from_fstring(network: str = AMNEZIA_NET) -> str:
    """The broken form produced by an f-string: single braces, so inspect prints this text."""
    net = str(network or AMNEZIA_NET).strip() or AMNEZIA_NET
    return f'{{(index .NetworkSettings.Networks "{net}").IPAddress}}'


def running_amnezia_vpn_containers() -> set[str]:
    """VPN containers that can carry «Как на шлюзе» clients after a fresh install."""
    if not shutil.which("docker"):
        return set()
    found: set[str] = set()
    for name in AMNEZIA_VPN_CONTAINERS:
        proc = run(["docker", "inspect", "-f", "{{.State.Running}}", name], check=False)
        if proc.returncode == 0 and (proc.stdout or "").strip().lower() == "true":
            found.add(name)
    return found


def container_ipv4_on_network(container: str, network: str = AMNEZIA_NET) -> str:
    if not shutil.which("docker"):
        return ""
    tmpl = container_network_inspect_template(network)
    proc = run(["docker", "inspect", "-f", tmpl, container], check=False)
    if proc.returncode != 0:
        return ""
    return normalize_client_host((proc.stdout or "").strip())


def container_masquerade_delete_argv(wg_subnet: str, oif: str) -> list[str]:
    """Argv for: iptables -t nat -D POSTROUTING -s <wg_subnet> -o <oif> -j MASQUERADE (start.sh form)."""
    return [
        "iptables",
        "-t",
        "nat",
        "-D",
        "POSTROUTING",
        "-s",
        wg_subnet,
        "-o",
        oif,
        "-j",
        "MASQUERADE",
    ]


def container_masquerade_add_argv(wg_subnet: str, oif: str) -> list[str]:
    return [
        "iptables",
        "-t",
        "nat",
        "-A",
        "POSTROUTING",
        "-s",
        wg_subnet,
        "-o",
        oif,
        "-j",
        "MASQUERADE",
    ]


def restore_container_wg_masquerade(container: str, wg_subnet: str) -> None:
    if not shutil.which("docker"):
        return
    if run(["docker", "inspect", "-f", "{{.Id}}", container], check=False).returncode != 0:
        return
    for oif in CONTAINER_MASQUERADE_OIFS:
        check_argv = container_masquerade_add_argv(wg_subnet, oif)
        check_argv[3] = "-C"
        if run(["docker", "exec", container, *check_argv], check=False).returncode == 0:
            continue
        run(
            ["docker", "exec", container, *container_masquerade_add_argv(wg_subnet, oif)],
            check=False,
        )


def strip_container_wg_masquerade(container: str, wg_subnet: str) -> None:
    """Host policy keys off WG client /32; container start.sh MASQUERADE hides that source."""
    if not shutil.which("docker"):
        return
    if run(["docker", "inspect", "-f", "{{.Id}}", container], check=False).returncode != 0:
        return
    for oif in CONTAINER_MASQUERADE_OIFS:
        while True:
            proc = run(
                ["docker", "exec", container, *container_masquerade_delete_argv(wg_subnet, oif)],
                check=False,
            )
            if proc.returncode != 0:
                break


def plan_common_wg_egress_snat(env: dict[str, str], wg_subnet: str) -> dict[str, str] | None:
    """Host SNAT for «Как на шлюзе» users after container MASQUERADE is removed."""
    eip = str(env.get("EGRESS_IP") or "").strip()
    oif = str(env.get("EGRESS_DEV") or "").strip()
    if not eip or not oif or not wg_subnet:
        return None
    return {"subnet": wg_subnet, "egress_ip": eip, "oif": oif}


def _iptables_common_wg_egress_snat(wg_subnet: str, eip: str, oif: str) -> None:
    check = run(
        [
            "iptables",
            "-t",
            "nat",
            "-C",
            "POSTROUTING",
            "-s",
            wg_subnet,
            "!",
            "-d",
            wg_subnet,
            "-o",
            oif,
            "-j",
            "SNAT",
            "--to-source",
            eip,
            "-m",
            "comment",
            "--comment",
            COMMON_WG_EGRESS_NAT_COMMENT,
        ],
        check=False,
    )
    if check.returncode != 0:
        run(
            [
                "iptables",
                "-t",
                "nat",
                "-A",
                "POSTROUTING",
                "-s",
                wg_subnet,
                "!",
                "-d",
                wg_subnet,
                "-o",
                oif,
                "-j",
                "SNAT",
                "--to-source",
                eip,
                "-m",
                "comment",
                "--comment",
                COMMON_WG_EGRESS_NAT_COMMENT,
            ],
            check=False,
        )


def _iptables_common_wg_ingress_snat(wg_subnet: str, ing: str, oif: str) -> None:
    check = run(
        [
            "iptables",
            "-t",
            "nat",
            "-C",
            "POSTROUTING",
            "-m",
            "conntrack",
            "--ctorigdst",
            f"{ing}/32",
            "-s",
            wg_subnet,
            "!",
            "-d",
            wg_subnet,
            "-o",
            oif,
            "-j",
            "SNAT",
            "--to-source",
            ing,
            "-m",
            "comment",
            "--comment",
            COMMON_WG_INGRESS_NAT_COMMENT,
        ],
        check=False,
    )
    if check.returncode != 0:
        run(
            [
                "iptables",
                "-t",
                "nat",
                "-A",
                "POSTROUTING",
                "-m",
                "conntrack",
                "--ctorigdst",
                f"{ing}/32",
                "-s",
                wg_subnet,
                "!",
                "-d",
                wg_subnet,
                "-o",
                oif,
                "-j",
                "SNAT",
                "--to-source",
                ing,
                "-m",
                "comment",
                "--comment",
                COMMON_WG_INGRESS_NAT_COMMENT,
            ],
            check=False,
        )


def plan_common_wg_ip_rule(
    env: dict[str, str],
    wg_subnet: str,
    kernel_mode: str,
    dock_prio: int,
) -> dict[str, str] | None:
    if kernel_mode != ROUTE_TUNNEL:
        return None
    policy_tab = str(env.get("TUN_TABLE") or "203").strip() or "203"
    return {"subnet": wg_subnet, "prio": str(dock_prio), "table": policy_tab}


def _iptables_common_wg_tunnel_snat(wg_subnet: str, tun_src: str, tunnel_iface: str) -> None:
    check = run(
        [
            "iptables",
            "-t",
            "nat",
            "-C",
            "POSTROUTING",
            "-s",
            wg_subnet,
            "!",
            "-d",
            wg_subnet,
            "-o",
            tunnel_iface,
            "-j",
            "SNAT",
            "--to-source",
            tun_src,
            "-m",
            "comment",
            "--comment",
            COMMON_WG_TUNNEL_NAT_COMMENT,
        ],
        check=False,
    )
    if check.returncode != 0:
        run(
            [
                "iptables",
                "-t",
                "nat",
                "-A",
                "POSTROUTING",
                "-s",
                wg_subnet,
                "!",
                "-d",
                wg_subnet,
                "-o",
                tunnel_iface,
                "-j",
                "SNAT",
                "--to-source",
                tun_src,
                "-m",
                "comment",
                "--comment",
                COMMON_WG_TUNNEL_NAT_COMMENT,
            ],
            check=False,
        )


def apply_common_wg_host_policy(
    env: dict[str, str],
    wg_subnet: str,
    *,
    global_mode: str,
    dock_prio: int,
    tunnel_src: str,
    tunnel_iface: str,
) -> tuple[list[str], str]:
    """Host policy for «Как на шлюзе»; per-/32 override SNAT stays at chain head (-I)."""
    specs: list[str] = []
    kernel_mode = effective_common_kernel_mode(env, global_mode)
    common_ip_rule = ""

    ip_rule_plan = plan_common_wg_ip_rule(env, wg_subnet, kernel_mode, dock_prio)
    if ip_rule_plan and os.geteuid() == 0:
        subnet = ip_rule_plan["subnet"]
        table = ip_rule_plan["table"]
        prio = ip_rule_plan["prio"]
        run(["ip", "rule", "del", "from", subnet, "table", table], check=False)
        run(
            ["ip", "rule", "add", "from", subnet, "table", table, "priority", prio],
            check=False,
        )
        common_ip_rule = f"{subnet}:{prio}:{table}"

    if not shutil.which("iptables"):
        return specs, common_ip_rule

    plan = plan_common_wg_egress_snat(env, wg_subnet)
    if plan:
        _iptables_common_wg_egress_snat(plan["subnet"], plan["egress_ip"], plan["oif"])
        specs.append(f"{plan['subnet']}:{plan['egress_ip']}:{plan['oif']}:common-eg")
        ing = str(env.get("INGRESS_IP") or "").strip()
        idev = str(env.get("INGRESS_DEV") or plan["oif"]).strip()
        if env.get("INGRESS_ENABLED", "0") == "1" and ing and ing != plan["egress_ip"]:
            _iptables_common_wg_ingress_snat(wg_subnet, ing, idev)
            specs.append(f"{wg_subnet}:{ing}:{idev}:common-ing")

    if common_wg_tunnel_snat_needed(
        global_mode, kernel_mode, tunnel_iface, tunnel_src
    ):
        _iptables_common_wg_tunnel_snat(wg_subnet, tunnel_src, tunnel_iface)
        specs.append(f"{wg_subnet}:{tunnel_src}:{tunnel_iface}:common-tun")

    return specs, common_ip_rule


def teardown_client_override_ip_rules(ip_rules: list[str]) -> None:
    for spec in ip_rules:
        host, _prio, table = (spec.split(":") + ["", "", ""])[:3]
        if not host or not table:
            continue
        run(["ip", "rule", "del", "from", f"{host}/32", "table", table], check=False)


def teardown_client_override_snat(snat_specs: list[str]) -> None:
    for spec in snat_specs:
        parts = spec.split(":")
        if len(parts) < 3:
            continue
        host, snat_ip, oif = parts[0], parts[1], parts[2]
        kind = parts[3] if len(parts) > 3 else "eg"
        comment = nat_comment_for_kind(kind)
        if kind == "ing" and len(parts) >= 2:
            ing = parts[1]
            while True:
                proc = run(
                    [
                        "iptables",
                        "-t",
                        "nat",
                        "-D",
                        "POSTROUTING",
                        "-m",
                        "conntrack",
                        "--ctorigdst",
                        f"{ing}/32",
                        "-s",
                        f"{host}/32",
                        "!",
                        "-d",
                        f"{host}/32",
                        "-o",
                        oif,
                        "-j",
                        "SNAT",
                        "--to-source",
                        snat_ip,
                        "-m",
                        "comment",
                        "--comment",
                        comment,
                    ],
                    check=False,
                )
                if proc.returncode != 0:
                    break
            continue
        while True:
            proc = run(
                [
                    "iptables",
                    "-t",
                    "nat",
                    "-D",
                    "POSTROUTING",
                    "-s",
                    f"{host}/32",
                    "!",
                    "-d",
                    f"{host}/32",
                    "-o",
                    oif,
                    "-j",
                    "SNAT",
                    "--to-source",
                    snat_ip,
                    "-m",
                    "comment",
                    "--comment",
                    comment,
                ],
                check=False,
            )
            if proc.returncode != 0:
                break


def teardown_common_wg_ip_rule(common_ip_rule: str) -> None:
    if not common_ip_rule:
        return
    parts = common_ip_rule.split(":")
    if len(parts) >= 3:
        wg_net, prio, table = parts[0], parts[1], parts[2]
        run(
            ["ip", "rule", "del", "from", wg_net, "table", table, "priority", prio],
            check=False,
        )
        run(["ip", "rule", "del", "from", wg_net, "table", table], check=False)


def teardown_wg_subnet_route(wg_route: str) -> None:
    if not wg_route:
        return
    parts = wg_route.split(":")
    if len(parts) == 3:
        run(["ip", "-4", "route", "del", parts[0], "via", parts[1], "dev", parts[2]], check=False)


def teardown_policy_table_routes(specs: list[str]) -> None:
    for spec in specs:
        parts = spec.split(":")
        if len(parts) == 3:
            cidr, dev, table = parts
            run(["ip", "-4", "route", "del", cidr, "dev", dev, "table", table], check=False)
        elif len(parts) == 4:
            cidr, via, dev, table = parts
            run(
                ["ip", "-4", "route", "del", cidr, "via", via, "dev", dev, "table", table],
                check=False,
            )


def normalize_ipv4_host(value: str) -> str:
    text = str(value or "").strip().split("/", 1)[0]
    if not _IPV4_HOST_RE.match(text):
        return ""
    return text


def host_local_ipv4_addrs() -> set[str]:
    found: set[str] = set()
    proc = run(["ip", "-4", "-o", "addr", "show"], check=False)
    for raw in (proc.stdout or "").splitlines():
        parts = raw.split()
        for idx, part in enumerate(parts):
            if part != "inet" or idx + 1 >= len(parts):
                continue
            host = normalize_ipv4_host(parts[idx + 1])
            if host and not host.startswith("127."):
                found.add(host)
    return found


def load_access_public_ip() -> str:
    path = cfg_dir() / "access.json"
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return normalize_ipv4_host(str(data.get("public_ip") or ""))


def gateway_nonlocal_ipv4s(
    env: dict[str, str],
    iface: dict | None = None,
    *,
    local_ips: set[str] | None = None,
    access_public_ip: str = "",
) -> list[str]:
    """Gateway addresses that clients dial but that are not assigned on a local interface."""
    iface = iface or {}
    local = local_ips if local_ips is not None else host_local_ipv4_addrs()
    candidates = [
        access_public_ip or load_access_public_ip(),
        str(iface.get("public_ingress_ip") or ""),
        str(iface.get("ingress_ip") or ""),
        str(iface.get("egress_ip") or ""),
        str(env.get("INGRESS_IP") or ""),
        str(env.get("EGRESS_IP") or ""),
    ]
    found: list[str] = []
    for raw in candidates:
        host = normalize_ipv4_host(raw)
        if not host or host in local or host in found or host.startswith("127."):
            continue
        found.append(host)
    return found


def local_dnat_target(env: dict[str, str], local_ips: set[str] | None = None) -> str:
    local = local_ips if local_ips is not None else host_local_ipv4_addrs()
    ingress_ip = normalize_ipv4_host(str(env.get("INGRESS_IP") or ""))
    egress_ip = normalize_ipv4_host(str(env.get("EGRESS_IP") or ""))
    ingress_on = str(env.get("INGRESS_ENABLED") or "0").strip() == "1"
    if ingress_on and ingress_ip and ingress_ip != egress_ip and (not local or ingress_ip in local):
        return ingress_ip
    if egress_ip and (not local or egress_ip in local):
        return egress_ip
    return ""


def plan_gateway_local_dnat(
    *,
    wg_subnet: str,
    public_ips: list[str],
    local_ips: set[str],
    dnat_to: str,
) -> list[str]:
    """DNAT Amnezia client traffic to a gateway public address onto a local address.

    The public address is often not assigned on the guest. A client /32 lookup
    would otherwise send that destination out the uplink or the egress default.
    Ordinary internet destinations are not in public_ips.
    """
    target = normalize_ipv4_host(dnat_to)
    subnet = str(wg_subnet or "").strip()
    if not target or not subnet:
        return []
    specs: list[str] = []
    for raw in public_ips:
        host = normalize_ipv4_host(raw)
        if not host or host in local_ips or host == target:
            continue
        spec = f"{subnet}:{host}:{target}"
        if spec not in specs:
            specs.append(spec)
    return specs


def local_dnat_argv(spec: str, *, delete: bool = False) -> list[str]:
    subnet, public_ip, target = (spec.split(":") + ["", "", ""])[:3]
    return [
        "iptables",
        "-t",
        "nat",
        "-D" if delete else "-A",
        "PREROUTING",
        "-s",
        subnet,
        "-d",
        f"{public_ip}/32",
        "-j",
        "DNAT",
        "--to-destination",
        target,
        "-m",
        "comment",
        "--comment",
        LOCAL_DNAT_COMMENT,
    ]


def ensure_gateway_local_dnat(specs: list[str]) -> tuple[list[str], str]:
    if not specs:
        return [], ""
    if not shutil.which("iptables"):
        return [], "iptables is required to keep gateway addresses local"
    installed: list[str] = []
    for spec in specs:
        check = local_dnat_argv(spec)
        check[3] = "-C"
        proc = run(check, check=False)
        if proc.returncode != 0:
            add = run(local_dnat_argv(spec), check=False)
            if add.returncode != 0:
                return installed, f"cannot DNAT gateway address for {spec}"
        verify = run(check, check=False)
        if verify.returncode != 0:
            return installed, f"gateway address DNAT missing after install for {spec}"
        installed.append(spec)
    return installed, ""


def teardown_gateway_local_dnat(specs: list[str]) -> None:
    if not shutil.which("iptables"):
        return
    for spec in specs:
        while True:
            proc = run(local_dnat_argv(spec, delete=True), check=False)
            if proc.returncode != 0:
                break


def teardown_client_override_kernel(
    *,
    ip_rules: list[str],
    snat_rules: list[str],
    common_wg_snat: str,
    common_ip_rule: str,
    wg_route: str,
    policy_table_routes: list[str] | None = None,
    local_dnat_rules: list[str] | None = None,
) -> None:
    teardown_client_override_ip_rules(ip_rules)
    teardown_client_override_snat(snat_rules)
    teardown_gateway_local_dnat(local_dnat_rules or [])
    teardown_common_wg_snat(common_wg_snat)
    teardown_common_wg_ip_rule(common_ip_rule)
    teardown_wg_subnet_route(wg_route)
    teardown_policy_table_routes(policy_table_routes or [])


def rollback_failed_apply(
    containers: set[str],
    wg_subnet: str,
    *,
    ip_rules: list[str],
    snat_rules: list[str],
    common_wg_snat_specs: list[str],
    common_ip_rule: str,
    wg_route: str,
    policy_table_routes: list[str] | None = None,
    local_dnat_rules: list[str] | None = None,
) -> None:
    teardown_client_override_kernel(
        ip_rules=ip_rules,
        snat_rules=snat_rules,
        common_wg_snat=" ".join(common_wg_snat_specs),
        common_ip_rule=common_ip_rule,
        wg_route=wg_route,
        policy_table_routes=policy_table_routes,
        local_dnat_rules=local_dnat_rules,
    )
    for name in sorted(containers):
        restore_container_wg_masquerade(name, wg_subnet)


def teardown_common_wg_snat(specs: str) -> None:
    for spec in specs.split():
        parts = spec.split(":")
        if len(parts) < 4:
            continue
        wg_subnet, snat_ip, oif, kind = parts[0], parts[1], parts[2], parts[3]
        if kind == "common-ing":
            comment = COMMON_WG_INGRESS_NAT_COMMENT
            while True:
                proc = run(
                    [
                        "iptables",
                        "-t",
                        "nat",
                        "-D",
                        "POSTROUTING",
                        "-m",
                        "conntrack",
                        "--ctorigdst",
                        f"{snat_ip}/32",
                        "-s",
                        wg_subnet,
                        "!",
                        "-d",
                        wg_subnet,
                        "-o",
                        oif,
                        "-j",
                        "SNAT",
                        "--to-source",
                        snat_ip,
                        "-m",
                        "comment",
                        "--comment",
                        comment,
                    ],
                    check=False,
                )
                if proc.returncode != 0:
                    break
        elif kind == "common-eg":
            comment = COMMON_WG_EGRESS_NAT_COMMENT
            while True:
                proc = run(
                    [
                        "iptables",
                        "-t",
                        "nat",
                        "-D",
                        "POSTROUTING",
                        "-s",
                        wg_subnet,
                        "!",
                        "-d",
                        wg_subnet,
                        "-o",
                        oif,
                        "-j",
                        "SNAT",
                        "--to-source",
                        snat_ip,
                        "-m",
                        "comment",
                        "--comment",
                        comment,
                    ],
                    check=False,
                )
                if proc.returncode != 0:
                    break
        elif kind == "common-tun":
            comment = COMMON_WG_TUNNEL_NAT_COMMENT
            while True:
                proc = run(
                    [
                        "iptables",
                        "-t",
                        "nat",
                        "-D",
                        "POSTROUTING",
                        "-s",
                        wg_subnet,
                        "!",
                        "-d",
                        wg_subnet,
                        "-o",
                        oif,
                        "-j",
                        "SNAT",
                        "--to-source",
                        snat_ip,
                        "-m",
                        "comment",
                        "--comment",
                        comment,
                    ],
                    check=False,
                )
                if proc.returncode != 0:
                    break


def route_show_matches(show_text: str, dest: str, *, via: str = "", dev: str = "") -> bool:
    dest_host = dest.split("/", 1)[0]
    for raw in (show_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        first = line.split()[0]
        if first not in (dest, dest_host):
            continue
        if via and f"via {via}" not in line:
            continue
        if dev and f"dev {dev}" not in line:
            continue
        return True
    return False


def route_is_installed(dest: str, *, via: str = "", dev: str = "", table: str = "") -> bool:
    cmd = ["ip", "-4", "route", "show", dest]
    if table:
        cmd.extend(["table", table])
    proc = run(cmd, check=False)
    return route_show_matches(proc.stdout or "", dest, via=via, dev=dev)


def ipv4_network_text(value: str) -> str:
    try:
        net = ipaddress.ip_network(str(value or "").strip(), strict=False)
    except ValueError:
        return ""
    if net.version != 4:
        return ""
    return str(net)


def ipv4_networks_from_addr_show(addr_show: str) -> list[str]:
    found: list[str] = []
    for raw in (addr_show or "").splitlines():
        parts = raw.split()
        for idx, part in enumerate(parts):
            if part != "inet" or idx + 1 >= len(parts):
                continue
            cidr = ipv4_network_text(parts[idx + 1])
            if cidr and cidr not in found:
                found.append(cidr)
    return found


def ipv4_connected_networks_from_route_show(route_show: str) -> list[str]:
    """Connected bridge prefixes only. A WG return route is `via` and is not the container net."""
    found: list[str] = []
    for raw in (route_show or "").splitlines():
        parts = raw.split()
        if not parts or "via" in parts:
            continue
        cidr = ipv4_network_text(parts[0])
        if cidr and cidr not in found:
            found.append(cidr)
    return found


def select_container_network_cidr(
    *,
    candidates: list[str],
    container_ip: str,
    wg_subnet: str = "",
) -> str:
    """Pick the bridge network that contains the container address, never the WG client subnet."""
    wg = ipv4_network_text(wg_subnet) if wg_subnet else ""
    try:
        host = ipaddress.ip_address(str(container_ip or "").strip())
    except ValueError:
        host = None
    if host is None or host.version != 4:
        return ""
    for cidr in candidates:
        net_text = ipv4_network_text(cidr)
        if not net_text or net_text == wg:
            continue
        if host in ipaddress.ip_network(net_text):
            return net_text
    return ""


def container_network_cidr_from_bridge_state(
    *,
    route_show: str,
    addr_show: str,
    container_ip: str,
    wg_subnet: str = "",
    docker_cidr: str = "",
) -> str:
    candidates = ipv4_networks_from_addr_show(addr_show)
    candidates.extend(ipv4_connected_networks_from_route_show(route_show))
    docker_net = ipv4_network_text(docker_cidr)
    if docker_net:
        candidates.append(docker_net)
    return select_container_network_cidr(
        candidates=candidates,
        container_ip=container_ip,
        wg_subnet=wg_subnet,
    )


def bridge_ipv4_cidr(dev: str, *, container_ip: str = "", wg_subnet: str = "") -> str:
    addr = run(["ip", "-4", "-o", "addr", "show", "dev", dev], check=False)
    routes = run(["ip", "-4", "route", "show", "dev", dev], check=False)
    return container_network_cidr_from_bridge_state(
        route_show=routes.stdout or "",
        addr_show=addr.stdout or "",
        container_ip=container_ip,
        wg_subnet=wg_subnet,
    )


def docker_network_ipv4_cidr(network: str = AMNEZIA_NET) -> str:
    if not shutil.which("docker"):
        return ""
    proc = run(
        ["docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}} {{end}}", network],
        check=False,
    )
    if proc.returncode != 0:
        return ""
    for token in (proc.stdout or "").split():
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            continue
        if net.version == 4:
            return str(net)
    return ""


def container_network_cidr(bridge: str, *, container_ip: str = "", wg_subnet: str = "") -> str:
    cidr = bridge_ipv4_cidr(bridge, container_ip=container_ip, wg_subnet=wg_subnet)
    if cidr:
        return cidr
    return container_network_cidr_from_bridge_state(
        route_show="",
        addr_show="",
        container_ip=container_ip,
        wg_subnet=wg_subnet,
        docker_cidr=docker_network_ipv4_cidr(),
    )


def plan_policy_table_local_routes(
    *,
    tables: list[str],
    container_cidr: str,
    bridge: str,
    wg_subnet: str,
    via_ip: str,
) -> list[str]:
    """Routes that keep AmneziaDNS and the WG subnet on amn0 inside override tables."""
    specs: list[str] = []
    seen: set[str] = set()
    for table in tables:
        table = str(table or "").strip()
        if not table or table in seen:
            continue
        seen.add(table)
        if container_cidr and bridge:
            specs.append(f"{container_cidr}:{bridge}:{table}")
        if wg_subnet and via_ip and bridge:
            specs.append(f"{wg_subnet}:{via_ip}:{bridge}:{table}")
    return specs


def split_ingress_reply_table(env: dict[str, str]) -> str:
    """Table used by replies sourced from a split ingress address."""
    ingress_on = str(env.get("INGRESS_ENABLED") or "0").strip() == "1"
    ingress_ip = normalize_ipv4_host(str(env.get("INGRESS_IP") or ""))
    egress_ip = normalize_ipv4_host(str(env.get("EGRESS_IP") or ""))
    if not ingress_on or not ingress_ip or ingress_ip == egress_ip:
        return ""
    return str(env.get("INGRESS_TABLE") or "201").strip() or "201"


def policy_tables_for_local_routes(
    policy: RoutingPolicy,
    env: dict[str, str],
    kernel_mode_common: str,
) -> list[str]:
    tables: list[str] = []
    if policy.egress_rule_hosts:
        tables.append(str(env.get("EGRESS_TABLE") or "202"))
    if policy.tunnel_rule_hosts or kernel_mode_common == ROUTE_TUNNEL:
        tables.append(str(env.get("TUN_TABLE") or "203"))
    # Override /32 lookups use 202/203 even when the live gateway is georouting.
    if policy.egress_rule_hosts or policy.tunnel_rule_hosts:
        for table in (str(env.get("EGRESS_TABLE") or "202"), str(env.get("TUN_TABLE") or "203")):
            if table not in tables:
                tables.append(table)
    # DNAT of a gateway public address lands on the local ingress IP. Replies
    # from that address look up table 201, whose default is the ingress NIC.
    # Without the WG return route there, the SYN-ACK leaves ens8 and never
    # reaches the Amnezia container.
    ingress_table = split_ingress_reply_table(env)
    # Common-only clients also reach the gateway public address. After DNAT the
    # reply is sourced from ingress and looks up table 201, so that table needs
    # the WG return route even when nobody has a per-client override.
    if ingress_table and ingress_table not in tables:
        tables.append(ingress_table)
    return tables


def reply_dev_from_policy_table(
    dest: str,
    *,
    table: str,
    table_routes: list[str],
    default_dev: str,
) -> str:
    """Device a local reply uses when its source address selects this table.

    A via-route for the WG subnet returns the container bridge. A table that
    only has the ingress default sends the reply out that default device.
    """
    host = normalize_ipv4_host(dest)
    table = str(table or "").strip()
    if not host or not table:
        return default_dev
    for spec in table_routes:
        parts = spec.split(":")
        if len(parts) != 4 or parts[3] != table:
            continue
        cidr, _via, dev, _table = parts
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if ipaddress.ip_address(host) in network and dev:
            return dev
    return default_dev


def ensure_host_wg_subnet_route(wg_subnet: str, via_ip: str, dev: str, table: str = "") -> str:
    """Route WG clients on the host so forwarded packets keep 10.8.1.x sources."""
    if not via_ip or not dev or os.geteuid() != 0:
        return ""
    cmd = ["ip", "-4", "route", "replace", wg_subnet, "via", via_ip, "dev", dev]
    if table:
        cmd.extend(["table", table])
    proc = run(cmd, check=False)
    if proc.returncode != 0:
        return ""
    if not route_is_installed(wg_subnet, via=via_ip, dev=dev, table=table):
        return ""
    if table:
        return f"{wg_subnet}:{via_ip}:{dev}:{table}"
    return f"{wg_subnet}:{via_ip}:{dev}"


def ensure_connected_table_route(cidr: str, dev: str, table: str) -> str:
    if not cidr or not dev or not table or os.geteuid() != 0:
        return ""
    proc = run(["ip", "-4", "route", "replace", cidr, "dev", dev, "table", table], check=False)
    if proc.returncode != 0:
        return ""
    if not route_is_installed(cidr, dev=dev, table=table):
        return ""
    return f"{cidr}:{dev}:{table}"


def ensure_policy_table_local_routes(specs: list[str]) -> tuple[list[str], str]:
    installed: list[str] = []
    for spec in specs:
        parts = spec.split(":")
        got = ""
        if len(parts) == 3:
            got = ensure_connected_table_route(parts[0], parts[1], parts[2])
        elif len(parts) == 4:
            got = ensure_host_wg_subnet_route(parts[0], parts[1], parts[2], table=parts[3])
        if not got:
            return installed, f"cannot install policy table route {spec}"
        installed.append(got)
    return installed, ""


def resolve_container_vias(containers: set[str]) -> tuple[dict[str, str], str]:
    vias: dict[str, str] = {}
    for name in sorted(containers):
        via = container_ipv4_on_network(name)
        if not via:
            return {}, f"container {name} has no IPv4 on {AMNEZIA_NET}"
        vias[name] = via
    if not vias:
        return {}, "no Amnezia container address for WG return route"
    return vias, ""


def _iptables_snat_insert(host: str, snat_ip: str, oif: str, kind: str, ingress_ip: str = "") -> None:
    comment = nat_comment_for_kind(kind)
    if kind == "ing":
        check = run(
            [
                "iptables",
                "-t",
                "nat",
                "-C",
                "POSTROUTING",
                "-m",
                "conntrack",
                "--ctorigdst",
                f"{ingress_ip}/32",
                "-s",
                f"{host}/32",
                "!",
                "-d",
                f"{host}/32",
                "-o",
                oif,
                "-j",
                "SNAT",
                "--to-source",
                snat_ip,
                "-m",
                "comment",
                "--comment",
                comment,
            ],
            check=False,
        )
        if check.returncode != 0:
            run(
                [
                    "iptables",
                    "-t",
                    "nat",
                    "-I",
                    "POSTROUTING",
                    "1",
                    "-m",
                    "conntrack",
                    "--ctorigdst",
                    f"{ingress_ip}/32",
                    "-s",
                    f"{host}/32",
                    "!",
                    "-d",
                    f"{host}/32",
                    "-o",
                    oif,
                    "-j",
                    "SNAT",
                    "--to-source",
                    snat_ip,
                    "-m",
                    "comment",
                    "--comment",
                    comment,
                ],
                check=False,
            )
        return
    check = run(
        [
            "iptables",
            "-t",
            "nat",
            "-C",
            "POSTROUTING",
            "-s",
            f"{host}/32",
            "!",
            "-d",
            f"{host}/32",
            "-o",
            oif,
            "-j",
            "SNAT",
            "--to-source",
            snat_ip,
            "-m",
            "comment",
            "--comment",
            comment,
        ],
        check=False,
    )
    if check.returncode != 0:
        run(
            [
                "iptables",
                "-t",
                "nat",
                "-I",
                "POSTROUTING",
                "1",
                "-s",
                f"{host}/32",
                "!",
                "-d",
                f"{host}/32",
                "-o",
                oif,
                "-j",
                "SNAT",
                "--to-source",
                snat_ip,
                "-m",
                "comment",
                "--comment",
                comment,
            ],
            check=False,
        )


def apply_kernel(policy: RoutingPolicy, env: dict[str, str]) -> tuple[bool, str]:
    if os.geteuid() != 0:
        return True, "skip kernel (not root)"
    teardown_saved()
    containers = {item.container for item in policy.overrides}
    if not containers:
        containers = running_amnezia_vpn_containers()
    if not containers:
        write_policy_snapshot(policy)
        return True, "no Amnezia VPN container"

    iface_state = load_iface_apply_state()
    try:
        dock_prio = docker_src_prio_start(env, iface_state)
    except ValueError:
        dock_prio = DOCKER_SRC_PRIO_DEFAULT
    rule_hosts: list[tuple[str, str]] = []
    for host in policy.egress_rule_hosts:
        rule_hosts.append((host, env.get("EGRESS_TABLE", "202")))
    for host in policy.tunnel_rule_hosts:
        rule_hosts.append((host, env.get("TUN_TABLE", "203")))
    try:
        prios = plan_client_rule_priorities(dock_prio, len(rule_hosts))
    except ValueError as ex:
        return False, str(ex)

    wg_subnet = wg_subnet_from_env(env)
    ip_rules: list[str] = []
    snat_rules: list[str] = []
    common_wg_snat_specs: list[str] = []
    common_ip_rule = ""
    wg_route = ""
    policy_table_routes: list[str] = []
    local_dnat_rules: list[str] = []

    def fail(msg: str) -> tuple[bool, str]:
        rollback_failed_apply(
            containers,
            wg_subnet,
            ip_rules=ip_rules,
            snat_rules=snat_rules,
            common_wg_snat_specs=common_wg_snat_specs,
            common_ip_rule=common_ip_rule,
            wg_route=wg_route,
            policy_table_routes=policy_table_routes,
            local_dnat_rules=local_dnat_rules,
        )
        return False, msg

    vias, via_err = resolve_container_vias(containers)
    if via_err:
        return fail(via_err)

    bridge = str(env.get("DOCKER_MARK_IN") or AMNEZIA_BRIDGE).strip() or AMNEZIA_BRIDGE
    via_ip = next(iter(vias.values()))
    for name in sorted(containers):
        strip_container_wg_masquerade(name, wg_subnet)
    wg_route = ensure_host_wg_subnet_route(wg_subnet, via_ip, bridge)
    if not wg_route:
        return fail("cannot install WG subnet return route via container on " + bridge)

    egress_table = env.get("EGRESS_TABLE", "202")
    tun_table = env.get("TUN_TABLE", "203")
    ingress_ip = env.get("INGRESS_IP", "")

    if policy.egress_rule_hosts:
        _table_default_egress(env, egress_table)
    kernel_mode_common = effective_common_kernel_mode(env, policy.global_mode)
    if policy.tunnel_rule_hosts or kernel_mode_common == ROUTE_TUNNEL:
        if not _table_default_tunnel(env, tun_table):
            if policy.tunnel_rule_hosts:
                return fail("tunnel override requested but active tunnel is not UP")
            return fail("gateway tunnel mode requires active tunnel for common WG clients")

    container_cidr = container_network_cidr(bridge, container_ip=via_ip, wg_subnet=wg_subnet)
    if not container_cidr:
        return fail("cannot find Amnezia container network CIDR on " + bridge)
    table_plan = plan_policy_table_local_routes(
        tables=policy_tables_for_local_routes(policy, env, kernel_mode_common),
        container_cidr=container_cidr,
        bridge=bridge,
        wg_subnet=wg_subnet,
        via_ip=via_ip,
    )
    policy_table_routes, table_err = ensure_policy_table_local_routes(table_plan)
    if table_err:
        return fail(table_err)

    # Public gateway addresses are often not on a local interface. DNAT them
    # before the client /32 lookup can send the packet out the uplink or egress.
    local_ips = host_local_ipv4_addrs()
    dnat_to = local_dnat_target(env, local_ips)
    public_ips = gateway_nonlocal_ipv4s(env, load_iface_json(), local_ips=local_ips)
    dnat_plan = plan_gateway_local_dnat(
        wg_subnet=wg_subnet,
        public_ips=public_ips,
        local_ips=local_ips,
        dnat_to=dnat_to,
    )
    if public_ips and not dnat_plan:
        return fail("cannot choose a local address for gateway public destinations")
    local_dnat_rules, dnat_err = ensure_gateway_local_dnat(dnat_plan)
    if dnat_err:
        return fail(dnat_err)

    for (host, table), prio in zip(rule_hosts, prios, strict=True):
        run(["ip", "rule", "del", "from", f"{host}/32", "table", table], check=False)
        run(
            ["ip", "rule", "add", "from", f"{host}/32", "table", table, "priority", str(prio)],
            check=False,
        )
        ip_rules.append(f"{host}:{prio}:{table}")

    tunnel_iface = env.get("TUNNEL_IFACE", "awg-uplink")
    tunnel_src = first_ipv4_on_dev(tunnel_iface)
    if shutil.which("iptables"):
        for host, snat_ip, oif, kind in plan_snat_targets(
            policy, env, tunnel_src=tunnel_src, tunnel_iface=tunnel_iface
        ):
            if kind == "tun" and not tunnel_src:
                return fail("tunnel SNAT requested but tunnel interface has no IPv4 address")
            snat_rules.append(f"{host}:{snat_ip}:{oif}:{kind}")
            _iptables_snat_insert(host, snat_ip, oif, kind, ingress_ip=ingress_ip)

    common_wg_snat_specs, common_ip_rule = apply_common_wg_host_policy(
        env,
        wg_subnet,
        global_mode=policy.global_mode,
        dock_prio=dock_prio,
        tunnel_src=tunnel_src,
        tunnel_iface=tunnel_iface,
    )

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        "IP_RULES="
        + " ".join(ip_rules)
        + "\nSNAT_RULES="
        + " ".join(snat_rules)
        + "\nWG_SUBNET_ROUTE="
        + wg_route
        + "\nPOLICY_TABLE_ROUTES="
        + " ".join(policy_table_routes)
        + "\nLOCAL_DNAT_RULES="
        + " ".join(local_dnat_rules)
        + "\nCOMMON_WG_SNAT="
        + " ".join(common_wg_snat_specs)
        + "\nCOMMON_WG_IP_RULE="
        + common_ip_rule
        + "\nMASQUERADE_CONTAINERS="
        + " ".join(sorted(containers))
        + "\nWG_SUBNET_FOR_MASQ="
        + wg_subnet
        + "\n",
        encoding="utf-8",
    )
    write_policy_snapshot(policy)
    if policy.overrides:
        return True, f"applied {len(policy.overrides)} client override(s) (docker from-rules prio {dock_prio})"
    return True, "applied common Amnezia host path"


def load_iface_json() -> dict:
    path = cfg_dir() / "interfaces.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def cmd_apply(_: argparse.Namespace) -> int:
    env = read_env()
    iface = load_iface_json()
    global_mode = global_route_mode(env, iface)
    policy = build_routing_policy(collect_overrides(), global_mode)
    ok, msg = apply_kernel(policy, env)
    if not ok:
        print(msg, file=sys.stderr)
        return 1
    print(msg)
    return 0


def cmd_remove(_: argparse.Namespace) -> int:
    teardown_saved()
    POLICY_SNAPSHOT.unlink(missing_ok=True)
    print("removed per-client routing")
    return 0


def self_test() -> None:
    assert normalize_route("GEO") == ROUTE_GEO
    assert normalize_route("") == ROUTE_COMMON
    inspect_tmpl = container_network_inspect_template("amnezia-dns-net")
    assert inspect_tmpl == '{{(index .NetworkSettings.Networks "amnezia-dns-net").IPAddress}}'
    assert inspect_tmpl.startswith("{{") and inspect_tmpl.endswith("}}")
    broken_tmpl = collapsed_inspect_template_from_fstring("amnezia-dns-net")
    assert broken_tmpl == '{(index .NetworkSettings.Networks "amnezia-dns-net").IPAddress}'
    assert inspect_tmpl != broken_tmpl
    # The collapsed template is what docker printed on the gateway; it is not an IPv4.
    assert normalize_client_host(broken_tmpl) == ""
    assert normalize_client_host("172.29.172.2") == "172.29.172.2"
    assert not route_show_matches("", "10.8.1.0/24", via="172.29.172.2", dev="amn0")
    assert route_show_matches(
        "10.8.1.0/24 via 172.29.172.2 dev amn0\n",
        "10.8.1.0/24",
        via="172.29.172.2",
        dev="amn0",
    )
    local_plan = plan_policy_table_local_routes(
        tables=["202", "203"],
        container_cidr="172.29.172.0/24",
        bridge="amn0",
        wg_subnet="10.8.1.0/24",
        via_ip="172.29.172.2",
    )
    assert "172.29.172.0/24:amn0:202" in local_plan
    assert "172.29.172.0/24:amn0:203" in local_plan
    assert "10.8.1.0/24:172.29.172.2:amn0:202" in local_plan
    assert "10.8.1.0/24:172.29.172.2:amn0:203" in local_plan
    tables_eg = policy_tables_for_local_routes(
        build_routing_policy(
            [ClientOverride("amnezia-awg2", "PUB", "10.8.1.2", ROUTE_EGRESS)],
            ROUTE_EGRESS,
        ),
        {"EGRESS_TABLE": "202", "TUN_TABLE": "203"},
        ROUTE_EGRESS,
    )
    assert "202" in tables_eg and "203" in tables_eg
    split_env = {
        "EGRESS_TABLE": "202",
        "TUN_TABLE": "203",
        "INGRESS_TABLE": "201",
        "INGRESS_ENABLED": "1",
        "INGRESS_IP": "192.168.0.84",
        "EGRESS_IP": "192.168.0.109",
    }
    tables_split = policy_tables_for_local_routes(
        build_routing_policy(
            [ClientOverride("amnezia-awg2", "PUB", "10.8.1.2", ROUTE_TUNNEL)],
            ROUTE_GEO,
        ),
        split_env,
        ROUTE_TUNNEL,
    )
    assert "201" in tables_split and "202" in tables_split and "203" in tables_split
    assert split_ingress_reply_table({"INGRESS_ENABLED": "0", "INGRESS_IP": "192.168.0.84"}) == ""
    tables_common = policy_tables_for_local_routes(
        build_routing_policy([], ROUTE_GEO),
        split_env,
        ROUTE_EGRESS,
    )
    assert tables_common == ["201"]
    assert AMNEZIA_VPN_CONTAINERS == ("amnezia-awg2", "amnezia-awg")
    # Table 201 without the WG return route sends an ingress-sourced reply out ens8.
    # That is the live failure: SYN-ACK left ens8 and did not return on amn0.
    missing_return = ["172.29.172.0/24:amn0:201", "172.29.172.0/24:amn0:202"]
    assert (
        reply_dev_from_policy_table(
            "10.8.1.2",
            table="201",
            table_routes=missing_return,
            default_dev="ens8",
        )
        == "ens8"
    )
    reply_plan = plan_policy_table_local_routes(
        tables=tables_split,
        container_cidr="172.29.172.0/24",
        bridge="amn0",
        wg_subnet="10.8.1.0/24",
        via_ip="172.29.172.2",
    )
    assert "10.8.1.0/24:172.29.172.2:amn0:201" in reply_plan
    assert "172.29.172.0/24:amn0:201" in reply_plan
    assert (
        reply_dev_from_policy_table(
            "10.8.1.2",
            table="201",
            table_routes=reply_plan,
            default_dev="ens8",
        )
        == "amn0"
    )
    # Ordinary internet destinations are not in the WG return route.
    assert (
        reply_dev_from_policy_table(
            "1.1.1.1",
            table="201",
            table_routes=reply_plan,
            default_dev="ens8",
        )
        == "ens8"
    )
    # After the WG return route is installed, amn0 lists 10.8.1.0/24 first.
    # That prefix is not the container network. Container address is 172.29.172.2.
    amn0_routes = (
        "10.8.1.0/24 via 172.29.172.2 dev amn0\n"
        "172.29.172.0/24 proto kernel scope link src 172.29.172.1 dev amn0\n"
    )
    amn0_addrs = "12: amn0    inet 172.29.172.1/24 brd 172.29.172.255 scope global amn0\n"
    assert ipv4_network_text(amn0_routes.splitlines()[0].split()[0]) == "10.8.1.0/24"
    container_cidr = container_network_cidr_from_bridge_state(
        route_show=amn0_routes,
        addr_show=amn0_addrs,
        container_ip="172.29.172.2",
        wg_subnet="10.8.1.0/24",
    )
    assert container_cidr == "172.29.172.0/24"
    # Route show alone must still skip the WG return route when the address is absent.
    assert (
        container_network_cidr_from_bridge_state(
            route_show=amn0_routes,
            addr_show="",
            container_ip="172.29.172.2",
            wg_subnet="10.8.1.0/24",
        )
        == "172.29.172.0/24"
    )
    live_plan = plan_policy_table_local_routes(
        tables=["202", "203"],
        container_cidr=container_cidr,
        bridge="amn0",
        wg_subnet="10.8.1.0/24",
        via_ip="172.29.172.2",
    )
    assert "172.29.172.0/24:amn0:202" in live_plan
    assert "172.29.172.0/24:amn0:203" in live_plan
    assert "10.8.1.0/24:amn0:202" not in live_plan
    assert "10.8.1.0/24:amn0:203" not in live_plan
    assert "10.8.1.0/24:172.29.172.2:amn0:202" in live_plan
    # Public ingress is not a local guest address. Client tunnel/egress lookup
    # must not send 168.222.192.214 out the uplink or the egress default.
    local_guest = {"192.168.0.84", "192.168.0.109", "172.29.172.1"}
    public_only = gateway_nonlocal_ipv4s(
        {
            "INGRESS_ENABLED": "1",
            "INGRESS_IP": "192.168.0.84",
            "EGRESS_IP": "192.168.0.109",
        },
        {"ingress_ip": "192.168.0.84", "egress_ip": "192.168.0.109"},
        local_ips=local_guest,
        access_public_ip="168.222.192.214",
    )
    assert public_only == ["168.222.192.214"]
    assert "1.1.1.1" not in public_only
    dnat_plan = plan_gateway_local_dnat(
        wg_subnet="10.8.1.0/24",
        public_ips=public_only + ["192.168.0.84"],
        local_ips=local_guest,
        dnat_to=local_dnat_target(
            {
                "INGRESS_ENABLED": "1",
                "INGRESS_IP": "192.168.0.84",
                "EGRESS_IP": "192.168.0.109",
            },
            local_guest,
        ),
    )
    assert dnat_plan == ["10.8.1.0/24:168.222.192.214:192.168.0.84"]
    assert all("1.1.1.1" not in spec for spec in dnat_plan)
    assert all("192.168.0.84:192.168.0.84" not in spec for spec in dnat_plan)
    dnat_add = local_dnat_argv(dnat_plan[0])
    assert dnat_add[:4] == ["iptables", "-t", "nat", "-A"]
    assert "168.222.192.214/32" in dnat_add
    assert "192.168.0.84" in dnat_add
    assert LOCAL_DNAT_COMMENT in dnat_add
    assert ROUTE_UI_LABELS[ROUTE_COMMON] == "Как на шлюзе"
    assert ROUTE_UI_LABELS[ROUTE_EGRESS] == "Через egress"
    assert ROUTE_UI_LABELS[ROUTE_TUNNEL] == "Через туннель"
    assert ROUTE_UI_LABELS[ROUTE_GEO] == "Геомаршрутизация"

    overrides = [
        ClientOverride("amnezia-awg2", "PUB", "10.8.1.2", ROUTE_EGRESS),
        ClientOverride("amnezia-awg2", "PUB2", "10.8.1.3", ROUTE_GEO),
    ]
    policy_geo = build_routing_policy(overrides, ROUTE_GEO)
    assert policy_geo.bypass_tproxy_hosts == ("10.8.1.2",)
    assert policy_geo.force_tproxy_hosts == ()
    assert policy_geo.mihomo_needed()

    policy_eg = build_routing_policy(overrides, ROUTE_EGRESS)
    assert policy_eg.force_tproxy_hosts == ("10.8.1.3",)
    assert policy_eg.egress_rule_hosts == ("10.8.1.2",)
    assert policy_eg.mihomo_needed()

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AWG_WEBUI_CFG_DIR"] = tmp
        set_user_route("amnezia-awg2", "AAA", ROUTE_TUNNEL, "10.8.1.5/32")
        assert route_for_user("amnezia-awg2", "AAA") == ROUTE_TUNNEL
        set_user_route("amnezia-awg2", "AAA", ROUTE_COMMON)
        assert route_for_user("amnezia-awg2", "AAA") == ROUTE_COMMON
        status = {
            "containers": [
                {
                    "name": "amnezia-awg2",
                    "users": [{"id": "BBB", "address": "10.8.1.7/32"}],
                }
            ]
        }
        set_user_route("amnezia-awg2", "BBB", ROUTE_EGRESS, "")
        sync_addresses_from_status(status)
        doc = load_routes_doc()
        assert doc["routes"]["amnezia-awg2:BBB"]["address"] == "10.8.1.7"
        enrich_users_with_routes(status)
        assert status["containers"][0]["users"][0]["route_label"] == "Через egress"

    import importlib.util

    mihomo_path = Path(__file__).resolve().parent / "awg-uplink-mihomo-apply.py"
    spec = importlib.util.spec_from_file_location("awg_uplink_mihomo_apply", mihomo_path)
    assert spec and spec.loader
    mihomo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mihomo)
    extras = mihomo.render_client_steering_extras(
        global_georouting=True,
        bypass_hosts=["10.8.1.2"],
        force_hosts=[],
        skip_iif=['iifname != "eth0"', 'iifname != "lo"'],
        endpoint_guard="",
        mark_hex=mihomo.MARK_TPROXY_HEX,
        tproxy_port=mihomo.TPROXY_PORT,
    )
    assert 'ip saddr 10.8.1.2 return' in extras
    per_host = mihomo.render_client_steering_extras(
        global_georouting=False,
        bypass_hosts=[],
        force_hosts=["10.8.1.3"],
        skip_iif=['iifname != "eth0"', 'iifname != "lo"'],
        endpoint_guard="ip daddr != 203.0.113.1",
        mark_hex=mihomo.MARK_TPROXY_HEX,
        tproxy_port=mihomo.TPROXY_PORT,
    )
    assert "ip saddr 10.8.1.3" in per_host
    assert "tproxy ip to" in per_host

    assert plan_client_rule_priorities(73, 3) == [72, 71, 70]
    assert plan_client_rule_priorities(72, 1) == [71]
    assert docker_src_prio_start({}, {"DOCKER_SRC_PRIO_START": "73"}) == 73
    env_stub = {
        "EGRESS_DEV": "eth0",
        "EGRESS_IP": "203.0.113.1",
        "INGRESS_ENABLED": "0",
    }
    tun_policy = build_routing_policy(
        [ClientOverride("amnezia-awg2", "PUB", "10.8.1.9", ROUTE_TUNNEL)],
        ROUTE_EGRESS,
    )
    snat = plan_snat_targets(
        tun_policy,
        env_stub,
        tunnel_src="198.51.100.5",
        tunnel_iface="awg-uplink",
    )
    assert ("10.8.1.9", "198.51.100.5", "awg-uplink", "tun") in snat
    eg_policy = build_routing_policy(
        [ClientOverride("amnezia-awg2", "PUB", "10.8.1.9", ROUTE_EGRESS)],
        ROUTE_EGRESS,
    )
    snat_eg = plan_snat_targets(
        eg_policy,
        env_stub,
        tunnel_src="198.51.100.5",
        tunnel_iface="awg-uplink",
    )
    assert any(kind == "eg" for *_, kind in snat_eg)
    assert all(kind != "tun" for *_, kind in snat_eg)

    strip_argv = container_masquerade_delete_argv("10.8.1.0/24", "eth0")
    assert strip_argv == [
        "iptables",
        "-t",
        "nat",
        "-D",
        "POSTROUTING",
        "-s",
        "10.8.1.0/24",
        "-o",
        "eth0",
        "-j",
        "MASQUERADE",
    ]
    assert "-o eth0" not in strip_argv
    assert strip_argv[strip_argv.index("-o") + 1] == "eth0"
    common_plan = plan_common_wg_egress_snat(
        {"EGRESS_IP": "203.0.113.1", "EGRESS_DEV": "eth0"},
        "10.8.1.0/24",
    )
    assert common_plan and common_plan["egress_ip"] == "203.0.113.1"
    mixed = build_routing_policy(
        [ClientOverride("amnezia-awg2", "PUB", "10.8.1.2", ROUTE_EGRESS)],
        ROUTE_EGRESS,
    )
    override_ips = set(mixed.egress_rule_hosts) | set(mixed.tunnel_rule_hosts)
    assert "10.8.1.99" not in override_ips
    assert plan_common_wg_egress_snat(env_stub, DEFAULT_WG_SUBNET) is not None

    assert effective_common_kernel_mode({"ROUTE_MODE": "tunnel"}, ROUTE_GEO) == ROUTE_TUNNEL
    assert effective_common_kernel_mode({"ROUTE_MODE": "egress"}, ROUTE_GEO) == ROUTE_EGRESS
    assert effective_common_kernel_mode(env_stub, ROUTE_TUNNEL) == ROUTE_TUNNEL
    assert effective_common_kernel_mode(env_stub, ROUTE_EGRESS) == ROUTE_EGRESS
    tun_rule = plan_common_wg_ip_rule(
        {**env_stub, "TUN_TABLE": "203"},
        DEFAULT_WG_SUBNET,
        ROUTE_TUNNEL,
        73,
    )
    assert tun_rule == {"subnet": DEFAULT_WG_SUBNET, "prio": "73", "table": "203"}
    assert plan_common_wg_ip_rule(env_stub, DEFAULT_WG_SUBNET, ROUTE_EGRESS, 73) is None
    add_masq = container_masquerade_add_argv(DEFAULT_WG_SUBNET, "eth0")
    assert add_masq[3] == "-A" and add_masq[-1] == "MASQUERADE"
    restore_check = container_masquerade_add_argv(DEFAULT_WG_SUBNET, "eth1")
    restore_check[3] = "-C"
    assert restore_check[3] == "-C"
    if shutil.which("iptables"):
        specs, ip_rule = apply_common_wg_host_policy(
            env_stub,
            DEFAULT_WG_SUBNET,
            global_mode=ROUTE_TUNNEL,
            dock_prio=73,
            tunnel_src="198.51.100.5",
            tunnel_iface="awg-uplink",
        )
        assert any(s.endswith(":common-tun") for s in specs)
        assert any(s.endswith(":common-eg") for s in specs)
        if os.geteuid() == 0:
            assert ip_rule == f"{DEFAULT_WG_SUBNET}:73:203"
        specs_eg, ip_rule_eg = apply_common_wg_host_policy(
            env_stub,
            DEFAULT_WG_SUBNET,
            global_mode=ROUTE_EGRESS,
            dock_prio=73,
            tunnel_src="198.51.100.5",
            tunnel_iface="awg-uplink",
        )
        assert not any(s.endswith(":common-tun") for s in specs_eg)
        assert ip_rule_eg == ""
    tun_common_line = f"{DEFAULT_WG_SUBNET}:198.51.100.5:awg-uplink:common-tun"
    assert tun_common_line.endswith(":common-tun")

    assert common_wg_tunnel_snat_needed(
        ROUTE_GEO, ROUTE_EGRESS, "awg-uplink", "198.51.100.5", tunnel_up=True
    )
    assert not common_wg_tunnel_snat_needed(
        ROUTE_GEO, ROUTE_EGRESS, "awg-uplink", "198.51.100.5", tunnel_up=False
    )
    assert common_wg_tunnel_snat_needed(
        ROUTE_EGRESS, ROUTE_TUNNEL, "awg-uplink", "198.51.100.5", tunnel_up=False
    )
    assert not common_wg_tunnel_snat_needed(
        ROUTE_EGRESS, ROUTE_EGRESS, "awg-uplink", "198.51.100.5", tunnel_up=True
    )
    if shutil.which("iptables"):
        specs_geo_eg, _ = apply_common_wg_host_policy(
            env_stub,
            DEFAULT_WG_SUBNET,
            global_mode=ROUTE_GEO,
            dock_prio=73,
            tunnel_src="198.51.100.5",
            tunnel_iface="awg-uplink",
        )
        if tunnel_iface_is_up("awg-uplink") and first_ipv4_on_dev("awg-uplink"):
            assert any(s.endswith(":common-tun") for s in specs_geo_eg)

    restored_containers: list[str] = []
    _orig_restore = restore_container_wg_masquerade

    def _capture_restore(container: str, _wg: str) -> None:
        restored_containers.append(container)

    globals()["restore_container_wg_masquerade"] = _capture_restore
    try:
        rollback_failed_apply(
            {"amnezia-awg2"},
            DEFAULT_WG_SUBNET,
            ip_rules=[],
            snat_rules=[],
            common_wg_snat_specs=[],
            common_ip_rule="",
            wg_route="",
        )
    finally:
        globals()["restore_container_wg_masquerade"] = _orig_restore
    assert restored_containers == ["amnezia-awg2"]

    print("self-test ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-client AmneziaVPN routing")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("apply")
    sub.add_parser("remove")
    sub.add_parser("self-test")
    p_set = sub.add_parser("set-route")
    p_set.add_argument("--container", required=True)
    p_set.add_argument("--id", required=True)
    p_set.add_argument("--route", required=True)
    p_set.add_argument("--address", default="")
    args = parser.parse_args(argv)
    if args.cmd == "self-test":
        self_test()
        return 0
    if args.cmd == "apply":
        return cmd_apply(args)
    if args.cmd == "remove":
        return cmd_remove(args)
    if args.cmd == "set-route":
        payload = set_user_route(args.container, args.id, args.route, args.address)
        json.dump(payload, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())