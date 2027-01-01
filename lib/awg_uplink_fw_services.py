#!/usr/bin/env python3
"""Службы файрвола панели: порты, замки ingress и списки для UFW."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

def cfg_dir() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))


def webui_env_path() -> Path:
    return cfg_dir() / "webui.env"


def mtproto_config_path() -> Path:
    return Path(os.environ.get("AWG_MTPROTO_CONFIG", "/opt/mtproto-proxy/config.toml"))

DEFAULT_HTTP_PORT = 80
DEFAULT_PANEL_BEFORE_MTPROTO = 443
DEFAULT_PANEL_AFTER_MTPROTO = 5000
DEFAULT_MTPROTO_PORT = 443
DEFAULT_NTFY_PORT = 5001
DEFAULT_SSH_PORT = 22

SERVICE_IDS = ("http", "mtproto", "panel", "notifications", "ssh")
SERVICE_LABELS = {
    "http": "HTTP",
    "mtproto": "MTProto",
    "panel": "Панель",
    "notifications": "Уведомления",
    "ssh": "SSH",
}


def read_env_value(key: str, path: Path | None = None) -> str:
    raw = (os.environ.get(key) or "").strip()
    if raw:
        return raw
    env_path = path or webui_env_path()
    if not env_path.exists():
        return ""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    found = ""
    prefix = key + "="
    for line in lines:
        text = line.strip()
        if text.startswith(prefix):
            found = text.split("=", 1)[1].strip().strip('"').strip("'")
    return found


def _port(raw, default: int) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    if 1 <= n <= 65535:
        return n
    return default


def mtproto_installed() -> bool:
    flag = (os.environ.get("AWG_MTPROTO_INSTALLED") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return mtproto_config_path().is_file()


def letsencrypt_http01_required() -> bool:
    mode = read_env_value("AWG_UI_TLS_MODE").lower()
    domain = read_env_value("AWG_UI_DOMAIN")
    if mode in ("letsencrypt", "le"):
        return True
    access = cfg_dir() / "access.json"
    if access.exists():
        try:
            data = json.loads(access.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if isinstance(data, dict) and str(data.get("domain") or "").strip():
            tls = str(data.get("tls_mode") or mode or "").strip().lower()
            if tls in ("", "letsencrypt", "le"):
                return True
    return bool(domain) and mode in ("letsencrypt", "le")


def stored_panel_port_after_mtproto() -> int:
    return _port(read_env_value("AWG_UI_MASK_PORT"), DEFAULT_PANEL_AFTER_MTPROTO)


def panel_https_port() -> int:
    override = read_env_value("AWG_UI_PANEL_PORT")
    if override:
        return _port(override, DEFAULT_PANEL_BEFORE_MTPROTO)
    if mtproto_installed():
        return stored_panel_port_after_mtproto()
    return DEFAULT_PANEL_BEFORE_MTPROTO


def ntfy_port() -> int:
    return _port(read_env_value("AWG_UI_NTFY_PORT"), DEFAULT_NTFY_PORT)


def mtproto_public_port() -> int:
    path = mtproto_config_path()
    if not path.is_file():
        return DEFAULT_MTPROTO_PORT
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return DEFAULT_MTPROTO_PORT
    in_server = False
    public_port = 0
    port = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_server = stripped == "[server]"
            continue
        if not in_server or "=" not in stripped or stripped.startswith("#"):
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key == "public_port":
            public_port = _port(value, 0)
        elif key == "port":
            port = _port(value, 0)
    return public_port or port or DEFAULT_MTPROTO_PORT


def ssh_port() -> int:
    port = DEFAULT_SSH_PORT
    files = [Path("/etc/ssh/sshd_config")]
    drop = Path("/etc/ssh/sshd_config.d")
    if drop.is_dir():
        files.extend(sorted(drop.glob("*.conf")))
    override = Path(os.environ.get("AWG_SSH_PORT_FILE", "") or "")
    if str(override):
        files.append(override)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            raw = line.split("#", 1)[0].strip()
            parts = raw.split()
            if len(parts) >= 2 and parts[0].lower() == "port" and parts[1].isdigit():
                value = int(parts[1])
                if 1 <= value <= 65535:
                    port = value
    env_port = (os.environ.get("AWG_SSH_PORT") or "").strip()
    if env_port.isdigit():
        port = _port(env_port, port)
    return port


def service_ports() -> dict[str, int]:
    return {
        "http": DEFAULT_HTTP_PORT,
        "mtproto": mtproto_public_port() if mtproto_installed() else DEFAULT_MTPROTO_PORT,
        "panel": panel_https_port(),
        "notifications": ntfy_port(),
        "ssh": ssh_port(),
    }


def locked_ingress(service_id: str) -> bool:
    if service_id == "panel":
        return True
    if service_id == "http":
        return letsencrypt_http01_required()
    if service_id == "mtproto":
        return mtproto_installed()
    return False


def locked_egress(service_id: str) -> bool:
    """На egress службы по умолчанию выключены, но оператор может их включить."""
    return False


def port_editable(service_id: str) -> bool:
    if service_id == "http":
        return False
    if service_id == "panel":
        return mtproto_installed()
    if service_id == "mtproto":
        return mtproto_installed()
    return service_id in ("notifications", "ssh")


def default_service_switches() -> dict[str, dict[str, bool]]:
    installed = mtproto_installed()
    return {
        "http": {"ingress": True, "egress": False},
        "mtproto": {"ingress": installed, "egress": False},
        "panel": {"ingress": True, "egress": False},
        "notifications": {"ingress": True, "egress": False},
        "ssh": {"ingress": True, "egress": False},
    }


def _as_bool(val, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off", "")
    return default


def _parse_ports(val) -> list[int]:
    if isinstance(val, list):
        items = val
    elif isinstance(val, str):
        items = re.split(r"[\s,;]+", val.strip())
    else:
        return []
    out: list[int] = []
    for item in items:
        if item == "" or item is None:
            continue
        try:
            n = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 65535:
            out.append(n)
    return sorted(set(out))


def known_service_port_set(ports: dict[str, int] | None = None) -> set[int]:
    current = ports or service_ports()
    known = set(current.values())
    known.update(
        {
            DEFAULT_HTTP_PORT,
            DEFAULT_PANEL_BEFORE_MTPROTO,
            DEFAULT_PANEL_AFTER_MTPROTO,
            DEFAULT_MTPROTO_PORT,
            DEFAULT_NTFY_PORT,
            DEFAULT_SSH_PORT,
            stored_panel_port_after_mtproto(),
            ntfy_port(),
            ssh_port(),
        }
    )
    return known


def migrate_services_from_lists(fw: dict | None) -> dict:
    data = fw if isinstance(fw, dict) else {}
    ports = service_ports()
    switches = default_service_switches()
    saved = data.get("services") if isinstance(data.get("services"), dict) else {}
    eg = _parse_ports(data.get("egress_tcp_ports"))
    ing = _parse_ports(data.get("ingress_tcp_ports"))
    if saved:
        for sid in SERVICE_IDS:
            row = saved.get(sid) if isinstance(saved.get(sid), dict) else {}
            switches[sid]["ingress"] = _as_bool(row.get("ingress"), switches[sid]["ingress"])
            switches[sid]["egress"] = _as_bool(row.get("egress"), switches[sid]["egress"])
    else:
        # Старые списки: порт в списке значит служба была открыта на этой стороне.
        if eg or ing:
            switches["ssh"]["ingress"] = ports["ssh"] in ing or ports["ssh"] in eg or not ing
            switches["ssh"]["egress"] = ports["ssh"] in eg
            switches["notifications"]["ingress"] = True
            switches["http"]["ingress"] = True
            switches["panel"]["ingress"] = True
            switches["mtproto"]["ingress"] = mtproto_installed()
    return apply_service_locks({"services": {sid: dict(switches[sid]) for sid in SERVICE_IDS}})["services"]


def extra_ports_from_firewall(fw: dict | None) -> tuple[list[int], list[int]]:
    data = fw if isinstance(fw, dict) else {}
    known = known_service_port_set()
    if "extra_egress_tcp_ports" in data or "extra_ingress_tcp_ports" in data:
        eg = [p for p in _parse_ports(data.get("extra_egress_tcp_ports")) if p not in known]
        ing = [p for p in _parse_ports(data.get("extra_ingress_tcp_ports")) if p not in known]
        return eg, ing
    eg = [p for p in _parse_ports(data.get("egress_tcp_ports")) if p not in known]
    ing = [p for p in _parse_ports(data.get("ingress_tcp_ports")) if p not in known]
    return eg, ing


def apply_service_locks(fw: dict) -> dict:
    out = dict(fw) if isinstance(fw, dict) else {}
    services = {}
    raw = out.get("services") if isinstance(out.get("services"), dict) else {}
    defaults = default_service_switches()
    for sid in SERVICE_IDS:
        row = raw.get(sid) if isinstance(raw.get(sid), dict) else {}
        ingress = _as_bool(row.get("ingress"), defaults[sid]["ingress"])
        egress = _as_bool(row.get("egress"), defaults[sid]["egress"])
        if sid == "panel" or (sid == "http" and letsencrypt_http01_required()) or (
            sid == "mtproto" and mtproto_installed()
        ):
            ingress = True
        if sid == "mtproto" and not mtproto_installed():
            ingress = False
        services[sid] = {"ingress": ingress, "egress": egress}
    out["services"] = services
    return out


def enabled_service_ports(services: dict, side: str) -> list[int]:
    ports = service_ports()
    out = []
    for sid in SERVICE_IDS:
        row = services.get(sid) if isinstance(services.get(sid), dict) else {}
        if row.get(side):
            out.append(ports[sid])
    return sorted(set(out))


def compose_firewall(fw: dict | None, *, enabled: bool | None = None) -> dict:
    data = dict(fw) if isinstance(fw, dict) else {}
    services = migrate_services_from_lists(data)
    locked = apply_service_locks({"services": services})
    extra_eg, extra_ing = extra_ports_from_firewall(data)
    known = known_service_port_set()
    extra_eg = [p for p in extra_eg if p not in known]
    extra_ing = [p for p in extra_ing if p not in known]
    eg = sorted(set(enabled_service_ports(locked["services"], "egress")) | set(extra_eg))
    ing = sorted(set(enabled_service_ports(locked["services"], "ingress")) | set(extra_ing))
    flag = data.get("enabled", True) if enabled is None else enabled
    return {
        "enabled": _as_bool(flag, True),
        "services": locked["services"],
        "extra_egress_tcp_ports": extra_eg,
        "extra_ingress_tcp_ports": extra_ing,
        "egress_tcp_ports": eg,
        "ingress_tcp_ports": ing,
    }


def reserved_tcp_ports() -> list[int]:
    """Порты, которые нельзя закрыть на стороне входа."""
    ports = service_ports()
    reserved = {ports["panel"]}
    if letsencrypt_http01_required():
        reserved.add(ports["http"])
    if mtproto_installed():
        reserved.add(ports["mtproto"])
    elif ports["panel"] != DEFAULT_PANEL_BEFORE_MTPROTO:
        # Панель уже ушла с 443, а MTProto ещё не занял этот порт.
        reserved.add(DEFAULT_PANEL_BEFORE_MTPROTO)
    return sorted(reserved)


def panel_closed_session_ports() -> list[int]:
    ports = {panel_https_port(), stored_panel_port_after_mtproto(), DEFAULT_PANEL_BEFORE_MTPROTO}
    if mtproto_installed():
        ports.add(mtproto_public_port())
    ports.add(ntfy_port())
    ports.add(DEFAULT_HTTP_PORT)
    return sorted(ports)


def listening_tcp_ports() -> set[int]:
    found: set[int] = set()
    try:
        proc = subprocess.run(["ss", "-lntH"], capture_output=True, text=True, timeout=5)
    except Exception:
        return found
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        if local.startswith("["):
            m = re.search(r"\]:(\d+)$", local)
        else:
            m = re.search(r":(\d+)$", local)
        if not m:
            continue
        found.add(int(m.group(1)))
    return found


def unit_active(name: str) -> bool:
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", name],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return (proc.stdout or "").strip() == "active"


def service_running(service_id: str, ports: dict[str, int] | None = None) -> bool:
    current = ports or service_ports()
    listening = listening_tcp_ports()
    port = current[service_id]
    if service_id == "http":
        return unit_active("nginx") and port in listening
    if service_id == "panel":
        return unit_active("nginx") and port in listening and 8080 in listening
    if service_id == "notifications":
        ntfy_on = unit_active("ntfy") or unit_active("ntfy.service")
        return ntfy_on and unit_active("nginx") and port in listening
    if service_id == "mtproto":
        if not mtproto_installed():
            return False
        return (unit_active("mtproto-proxy") or unit_active("mtproto-proxy.service")) and port in listening
    if service_id == "ssh":
        ssh_on = unit_active("ssh") or unit_active("sshd") or unit_active("ssh.socket")
        return ssh_on and port in listening
    return port in listening


def firewall_payload(fw: dict | None, *, split: bool, fw_enabled: bool = True) -> dict:
    composed = compose_firewall(fw)
    ports = service_ports()
    apply_on = "ingress" if split else "egress"
    rows = []
    for sid in SERVICE_IDS:
        row = composed["services"][sid]
        running = service_running(sid, ports)
        open_ing = (not fw_enabled) or bool(row["ingress"] if split else row["ingress"] or row["egress"])
        open_eg = (not fw_enabled) or bool(row["egress"] if split else row["ingress"] or row["egress"])
        if not split:
            open_ing = open_eg
        status = []
        if open_ing and not running:
            status.append("порт открыт, служба не запущена")
        elif running and not open_ing:
            status.append("запущена, снаружи закрыта")
        rows.append(
            {
                "id": sid,
                "label": SERVICE_LABELS[sid],
                "port": ports[sid],
                "ingress": bool(row["ingress"]),
                "egress": bool(row["egress"]),
                "ingress_locked": locked_ingress(sid) or (sid == "mtproto" and not mtproto_installed()),
                "egress_locked": locked_egress(sid),
                "port_editable": port_editable(sid),
                "running": running,
                "open_ingress": open_ing,
                "open_egress": open_eg,
                "status": "; ".join(status),
            }
        )
    composed["service_rows"] = rows
    composed["reserved_tcp_ports"] = reserved_tcp_ports()
    composed["reserved_apply_on"] = apply_on
    composed["panel_port"] = ports["panel"]
    composed["mtproto_installed"] = mtproto_installed()
    composed["letsencrypt_http01"] = letsencrypt_http01_required()
    return composed


def self_test() -> None:
    os.environ["AWG_MTPROTO_INSTALLED"] = "0"
    os.environ["AWG_UI_TLS_MODE"] = "letsencrypt"
    os.environ["AWG_UI_MASK_PORT"] = "5000"
    os.environ["AWG_UI_NTFY_PORT"] = "5001"
    os.environ["AWG_SSH_PORT"] = "22"
    assert panel_https_port() == 443
    assert reserved_tcp_ports() == [80, 443]
    fw = compose_firewall(
        {"enabled": True, "egress_tcp_ports": [22, 2200], "ingress_tcp_ports": [22, 80, 443, 5000, 5001, 2201]}
    )
    assert fw["extra_egress_tcp_ports"] == [2200]
    assert fw["extra_ingress_tcp_ports"] == [2201]
    assert 5000 not in fw["ingress_tcp_ports"]
    assert 443 in fw["ingress_tcp_ports"]
    assert fw["services"]["panel"]["ingress"] is True
    assert fw["services"]["panel"]["egress"] is False
    assert fw["services"]["ssh"]["egress"] is True
    assert locked_egress("panel") is False
    assert locked_egress("http") is False
    assert locked_egress("mtproto") is False
    assert locked_egress("notifications") is False
    assert locked_egress("ssh") is False
    os.environ["AWG_MTPROTO_INSTALLED"] = "1"
    assert panel_https_port() == 5000
    assert reserved_tcp_ports() == [80, 443, 5000]
    fw = compose_firewall({"services": fw["services"], "extra_ingress_tcp_ports": [2201], "extra_egress_tcp_ports": [2200]})
    assert 5000 in fw["ingress_tcp_ports"]
    assert fw["services"]["mtproto"]["ingress"] is True
    locked = apply_service_locks(
        {"services": {"panel": {"ingress": False, "egress": True}, "http": {"ingress": False, "egress": True}}}
    )
    assert locked["services"]["panel"]["ingress"] is True
    assert locked["services"]["http"]["ingress"] is True
    assert locked["services"]["panel"]["egress"] is True
    assert locked["services"]["http"]["egress"] is True
    opened = compose_firewall(
        {
            "services": {
                "http": {"ingress": True, "egress": True},
                "mtproto": {"ingress": False, "egress": True},
                "panel": {"ingress": True, "egress": True},
                "notifications": {"ingress": True, "egress": True},
                "ssh": {"ingress": True, "egress": True},
            }
        }
    )
    assert set(opened["egress_tcp_ports"]) >= {22, 80, 443, 5000, 5001}
    payload = firewall_payload(
        {"services": fw["services"], "extra_ingress_tcp_ports": [2201], "extra_egress_tcp_ports": [2200]},
        split=True,
    )
    mt_row = next(row for row in payload["service_rows"] if row["id"] == "mtproto")
    assert str(mt_row.get("status") or "") in ("", "порт открыт, служба не запущена", "запущена, снаружи закрыта")
    print("self-test ok")


if __name__ == "__main__":
    self_test()
