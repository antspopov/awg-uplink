#!/usr/bin/env python3
"""Generate mihomo config from existing geo lists and steer traffic with TPROXY.

Keeps kernel AmneziaWG, tables 200-208, MTProto mark 200, and Docker/ingress marks.
Does not replace the kernel tunnel with mihomo userspace AmneziaWG.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

CFG_DIR = Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))
IFACE_JSON = CFG_DIR / "interfaces.json"
GEO_JSON = CFG_DIR / "georouting.json"
IFACE_ENV = Path(os.environ.get("AWG_WEBUI_IFACE_ENV", str(CFG_DIR / "interfaces.env")))
IP_CACHE = Path("/var/lib/awg-uplink/geo-ip")
DOMAIN_CACHE = Path("/var/lib/awg-uplink/geo-domain")
HOME_DIR = Path(os.environ.get("AWG_MIHOMO_HOME", "/var/lib/awg-uplink/mihomo"))
MIHOMO_BIN = os.environ.get("AWG_MIHOMO_BIN", "/usr/local/bin/mihomo")
SERVICE = "awg-uplink-mihomo.service"

TPROXY_PORT = 17894
DNS_PORT = 11053
# Table 209 is outside 200-208. Priority 69 is before geo-era 72 and docker 73.
TPROXY_TABLE = "209"
TPROXY_PRIO = "69"
MARK_TPROXY_HEX = "0x77b1"
MARK_TPROXY_DEC = "30641"
MARK_OUT_HEX = "0x77b2"
MARK_OUT_DEC = "30642"
NFT_TABLE = "awg_mihomo"
# Docker marks Amnezia replies at mangle+5, after this table. Skip the
# published UDP replies here so the first packet is not TPROXY'd.
DEFAULT_AMNEZIA_UDP_PORT = 55424
# After container MASQUERADE is stripped, replies to Amnezia clients keep
# destination 10.8.1.x. Those replies must return through the container and
# must not match the geo catch-all TPROXY rule.
DEFAULT_AMNEZIA_WG_SUBNET = "10.8.1.0/24"
IFACE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
AMNEZIA_CONTAINER_RE = re.compile(r"^amnezia-awg\d*$")
# awg-quick sets conf.all.src_valid_mark=1. The effective value is
# max(all, iface). With the TPROXY fwmark that makes fib_validate_source()
# look up the client address in table 209, see RTN_LOCAL, and drop the SYN
# as a martian before mihomo can accept it. Kernel docs keep this at 0 for
# transparent proxying. Host tunnels still work with rp_filter loose/off.
SYSCTL_CONF_DIR = Path("/proc/sys/net/ipv4/conf")
TPROXY_SRC_VALID_MARK = "0"

LEGACY_MARKS = ("30628", "30629", "30630", "30631")
LEGACY_NFT = (
    ("ip", "awg_geo_ip"),
    ("ip", "awg_geo_snat"),
    ("ip", "awg_geo_domain"),
    ("ip", "awg_geo_domain_snat"),
    ("ip", "awg_geo_domain_backup"),
)
DNSMASQ_GEO = Path("/etc/dnsmasq.d/awg-uplink-geo-domain-nftset.conf")


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key.strip()] = val.strip().strip("'\"")
    return out


def cache_name(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:20] + ".lst"


_CIDR_RE = re.compile(r"^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$")
_IPV4_RE = re.compile(
    r"^(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
    r"(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}$"
)


def normalize_cidrs(text: str) -> list[str]:
    """Keep IPv4 CIDRs. A bare IPv4 address is stored as that address/32."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if _CIDR_RE.match(line):
            item = line
        elif _IPV4_RE.match(line):
            item = line + "/32"
        else:
            continue
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def normalize_domains(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip().lower().rstrip(".")
        if not line:
            continue
        if line.startswith("*."):
            line = line[2:]
        if not re.match(r"^(?=.{1,253}$)[a-z0-9][a-z0-9.-]*[a-z0-9]$", line):
            continue
        if "." not in line or ".." in line:
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def collect_ready(kind: str, geo: dict, cache: Path, normalizer) -> list[str]:
    ready = geo.get("readyLinks", {}) if isinstance(geo.get("readyLinks"), dict) else {}
    entries = ready.get(kind, []) if isinstance(ready.get(kind), list) else []
    out: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("enabled", True) is False:
            continue
        url = str(entry.get("url", "")).strip()
        if not url:
            continue
        cfile = cache / cache_name(url)
        if not cfile.exists():
            continue
        for item in normalizer(cfile.read_text(encoding="utf-8", errors="replace")):
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
    return out


def resolve_tunnel_iface(env: dict[str, str]) -> str:
    for key in ("TUNNEL_IFACE", "AWG_GEO_IP_AWG_IFACE", "AWG_GEO_DOMAIN_AWG_IFACE"):
        val = (env.get(key) or os.environ.get(key) or "").strip()
        if val:
            return val
    return "awg-uplink"


def awg_endpoints(ifaces: list[str]) -> list[str]:
    if not shutil.which("awg"):
        return []
    ips: list[str] = []
    for iface in ifaces:
        proc = run(["awg", "show", iface, "endpoints"], check=False)
        if proc.returncode != 0:
            continue
        for raw in (proc.stdout or "").splitlines():
            parts = raw.strip().split()
            if len(parts) < 2 or parts[1] == "(none)":
                continue
            host = parts[1].split(":", 1)[0].strip().strip("[]")
            if re.match(r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$", host):
                ips.append(host)
    return sorted(set(ips))


def geo_active(iface: dict, geo: dict) -> bool:
    if str(iface.get("route_mode", "")).strip().lower() != "georouting":
        return False
    return bool(geo.get("ipMode")) or bool(geo.get("domainMode"))


CLIENT_POLICY_PATH = Path("/run/awg-amnezia-client-routing.policy.json")


def load_client_policy() -> dict:
    if not CLIENT_POLICY_PATH.is_file():
        return {}
    try:
        data = json.loads(CLIENT_POLICY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def mihomo_should_run(iface: dict, geo: dict, client_policy: dict | None = None) -> bool:
    client_policy = client_policy if client_policy is not None else load_client_policy()
    if client_policy.get("mihomo_needed"):
        return True
    return geo_active(iface, geo)


def _policy_hosts(client_policy: dict, key: str) -> list[str]:
    raw = client_policy.get(key)
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        host = str(item or "").strip().split("/", 1)[0].strip()
        if host and host not in out:
            out.append(host)
    return out


def render_client_steering_extras(
    *,
    global_georouting: bool,
    bypass_hosts: list[str],
    force_hosts: list[str],
    skip_iif: list[str],
    endpoint_guard: str,
    mark_hex: str,
    tproxy_port: int,
) -> str:
    lines: list[str] = []
    guard = (endpoint_guard + " ").strip()
    if guard:
        guard = guard + " "
    skip = " ".join(skip_iif)
    for host in bypass_hosts:
        lines.append(f"    ip saddr {host} return")
    if global_georouting:
        catch = (
            f"    {skip} fib daddr type != local meta l4proto {{ tcp, udp }} th dport != 53 "
            f"{guard}counter meta mark set {mark_hex} tproxy ip to 127.0.0.1:{tproxy_port}"
        )
        lines.append(catch)
    else:
        for host in force_hosts:
            lines.append(
                f"    ip saddr {host} {skip} fib daddr type != local meta l4proto {{ tcp, udp }} "
                f"th dport != 53 {guard}counter meta mark set {mark_hex} tproxy ip to 127.0.0.1:{tproxy_port}"
            )
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def build_lists(geo: dict) -> dict[str, list[str]]:
    lists = geo.get("lists", {}) if isinstance(geo.get("lists"), dict) else {}
    ip_include = collect_ready("ip", geo, IP_CACHE, normalize_cidrs)
    for cidr in normalize_cidrs(str(lists.get("ipInclude", ""))):
        if cidr not in ip_include:
            ip_include.append(cidr)
    ip_exclude = normalize_cidrs(str(lists.get("ipExclude", "")))
    exclude_domains = set(normalize_domains(str(lists.get("domainExclude", ""))))
    domains = []
    seen: set[str] = set()
    for name in collect_ready("domain", geo, DOMAIN_CACHE, normalize_domains) + normalize_domains(
        str(lists.get("domainInclude", ""))
    ):
        if name in exclude_domains or name in seen:
            continue
        seen.add(name)
        domains.append(name)
    return {
        "ip_include": ip_include,
        "ip_exclude": ip_exclude,
        "domains": domains,
    }


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def render_config(iface: dict, geo: dict, env: dict[str, str], lists: dict[str, list[str]], endpoints: list[str]) -> str:
    target = str(geo.get("target", "tunnel") or "tunnel").strip().lower()
    if target not in ("tunnel", "egress"):
        target = "tunnel"
    listed = "TUNNEL" if target == "tunnel" else "EGRESS"
    default = "EGRESS" if target == "tunnel" else "TUNNEL"
    egress_dev = str(iface.get("egress_dev") or env.get("EGRESS_DEV") or "eth0").strip() or "eth0"
    tunnel_if = resolve_tunnel_iface(env)
    ip_mode = bool(geo.get("ipMode"))
    domain_mode = bool(geo.get("domainMode"))

    lines = [
        "# Generated by awg-uplink-mihomo-apply.py. Do not edit.",
        f"tproxy-port: {TPROXY_PORT}",
        "allow-lan: true",
        "bind-address: '*'",
        "mode: rule",
        "log-level: warning",
        "ipv6: false",
        f"routing-mark: {MARK_OUT_DEC}",
        "find-process-mode: off",
        "sniffer:",
        "  enable: true",
        "  force-dns-mapping: true",
        "  parse-pure-ip: true",
        "  override-destination: false",
        "  sniff:",
        "    HTTP:",
        "      ports: [80, 8080-8880]",
        "    TLS:",
        "      ports: [443, 8443]",
        "    QUIC:",
        "      ports: [443, 8443]",
        "dns:",
        "  enable: true",
        f"  listen: 0.0.0.0:{DNS_PORT}",
        "  ipv6: false",
        "  enhanced-mode: redir-host",
        "  default-nameserver:",
        "    - 77.88.8.8",
        "  nameserver:",
        "    - 127.0.0.1",
        "proxies:",
        "  - name: EGRESS",
        "    type: direct",
        f"    interface-name: {egress_dev}",
        f"    routing-mark: {MARK_OUT_DEC}",
        "  - name: TUNNEL",
        "    type: direct",
        f"    interface-name: {tunnel_if}",
        f"    routing-mark: {MARK_OUT_DEC}",
        "rule-providers:",
    ]
    if ip_mode:
        lines += [
            "  geo-ip-include:",
            "    type: file",
            "    behavior: ipcidr",
            "    format: text",
            "    path: ./geo-ip-include.list",
            "  geo-ip-exclude:",
            "    type: file",
            "    behavior: ipcidr",
            "    format: text",
            "    path: ./geo-ip-exclude.list",
        ]
    if domain_mode:
        lines += [
            "  geo-domain:",
            "    type: file",
            "    behavior: domain",
            "    format: text",
            "    path: ./geo-domain.list",
        ]
    lines.append("rules:")
    for ep in endpoints:
        # Tunnel handshake must leave via egress, never be classified into the tunnel.
        lines.append(f"  - IP-CIDR,{ep}/32,EGRESS,no-resolve")
    if domain_mode:
        lines.append(f"  - RULE-SET,geo-domain,{listed}")
    if ip_mode:
        lines.append(f"  - RULE-SET,geo-ip-exclude,{default},no-resolve")
        lines.append(f"  - RULE-SET,geo-ip-include,{listed},no-resolve")
    # Keep LAN and the host itself off the geo outbounds after list matches.
    lines.append("  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve")
    lines.append("  - IP-CIDR,10.0.0.0/8,DIRECT,no-resolve")
    lines.append("  - IP-CIDR,172.16.0.0/12,DIRECT,no-resolve")
    lines.append("  - IP-CIDR,192.168.0.0/16,DIRECT,no-resolve")
    lines.append("  - IP-CIDR,169.254.0.0/16,DIRECT,no-resolve")
    lines.append(f"  - MATCH,{default}")
    lines.append("")
    return "\n".join(lines)


def write_runtime_files(home: Path, geo: dict, lists: dict[str, list[str]], config_text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    write_text(home / "config.yaml", config_text)
    if geo.get("ipMode"):
        include = lists["ip_include"] or ["255.255.255.255/32"]
        exclude = lists["ip_exclude"] or ["255.255.255.255/32"]
        write_text(home / "geo-ip-include.list", "\n".join(include) + "\n")
        write_text(home / "geo-ip-exclude.list", "\n".join(exclude) + "\n")
    if geo.get("domainMode"):
        # '+.' means the name and its subdomains, matching the old dnsmasq nftset=/name/ behaviour.
        domains = [f"+.{name}" for name in lists["domains"]] or ["+.invalid"]
        write_text(home / "geo-domain.list", "\n".join(domains) + "\n")


def nft_escape(name: str) -> str:
    return name.replace("\\", "\\\\").replace('"', '\\"')


def safe_iface_name(name: str) -> str:
    name = (name or "").strip()
    if not name or not IFACE_NAME_RE.match(name):
        return ""
    return name


def parse_udp_port(raw: str) -> int | None:
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def amnezia_bridge_names(env: dict[str, str] | None = None) -> list[str]:
    env = env or {}
    names: list[str] = []

    def add(name: str) -> None:
        iface = safe_iface_name(name)
        if iface and iface not in names:
            names.append(iface)

    add(env.get("DOCKER_MARK_IN", "") or os.environ.get("DOCKER_MARK_IN", ""))
    try:
        for path in sorted(Path("/sys/class/net").glob("amn*")):
            tail = path.name[3:]
            if tail.isdigit() and (path / "bridge").is_dir():
                add(path.name)
    except OSError:
        pass
    if not names:
        add("amn0")
    return names


def published_amnezia_udp_ports(env: dict[str, str] | None = None) -> list[int]:
    env = env or {}
    ports: list[int] = []

    def add(port: int | None) -> None:
        if port is not None and port not in ports:
            ports.append(port)

    add(parse_udp_port(env.get("DOCKER_FORCE_PORT", "") or os.environ.get("DOCKER_FORCE_PORT", "")))
    if shutil.which("docker"):
        proc = run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], check=False)
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                name, _, published = line.partition("\t")
                if not AMNEZIA_CONTAINER_RE.match(name.strip().lower()):
                    continue
                for match in re.finditer(r":(\d+)->\d+/udp", published):
                    add(parse_udp_port(match.group(1)))
    add(DEFAULT_AMNEZIA_UDP_PORT)
    return ports


def amnezia_reply_skips(env: dict[str, str] | None = None) -> list[tuple[str, int]]:
    skips: list[tuple[str, int]] = []
    for bridge in amnezia_bridge_names(env):
        for port in published_amnezia_udp_ports(env):
            skips.append((bridge, port))
    return skips


def amnezia_wg_subnet(env: dict[str, str] | None = None) -> str:
    raw = DEFAULT_AMNEZIA_WG_SUBNET
    if env:
        raw = str(env.get("AMNEZIA_WG_SUBNET") or raw).strip() or raw
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        return DEFAULT_AMNEZIA_WG_SUBNET
    if net.version != 4:
        return DEFAULT_AMNEZIA_WG_SUBNET
    return str(net)


def ipv4_host(value: str) -> str:
    text = str(value or "").strip().split("/", 1)[0]
    if re.fullmatch(r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}", text):
        return text
    return ""


def load_access_public_ip() -> str:
    data = load_json(CFG_DIR / "access.json")
    return ipv4_host(str(data.get("public_ip") or ""))


def gateway_service_addrs(
    iface: dict | None = None,
    env: dict[str, str] | None = None,
    *,
    access_public_ip: str = "",
) -> list[str]:
    """Addresses an Amnezia client may use to reach a local gateway service.

    TPROXY prerouting runs before DNAT, so the client ACK still has the public
    destination. After DNAT the same flow is addressed to the local ingress or
    egress IP. Both sides have to bypass TPROXY. Ordinary internet destinations
    are not in this list.
    """
    iface = iface or {}
    env = env or {}
    candidates = [
        access_public_ip or load_access_public_ip(),
        str(iface.get("public_ingress_ip") or ""),
        str(iface.get("public_ip") or ""),
        str(iface.get("ingress_ip") or ""),
        str(iface.get("egress_ip") or ""),
        str(env.get("INGRESS_IP") or ""),
        str(env.get("EGRESS_IP") or ""),
    ]
    found: list[str] = []
    for raw in candidates:
        host = ipv4_host(raw)
        if not host or host.startswith("127.") or host in found:
            continue
        found.append(host)
    return found


def render_wg_gateway_service_skip(subnet: str, addrs: list[str]) -> str:
    """Keep the whole client connection to a gateway address off TPROXY.

    The SYN can be DNATed to the local listener while a later ACK, still
    addressed to the public IP, matches the geo catch-all. Returning only the
    SYN is not enough: the ACK has to return as well.
    """
    net = amnezia_wg_subnet({"AMNEZIA_WG_SUBNET": subnet})
    lines: list[str] = []
    seen: set[str] = set()
    for raw in addrs:
        host = ipv4_host(raw)
        if not host or host in seen:
            continue
        seen.add(host)
        lines.append(f"    ip saddr {net} ip daddr {host} return")
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def render_wg_client_reply_skip(subnet: str) -> str:
    """Return replies destined to the WG client subnet before TPROXY.

    DNS replies from AmneziaDNS use source port 53 and the client's query
    port as destination, so `th dport != 53` still matches them. TCP and
    other UDP replies to the client have the same problem. Match the
    destination subnet, not a single DNS port.
    """
    net = amnezia_wg_subnet({"AMNEZIA_WG_SUBNET": subnet})
    return f"    ip daddr {net} return\n"


def ipv4_in_subnet(addr: str, subnet: str) -> bool:
    try:
        host = ipaddress.ip_address(str(addr or "").strip())
        net = ipaddress.ip_network(amnezia_wg_subnet({"AMNEZIA_WG_SUBNET": subnet}), strict=False)
    except ValueError:
        return False
    return host.version == 4 and host in net


def render_amnezia_reply_skips(skips: list[tuple[str, int]]) -> str:
    lines: list[str] = []
    seen: set[tuple[str, int]] = set()
    for bridge, port in skips:
        iface = safe_iface_name(bridge)
        udp_port = parse_udp_port(str(port))
        if not iface or udp_port is None:
            continue
        key = (iface, udp_port)
        if key in seen:
            continue
        seen.add(key)
        lines.append(f'    iifname "{nft_escape(iface)}" udp sport {udp_port} return')
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def cleanup_legacy() -> None:
    for dec in LEGACY_MARKS:
        for prio in ("72", "78", "88"):
            run(["ip", "rule", "del", "fwmark", dec, "priority", prio], check=False)
        while True:
            proc = run(["ip", "rule", "del", "fwmark", dec], check=False)
            if proc.returncode != 0:
                break
    for family, table in LEGACY_NFT:
        run(["nft", "delete", "table", family, table], check=False)
    try:
        DNSMASQ_GEO.unlink(missing_ok=True)
    except OSError:
        pass
    for table in ("207", "208"):
        run(["ip", "-4", "route", "flush", "table", table], check=False)


def remove_steering() -> None:
    run(["nft", "delete", "table", "ip", NFT_TABLE], check=False)
    run(["ip", "rule", "del", "fwmark", MARK_TPROXY_DEC, "priority", TPROXY_PRIO], check=False)
    while True:
        proc = run(["ip", "rule", "del", "fwmark", MARK_TPROXY_DEC], check=False)
        if proc.returncode != 0:
            break
    run(["ip", "-4", "route", "flush", "table", TPROXY_TABLE], check=False)


def render_steering_rules(
    iface: dict,
    geo: dict,
    endpoints: list[str],
    reply_skips: list[tuple[str, int]] | None = None,
    client_policy: dict | None = None,
    env: dict[str, str] | None = None,
    gateway_addrs: list[str] | None = None,
) -> str:
    egress = nft_escape(str(iface.get("egress_dev") or "eth0").strip() or "eth0")
    ingress = str(iface.get("ingress_dev") or "").strip()
    skip_iif = [f'iifname != "{egress}"', 'iifname != "lo"']
    if ingress and ingress != str(iface.get("egress_dev") or "").strip():
        skip_iif.append(f'iifname != "{nft_escape(ingress)}"')
    endpoint_guard = " ".join(f"ip daddr != {ip}" for ip in endpoints)
    # Reply mark 0x7784 is set at mangle+5, after this chain. Returning on
    # that mark does not protect the first Amnezia reply, and 0x7785 only
    # covers original destination of the private ingress address.
    amnezia_skips = render_amnezia_reply_skips(
        reply_skips if reply_skips is not None else amnezia_reply_skips()
    )
    # Installed with geo steering. When MASQUERADE is still on, replies go to
    # the container address and this destination does not match. When it is
    # stripped, DNS, TCP, and UDP replies to 10.8.1.0/24 return here.
    wg_reply_skip = render_wg_client_reply_skip(amnezia_wg_subnet(env))
    # Before DNAT the ACK destination is still the public address. Before the
    # catch-all, return that flow so the ACK reaches the local MTProto socket.
    service_addrs = gateway_addrs if gateway_addrs is not None else gateway_service_addrs(iface, env)
    wg_gateway_skip = render_wg_gateway_service_skip(amnezia_wg_subnet(env), service_addrs)
    client_policy = client_policy if client_policy is not None else load_client_policy()
    global_georouting = geo_active(iface, geo)
    steer_all_forward = global_georouting or bool(geo.get("domainMode")) or bool(geo.get("ipMode"))
    bypass_hosts = _policy_hosts(client_policy, "bypass_tproxy_hosts")
    force_hosts = _policy_hosts(client_policy, "force_tproxy_hosts")
    client_extras = render_client_steering_extras(
        global_georouting=steer_all_forward and not force_hosts,
        bypass_hosts=bypass_hosts,
        force_hosts=force_hosts,
        skip_iif=skip_iif,
        endpoint_guard=endpoint_guard,
        mark_hex=MARK_TPROXY_HEX,
        tproxy_port=TPROXY_PORT,
    )
    catch_all = ""
    if not client_extras and steer_all_forward and not force_hosts:
        guard = (endpoint_guard + " ").strip()
        if guard:
            guard = guard + " "
        catch_all = (
            "    "
            + " ".join(skip_iif)
            + " fib daddr type != local meta l4proto { tcp, udp } th dport != 53 "
            + guard
            + f"counter meta mark set {MARK_TPROXY_HEX} tproxy ip to 127.0.0.1:{TPROXY_PORT}\n"
        )
    # redirect is valid only in a nat chain. Putting it in the filter
    # prerouting chain makes nft reject the whole table ("Operation not
    # supported"), so domain mode left every flow on the kernel default.
    dns_chain = ""
    if geo.get("domainMode"):
        dns_chain = (
            "  chain dns_redirect {\n"
            "    type nat hook prerouting priority dstnat; policy accept;\n"
            "    "
            + " ".join(skip_iif)
            + " meta l4proto { tcp, udp } th dport 53 "
            + f"counter redirect to :{DNS_PORT}\n"
            "  }\n"
        )
    return f"""table ip {NFT_TABLE} {{
  chain prerouting {{
    type filter hook prerouting priority mangle; policy accept;
    meta mark {MARK_OUT_HEX} return
    meta mark 0x7784 return
    meta mark 0x7785 return
    meta mark 200 return
{amnezia_skips}{wg_reply_skip}{wg_gateway_skip}{client_extras}    meta mark {MARK_TPROXY_HEX} meta l4proto {{ tcp, udp }} counter tproxy ip to 127.0.0.1:{TPROXY_PORT}
{catch_all}  }}
{dns_chain}  chain output {{
    type route hook output priority mangle; policy accept;
    meta mark {MARK_OUT_HEX} return
    meta mark 200 return
    meta mark 0x7784 return
    meta mark 0x7785 return
    ct direction reply return
    oifname "lo" return
    ip daddr 127.0.0.0/8 return
    meta l4proto {{ tcp, udp }} th dport 53 return
    {endpoint_guard + " " if endpoint_guard else ""}meta l4proto {{ tcp, udp }} ct direction original counter meta mark set {MARK_TPROXY_HEX}
  }}
}}
"""


def src_valid_mark_paths(root: Path | None = None) -> list[Path]:
    base = root if root is not None else SYSCTL_CONF_DIR
    if not base.is_dir():
        return []
    return sorted(path for path in base.glob("*/src_valid_mark") if path.is_file())


def ensure_tproxy_sysctls(root: Path | None = None) -> None:
    """Keep reverse-path checks from using the TPROXY mark.

    Amnezia client forward hits prerouting with the WG client IP (10.8.1.x) when
    the container does not masquerade; host egress docker SNAT to EGRESS_IP runs
    later in POSTROUTING. Then TPROXY sets mark 0x77b1.
    src_valid_mark=1 makes that lookup use table 209, so the SYN never
    reaches mihomo. DNS redirect and ICMP do not take this mark.
    """
    failed: list[str] = []
    for path in src_valid_mark_paths(root):
        try:
            current = path.read_text(encoding="utf-8").strip()
            if current != TPROXY_SRC_VALID_MARK:
                path.write_text(TPROXY_SRC_VALID_MARK + "\n", encoding="utf-8")
        except OSError:
            failed.append(str(path))
    if failed and os.geteuid() == 0:
        raise RuntimeError("cannot set src_valid_mark=0 for TPROXY: " + ", ".join(failed))


def install_steering(
    iface: dict,
    geo: dict,
    endpoints: list[str],
    env: dict[str, str] | None = None,
    client_policy: dict | None = None,
) -> None:
    # Tunnels may have come up first and left src_valid_mark=1.
    ensure_tproxy_sysctls()
    rules = render_steering_rules(
        iface,
        geo,
        endpoints,
        amnezia_reply_skips(env),
        client_policy=client_policy,
        env=env,
    )
    tmp = Path(f"/tmp/awg-mihomo-{os.getpid()}.nft")
    tmp.write_text(rules, encoding="utf-8")
    try:
        run(["nft", "delete", "table", "ip", NFT_TABLE], check=False)
        proc = run(["nft", "-f", str(tmp)], check=False)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "nft apply failed").strip())
    finally:
        tmp.unlink(missing_ok=True)
    run(["ip", "-4", "route", "replace", "local", "0.0.0.0/0", "dev", "lo", "table", TPROXY_TABLE], check=True)
    run(["ip", "rule", "del", "fwmark", MARK_TPROXY_DEC, "priority", TPROXY_PRIO], check=False)
    run(["ip", "rule", "add", "fwmark", MARK_TPROXY_DEC, "table", TPROXY_TABLE, "priority", TPROXY_PRIO], check=True)
    # UFW drops foreign destinations in ufw-not-local before the amn0 allow.
    ensure_firewall_tproxy_input()


def ensure_firewall_tproxy_input() -> None:
    candidates = [
        Path("/usr/local/sbin/awg-uplink-firewall-apply.py"),
        Path(__file__).resolve().parent / "awg-uplink-firewall-apply.py",
    ]
    for script in candidates:
        if script.is_file():
            run([sys.executable, str(script), "--ensure-tproxy-input"], check=False)
            return


def port_open(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.4)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def wait_port(port: int, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.2)
    return False


def stop_service() -> None:
    run(["systemctl", "disable", "--now", SERVICE], check=False)


def start_service() -> None:
    run(["systemctl", "daemon-reload"], check=False)
    run(["systemctl", "enable", SERVICE], check=False)
    proc = run(["systemctl", "restart", SERVICE], check=False)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "mihomo service failed").strip())
    if not wait_port(TPROXY_PORT):
        raise RuntimeError("mihomo tproxy port did not open")


def apply(dry_run: bool = False, home: Path | None = None) -> int:
    home = home or HOME_DIR
    iface = load_json(IFACE_JSON)
    geo = load_json(GEO_JSON)
    env = read_env(IFACE_ENV)
    client_policy = load_client_policy()
    if not mihomo_should_run(iface, geo, client_policy):
        if not dry_run:
            remove_steering()
            stop_service()
            cleanup_legacy()
        print("mihomo geo routing is off")
        return 0

    lists = build_lists(geo)
    endpoints = awg_endpoints(["awg-uplink", "awg-uplink-2", resolve_tunnel_iface(env)])
    config_text = render_config(iface, geo, env, lists, endpoints)
    write_runtime_files(home, geo, lists, config_text)
    if dry_run:
        print(f"wrote {home / 'config.yaml'}")
        return 0

    if not Path(MIHOMO_BIN).is_file():
        raise SystemExit("mihomo binary is missing; run awg-uplink-mihomo-install.sh")
    test = run([MIHOMO_BIN, "-t", "-d", str(home)], check=False)
    if test.returncode != 0:
        raise RuntimeError((test.stderr or test.stdout or "mihomo config test failed").strip())

    # Stop intercepting before restart so a failed start does not blackhole traffic.
    remove_steering()
    cleanup_legacy()
    start_service()
    install_steering(iface, geo, endpoints, env, client_policy=client_policy)
    print("mihomo geo routing applied")
    return 0


def self_test() -> None:
    iface = {"egress_dev": "ens3", "ingress_dev": "ens8"}
    skips = [("amn0", 55424), ("amn1", 41820)]
    domain_rules = render_steering_rules(
        iface,
        {"domainMode": True, "ipMode": False},
        ["203.0.113.9"],
        skips,
        gateway_addrs=["168.222.192.214", "192.168.0.84"],
    )
    ip_rules = render_steering_rules(
        iface,
        {"domainMode": False, "ipMode": True},
        [],
        [("amn0", 55424)],
        gateway_addrs=["168.222.192.214", "192.168.0.84"],
    )
    prerouting = domain_rules.split("chain prerouting {", 1)[1].split("chain dns_redirect {", 1)[0]
    skip_amn0 = 'iifname "amn0" udp sport 55424 return'
    skip_amn1 = 'iifname "amn1" udp sport 41820 return'
    marked_tproxy = f"meta mark {MARK_TPROXY_HEX} meta l4proto {{ tcp, udp }} counter tproxy ip to 127.0.0.1:{TPROXY_PORT}"
    catch_all = (
        'iifname != "ens3" iifname != "lo" iifname != "ens8" fib daddr type != local '
        "meta l4proto { tcp, udp } th dport != 53 ip daddr != 203.0.113.9 "
        f"counter meta mark set {MARK_TPROXY_HEX} tproxy ip to 127.0.0.1:{TPROXY_PORT}"
    )
    wg_reply_skip = "ip daddr 10.8.1.0/24 return"
    wg_gateway_skip = "ip saddr 10.8.1.0/24 ip daddr 168.222.192.214 return"
    wg_dnat_skip = "ip saddr 10.8.1.0/24 ip daddr 192.168.0.84 return"
    assert skip_amn0 in prerouting
    assert skip_amn1 in prerouting
    assert wg_reply_skip in prerouting
    assert marked_tproxy in prerouting
    assert catch_all in prerouting
    assert prerouting.index(skip_amn0) < prerouting.index(marked_tproxy)
    assert prerouting.index(skip_amn1) < prerouting.index(catch_all)
    assert prerouting.index("meta mark 0x7784 return") < prerouting.index(skip_amn0)
    assert prerouting.index(skip_amn0) < prerouting.index(wg_reply_skip)
    assert prerouting.index(wg_reply_skip) < prerouting.index(catch_all)
    assert prerouting.index(wg_reply_skip) < prerouting.index(marked_tproxy)
    # Common/geo ACK to the public MTProto address must return before TPROXY.
    # The public address is still the destination because this chain runs
    # before DNAT. The local DNAT target is skipped too, for the same flow
    # after the destination rewrite.
    assert wg_gateway_skip in prerouting
    assert wg_dnat_skip in prerouting
    assert prerouting.index(wg_gateway_skip) < prerouting.index(catch_all)
    assert prerouting.index(wg_dnat_skip) < prerouting.index(catch_all)
    assert prerouting.index(wg_gateway_skip) < prerouting.index(marked_tproxy)
    assert "ip saddr 10.8.1.0/24 ip daddr 1.1.1.1 return" not in prerouting
    assert "ip saddr 10.8.1.0/24 return" not in prerouting
    assert gateway_service_addrs(
        {"ingress_ip": "192.168.0.84", "egress_ip": "192.168.0.109"},
        {"INGRESS_IP": "192.168.0.84", "EGRESS_IP": "192.168.0.109"},
        access_public_ip="168.222.192.214",
    ) == ["168.222.192.214", "192.168.0.84", "192.168.0.109"]
    assert "1.1.1.1" not in gateway_service_addrs(
        {"ingress_ip": "192.168.0.84"},
        {},
        access_public_ip="168.222.192.214",
    )
    assert render_wg_gateway_service_skip("10.8.1.0/24; drop", ["168.222.192.214", "1.1.1.1; drop"]) == (
        "    ip saddr 10.8.1.0/24 ip daddr 168.222.192.214 return\n"
    )
    # Live tunnel DNS failure: reply is 172.29.172.254:53 -> 10.8.1.1:<query port>.
    # Catch-all matches because the destination port is not 53. The reply skip
    # is by destination subnet, so TCP and other UDP replies match too.
    assert ipv4_in_subnet("10.8.1.1", DEFAULT_AMNEZIA_WG_SUBNET)
    assert not ipv4_in_subnet("172.29.172.254", DEFAULT_AMNEZIA_WG_SUBNET)
    assert not ipv4_in_subnet("1.1.1.1", DEFAULT_AMNEZIA_WG_SUBNET)
    tunnel_rules = render_steering_rules(
        iface,
        {"domainMode": True, "ipMode": False},
        ["203.0.113.9"],
        [("amn0", 55424)],
        client_policy={"bypass_tproxy_hosts": ["10.8.1.1"], "force_tproxy_hosts": []},
        gateway_addrs=["168.222.192.214", "192.168.0.84"],
    )
    tunnel_pre = tunnel_rules.split("chain prerouting {", 1)[1].split("chain dns_redirect {", 1)[0]
    assert "ip saddr 10.8.1.1 return" in tunnel_pre
    assert wg_reply_skip in tunnel_pre
    assert tunnel_pre.index(wg_reply_skip) < tunnel_pre.index("th dport != 53")
    assert "udp sport 53" not in tunnel_pre
    assert render_wg_client_reply_skip("10.8.1.0/24; drop") == "    ip daddr 10.8.1.0/24 return\n"
    assert wg_reply_skip in ip_rules
    assert "chain dns_redirect {" in domain_rules
    assert "type nat hook prerouting priority dstnat; policy accept;" in domain_rules
    assert f"redirect to :{DNS_PORT}" in domain_rules
    assert "th dport 53" in domain_rules.split("chain dns_redirect {", 1)[1]
    assert "redirect" not in prerouting
    assert skip_amn0 not in domain_rules.split("chain dns_redirect {", 1)[1]
    assert "chain dns_redirect {" not in ip_rules
    assert skip_amn0 in ip_rules
    assert 'iifname != "ens8"' in ip_rules
    assert f"tproxy ip to 127.0.0.1:{TPROXY_PORT}" in ip_rules
    assert render_amnezia_reply_skips([("amn0; drop", 55424), ("amn0", 0)]) == ""
    # Ordinary and listed Amnezia client TCP still match the catch-all TPROXY.
    # Returning the whole bridge would skip geo classification.
    assert 'iifname "amn0" return' not in prerouting
    assert 'iifname "amn0" meta l4proto' not in prerouting
    assert catch_all in prerouting
    force_rules = render_steering_rules(
        iface,
        {"domainMode": False, "ipMode": False},
        [],
        [("amn0", 55424)],
        client_policy={"bypass_tproxy_hosts": [], "force_tproxy_hosts": ["10.8.1.3"]},
        gateway_addrs=["168.222.192.214", "192.168.0.84"],
    )
    force_pre = force_rules.split("chain prerouting {", 1)[1].split("chain output {", 1)[0]
    force_tproxy = "ip saddr 10.8.1.3"
    assert wg_gateway_skip in force_pre
    assert force_pre.index(wg_gateway_skip) < force_pre.index(force_tproxy)
    assert "ip daddr 1.1.1.1 return" not in force_pre
    # Manual include/exclude: a bare IPv4 is one host. Domain, URL, and IPv6 stay out.
    assert normalize_cidrs("34.160.111.145\n") == ["34.160.111.145/32"]
    assert normalize_cidrs("198.51.100.0/24\n198.51.100.10/32\n") == [
        "198.51.100.0/24",
        "198.51.100.10/32",
    ]
    assert normalize_cidrs("34.160.111.145\n34.160.111.145/32\n") == ["34.160.111.145/32"]
    assert normalize_cidrs(
        "ipinfo.io\nhttps://ipinfo.io/json\n2001:db8::1\n2001:db8::1/128\n256.1.1.1\n"
    ) == []
    built = build_lists(
        {
            "lists": {
                "ipInclude": "34.160.111.145\nipinfo.io\n",
                "ipExclude": "203.0.113.8\n",
            }
        }
    )
    assert "34.160.111.145/32" in built["ip_include"]
    assert "ipinfo.io" not in built["ip_include"]
    assert built["ip_exclude"] == ["203.0.113.8/32"]
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"awg-tproxy-sysctl-{os.getpid()}"
    try:
        for name in ("all", "default", "lo", "amn0"):
            iface_dir = tmp / name
            iface_dir.mkdir(parents=True, exist_ok=True)
            (iface_dir / "src_valid_mark").write_text("1\n", encoding="utf-8")
        ensure_tproxy_sysctls(tmp)
        for name in ("all", "default", "lo", "amn0"):
            assert (tmp / name / "src_valid_mark").read_text(encoding="utf-8").strip() == TPROXY_SRC_VALID_MARK
        assert src_valid_mark_paths(tmp / "missing") == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test ok")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--home", default="")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    home = Path(args.home) if args.home else HOME_DIR
    try:
        raise SystemExit(apply(dry_run=args.dry_run, home=home))
    except Exception as ex:
        print(f"awg-uplink-mihomo-apply: {ex}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
