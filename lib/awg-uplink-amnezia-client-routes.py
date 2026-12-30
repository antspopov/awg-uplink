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
    ROUTE_COMMON: "Общий (директ)",
    ROUTE_EGRESS: "В egress",
    ROUTE_TUNNEL: "В туннель",
    ROUTE_GEO: "Геомаршрутизация",
}

CLIENT_RULE_PRIO_START = 72
EGRESS_NAT_COMMENT = "awg-amnezia-client-egress-snat"
INGRESS_NAT_COMMENT = "awg-amnezia-client-ingress-snat"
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
    proc = run(["ip", "link", "show", "dev", iface], check=False)
    if proc.returncode != 0 or "UP" not in (proc.stdout or ""):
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
    rules = [item for item in (data.get("IP_RULES") or "").split() if item]
    for spec in rules:
        host, _prio, table = (spec.split(":") + ["", "", ""])[:3]
        if not host or not table:
            continue
        run(["ip", "rule", "del", "from", f"{host}/32", "table", table], check=False)
    snat_specs = [item for item in (data.get("SNAT_RULES") or "").split() if item]
    for spec in snat_specs:
        parts = spec.split(":")
        if len(parts) < 3:
            continue
        host, snat_ip, oif = parts[0], parts[1], parts[2]
        comment = EGRESS_NAT_COMMENT if len(parts) < 4 or parts[3] != "ing" else INGRESS_NAT_COMMENT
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
    state_path.unlink(missing_ok=True)


def apply_kernel(policy: RoutingPolicy, env: dict[str, str]) -> tuple[bool, str]:
    if os.geteuid() != 0:
        return True, "skip kernel (not root)"
    teardown_saved()
    if not policy.overrides:
        write_policy_snapshot(policy)
        return True, "no per-client overrides"

    egress_table = env.get("EGRESS_TABLE", "202")
    tun_table = env.get("TUN_TABLE", "203")
    oif = env.get("EGRESS_DEV", "")
    egress_ip = env.get("EGRESS_IP", "")
    ingress_ip = env.get("INGRESS_IP", "")
    ingress_enabled = env.get("INGRESS_ENABLED", "0") == "1" and ingress_ip and ingress_ip != egress_ip
    ingress_dev = env.get("INGRESS_DEV", oif)

    need_egress_table = bool(policy.egress_rule_hosts)
    need_tun_table = bool(policy.tunnel_rule_hosts)
    if need_egress_table:
        _table_default_egress(env, egress_table)
    if need_tun_table:
        if not _table_default_tunnel(env, tun_table):
            return False, "tunnel override requested but active tunnel is not UP"

    ip_rules: list[str] = []
    snat_rules: list[str] = []
    prio = CLIENT_RULE_PRIO_START
    for host in policy.egress_rule_hosts:
        run(["ip", "rule", "del", "from", f"{host}/32", "table", egress_table], check=False)
        run(
            ["ip", "rule", "add", "from", f"{host}/32", "table", egress_table, "priority", str(prio)],
            check=False,
        )
        ip_rules.append(f"{host}:{prio}:{egress_table}")
        prio += 1
    for host in policy.tunnel_rule_hosts:
        run(["ip", "rule", "del", "from", f"{host}/32", "table", tun_table], check=False)
        run(
            ["ip", "rule", "add", "from", f"{host}/32", "table", tun_table, "priority", str(prio)],
            check=False,
        )
        ip_rules.append(f"{host}:{prio}:{tun_table}")
        prio += 1

    if egress_ip and oif and shutil.which("iptables"):
        for host in policy.egress_rule_hosts + policy.tunnel_rule_hosts:
            spec = f"{host}:{egress_ip}:{oif}:eg"
            snat_rules.append(spec)
            if run(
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
                    egress_ip,
                    "-m",
                    "comment",
                    "--comment",
                    EGRESS_NAT_COMMENT,
                ],
                check=False,
            ).returncode != 0:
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
                        egress_ip,
                        "-m",
                        "comment",
                        "--comment",
                        EGRESS_NAT_COMMENT,
                    ],
                    check=False,
                )
        if ingress_enabled and ingress_dev:
            for host in policy.egress_rule_hosts + policy.tunnel_rule_hosts:
                snat_rules.append(f"{host}:{ingress_ip}:{ingress_dev}:ing")
                if run(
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
                        ingress_dev,
                        "-j",
                        "SNAT",
                        "--to-source",
                        ingress_ip,
                        "-m",
                        "comment",
                        "--comment",
                        INGRESS_NAT_COMMENT,
                    ],
                    check=False,
                ).returncode != 0:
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
                            ingress_dev,
                            "-j",
                            "SNAT",
                            "--to-source",
                            ingress_ip,
                            "-m",
                            "comment",
                            "--comment",
                            INGRESS_NAT_COMMENT,
                        ],
                        check=False,
                    )

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        f"IP_RULES={' '.join(ip_rules)}\nSNAT_RULES={' '.join(snat_rules)}\n",
        encoding="utf-8",
    )
    write_policy_snapshot(policy)
    return True, f"applied {len(policy.overrides)} client override(s)"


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
    assert ROUTE_UI_LABELS[ROUTE_COMMON] == "Общий (директ)"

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
        assert status["containers"][0]["users"][0]["route_label"] == "В egress"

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