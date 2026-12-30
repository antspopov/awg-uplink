#!/usr/bin/env python3
"""Generate mihomo config from existing geo lists and steer traffic with TPROXY.

Keeps kernel AmneziaWG, tables 200-208, MTProto mark 200, and Docker/ingress marks.
Does not replace the kernel tunnel with mihomo userspace AmneziaWG.
"""
from __future__ import annotations

import argparse
import hashlib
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


def normalize_cidrs(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not re.match(r"^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$", line):
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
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


def install_steering(iface: dict, geo: dict, endpoints: list[str]) -> None:
    egress = nft_escape(str(iface.get("egress_dev") or "eth0").strip() or "eth0")
    ingress = str(iface.get("ingress_dev") or "").strip()
    skip_iif = [f'iifname != "{egress}"', 'iifname != "lo"']
    if ingress and ingress != str(iface.get("egress_dev") or "").strip():
        skip_iif.append(f'iifname != "{nft_escape(ingress)}"')
    endpoint_guard = " ".join(f"ip daddr != {ip}" for ip in endpoints)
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
    rules = f"""table ip {NFT_TABLE} {{
  chain prerouting {{
    type filter hook prerouting priority mangle; policy accept;
    meta mark {MARK_OUT_HEX} return
    meta mark 0x7784 return
    meta mark 0x7785 return
    meta mark 200 return
    meta mark {MARK_TPROXY_HEX} meta l4proto {{ tcp, udp }} counter tproxy ip to 127.0.0.1:{TPROXY_PORT}
    {" ".join(skip_iif)} fib daddr type != local meta l4proto {{ tcp, udp }} th dport != 53 {endpoint_guard} counter meta mark set {MARK_TPROXY_HEX} tproxy ip to 127.0.0.1:{TPROXY_PORT}
  }}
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
    if not geo_active(iface, geo):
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
    install_steering(iface, geo, endpoints)
    print("mihomo geo routing applied")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", default="")
    args = parser.parse_args()
    home = Path(args.home) if args.home else HOME_DIR
    try:
        raise SystemExit(apply(dry_run=args.dry_run, home=home))
    except Exception as ex:
        print(f"awg-uplink-mihomo-apply: {ex}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
