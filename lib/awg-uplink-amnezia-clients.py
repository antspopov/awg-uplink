#!/usr/bin/env python3
"""Manage inbound AmneziaWG users in the container files the Amnezia app uses.

Reads and writes /opt/amnezia/awg/{awg0,wg0}.conf and clientsTable inside
amnezia-awg2 and amnezia-awg. Private keys are returned only by create.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import ipaddress
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

CLIENTS_TABLE = "/opt/amnezia/awg/clientsTable"
SERVER_PUB = "/opt/amnezia/awg/wireguard_server_public_key.key"
SERVER_PSK = "/opt/amnezia/awg/wireguard_psk.key"
AMNEZIA_DNS_IP = "172.29.172.254"
def _default_lock_path() -> Path:
    env = os.environ.get("AWG_AMNEZIA_CLIENTS_LOCK", "").strip()
    if env:
        return Path(env)
    preferred = Path("/run/awg-uplink-amnezia-clients.lock")
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        with open(preferred, "a+", encoding="utf-8"):
            pass
        return preferred
    except OSError:
        return Path("/tmp/awg-uplink-amnezia-clients.lock")


LOCK_PATH = _default_lock_path()
NAME_MAX = 64
QR_MAGIC = 1984
QR_CHUNK = 850
FORMAT_VERSION = 1
CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
AWG_SERVER_KEYS = (
    "Jc",
    "Jmin",
    "Jmax",
    "S1",
    "S2",
    "S3",
    "S4",
    "H1",
    "H2",
    "H3",
    "H4",
    "I1",
    "I2",
    "I3",
    "I4",
    "I5",
    "HeaderProtectionKey",
    "ContentPaddingAddition",
    "RekeyAfterTime",
    "RekeyTimeout",
    "RejectAfterTime",
    "KeepaliveTimeout",
    "MaxHandshakeAttempts",
    "RandomTrailers",
    "DisableCookies",
)


def cfg_dir() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))

CONTAINERS = (
    {
        "name": "amnezia-awg2",
        "dialect": "awg2",
        "config": "/opt/amnezia/awg/awg0.conf",
        "bin": "awg",
        "iface": "awg0",
        "quick": "awg-quick",
    },
    {
        "name": "amnezia-awg",
        "dialect": "awg",
        "config": "/opt/amnezia/awg/wg0.conf",
        "bin": "wg",
        "iface": "wg0",
        "quick": "wg-quick",
    },
)

IFACE_KEYS = (
    "Jc",
    "Jmin",
    "Jmax",
    "S1",
    "S2",
    "S3",
    "S4",
    "H1",
    "H2",
    "H3",
    "H4",
    "I1",
    "I2",
    "I3",
    "I4",
    "I5",
    "HeaderProtectionKey",
    "ContentPaddingAddition",
    "RekeyAfterTime",
    "RekeyTimeout",
    "RejectAfterTime",
    "KeepaliveTimeout",
    "MaxHandshakeAttempts",
    "RandomTrailers",
    "DisableCookies",
    "MTU",
    "ListenPort",
    "Address",
)


class AmneziaError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def run(cmd: list[str], *, timeout: float = 30.0, input_text: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=input_text,
        )
    except subprocess.TimeoutExpired as ex:
        return subprocess.CompletedProcess(cmd, 124, _as_text(ex.stdout), _as_text(ex.stderr) or "timeout")


class DockerBackend:
    def container_exists(self, name: str) -> bool:
        if not shutil.which("docker"):
            return False
        p = run(["docker", "inspect", "-f", "{{.Id}}", name], timeout=8.0)
        return p.returncode == 0

    def container_running(self, name: str) -> bool:
        p = run(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=8.0)
        return p.returncode == 0 and (p.stdout or "").strip().lower() == "true"

    def container_image(self, name: str) -> str:
        p = run(["docker", "inspect", "-f", "{{.Config.Image}}", name], timeout=8.0)
        if p.returncode != 0:
            return ""
        return (p.stdout or "").strip()

    def container_on_network(self, name: str, network: str) -> bool:
        p = run(["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", name], timeout=8.0)
        if p.returncode != 0:
            return False
        try:
            networks = json.loads(p.stdout or "{}")
        except json.JSONDecodeError:
            return False
        return isinstance(networks, dict) and network in networks

    def container_version(self, name: str, dialect: str) -> str:
        if not self.container_running(name):
            return ""
        if dialect == "awg2":
            argv = ["awg", "--version"]
        elif dialect == "awg":
            argv = ["wg", "--version"]
        elif dialect == "dns":
            argv = ["unbound", "-V"]
        else:
            return ""
        p = self.exec(name, argv, timeout=8.0)
        text = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        if p.returncode != 0 or not text:
            return ""
        return text.splitlines()[0].strip()[:120]

    def start(self, name: str) -> None:
        p = run(["docker", "start", name], timeout=30.0)
        if p.returncode != 0:
            raise AmneziaError(f"Не удалось запустить контейнер {name}.", 500)

    def read_file(self, name: str, path: str) -> str | None:
        fd, tmp = tempfile.mkstemp(prefix="awg-amn-r-", suffix=".tmp")
        os.close(fd)
        try:
            p = run(["docker", "cp", f"{name}:{path}", tmp], timeout=20.0)
            if p.returncode != 0:
                return None
            return Path(tmp).read_text(encoding="utf-8")
        except Exception:
            return None
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def write_file(self, name: str, path: str, text: str) -> None:
        fd, tmp = tempfile.mkstemp(prefix="awg-amn-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            parent = str(Path(path).parent)
            mk = run(["docker", "exec", name, "mkdir", "-p", parent], timeout=10.0)
            if mk.returncode != 0:
                raise AmneziaError(f"Не удалось подготовить каталог в {name}.", 500)
            cp = run(["docker", "cp", tmp, f"{name}:{path}"], timeout=20.0)
            if cp.returncode != 0:
                raise AmneziaError(f"Не удалось записать файл в контейнер {name}.", 500)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def exec(self, name: str, argv: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess:
        return run(["docker", "exec", name, *argv], timeout=timeout)


def spec_for(name: str) -> dict:
    for item in CONTAINERS:
        if item["name"] == name:
            return item
    raise AmneziaError("Неизвестный контейнер AmneziaVPN.")


def docker_ok(backend: DockerBackend) -> bool:
    if not shutil.which("docker"):
        return False
    p = run(["docker", "info"], timeout=8.0)
    return p.returncode == 0


LOCK_WAIT_SEC = 25.0
SYNC_CONF_PATH = "/tmp/awg-uplink-sync.conf"
SYNC_DROP_KEYS = {
    "address",
    "mtu",
    "dns",
    "table",
    "preup",
    "predown",
    "postup",
    "postdown",
    "saveconfig",
}


@contextmanager
def clients_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+", encoding="utf-8")
    deadline = time.time() + LOCK_WAIT_SEC
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise AmneziaError("Управление пользователями AmneziaVPN занято. Повторите попытку.", 503)
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def parse_kv_line(line: str) -> tuple[str, str] | None:
    raw = line.strip()
    commented = False
    if raw.startswith("#"):
        commented = True
        raw = raw[1:].strip()
    if " = " not in raw:
        return None
    key, val = raw.split(" = ", 1)
    key = key.strip()
    val = val.strip()
    if commented and key not in {"I1", "I2", "I3", "I4", "I5"}:
        return None
    return key, val


AWG31_KEYS = (
    "HeaderProtectionKey",
    "ContentPaddingAddition",
    "RekeyAfterTime",
    "RekeyTimeout",
    "RejectAfterTime",
    "KeepaliveTimeout",
    "MaxHandshakeAttempts",
)
AWG31_ONOFF_KEYS = ("RandomTrailers", "DisableCookies")
SHOW_KEY_MAP = {
    "jc": "Jc",
    "jmin": "Jmin",
    "jmax": "Jmax",
    "s1": "S1",
    "s2": "S2",
    "s3": "S3",
    "s4": "S4",
    "h1": "H1",
    "h2": "H2",
    "h3": "H3",
    "h4": "H4",
    "i1": "I1",
    "i2": "I2",
    "i3": "I3",
    "i4": "I4",
    "i5": "I5",
    "header protection key": "HeaderProtectionKey",
    "content padding addition": "ContentPaddingAddition",
    "rekey after time": "RekeyAfterTime",
    "rekey timeout": "RekeyTimeout",
    "reject after time": "RejectAfterTime",
    "keepalive timeout": "KeepaliveTimeout",
    "max handshake attempts": "MaxHandshakeAttempts",
    "random trailers": "RandomTrailers",
    "disable cookies": "DisableCookies",
}


def iface_value(iface: dict, key: str) -> str:
    if key in iface:
        return str(iface.get(key) or "").strip()
    want = key.lower()
    for raw_key, raw_val in iface.items():
        if str(raw_key).lower() == want:
            return str(raw_val or "").strip()
    return ""


def classify_amnezia_version(iface: dict) -> str:
    """Return 3.1, 2.0, or 1.x from keys read inside the container. Empty if unknown."""
    if not isinstance(iface, dict) or not iface:
        return ""
    if any(iface_value(iface, key) for key in AWG31_KEYS):
        return "3.1"
    for key in AWG31_ONOFF_KEYS:
        val = iface_value(iface, key)
        if val and val.lower() != "off":
            return "3.1"
    has_20 = bool(iface_value(iface, "S3") or iface_value(iface, "S4"))
    if not has_20:
        has_20 = any(iface_value(iface, f"I{i}") for i in range(1, 6))
    if not has_20:
        has_20 = any("-" in iface_value(iface, key) for key in ("H1", "H2", "H3", "H4"))
    if has_20:
        return "2.0"
    if any(iface_value(iface, key) for key in ("Jc", "Jmin", "Jmax", "S1", "S2", "H1", "H2", "H3", "H4")):
        return "1.x"
    return ""


def iface_from_show(text: str) -> dict:
    iface: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("interface:") or line.lower().startswith("peer:"):
            if line.lower().startswith("peer:"):
                break
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        mapped = SHOW_KEY_MAP.get(key.strip().lower())
        if not mapped:
            continue
        value = val.strip()
        if value.lower() in {"(hidden)", "hidden", "(none)", "none"}:
            value = "set" if mapped == "HeaderProtectionKey" else ""
        if value:
            iface[mapped] = value
    return iface


def read_amnezia_version(backend: DockerBackend, spec: dict, conf: str | None, running: bool) -> str:
    if running:
        show = backend.exec(spec["name"], [spec["bin"], "show", spec["iface"]], timeout=8.0)
        if show.returncode == 0:
            live = classify_amnezia_version(iface_from_show(show.stdout or ""))
            if live:
                return live
    if conf:
        return classify_amnezia_version(parse_server_config(conf)["interface"])
    return ""


def parse_server_config(text: str) -> dict:
    iface: dict[str, str] = {}
    peers: list[dict[str, str]] = []
    section = ""
    current: dict[str, str] | None = None
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if current is not None:
                peers.append(current)
                current = None
            section = stripped[1:-1].strip().lower()
            if section == "peer":
                current = {}
            continue
        parsed = parse_kv_line(line)
        if not parsed:
            continue
        key, val = parsed
        if section == "interface":
            iface[key] = val
        elif section == "peer" and current is not None:
            current[key] = val
    if current is not None:
        peers.append(current)
    return {"interface": iface, "peers": peers}


def peer_allowed_ip(peer: dict) -> str:
    raw = str(peer.get("AllowedIPs") or "")
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        host = item.split("/", 1)[0].strip()
        try:
            ipaddress.IPv4Address(host)
            return host
        except Exception:
            continue
    return ""


def parse_clients_table(raw: str | None) -> list[dict]:
    if raw is None:
        return []
    text = raw.strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(obj, list):
        out = []
        for item in obj:
            if isinstance(item, dict) and str(item.get("clientId") or "").strip():
                out.append(item)
        return out
    if isinstance(obj, dict):
        out = []
        for client_id, meta in obj.items():
            cid = str(client_id or "").strip()
            if not cid:
                continue
            user = meta if isinstance(meta, dict) else {}
            if "userData" in user and isinstance(user.get("userData"), dict):
                out.append({"clientId": cid, "userData": user["userData"]})
            else:
                out.append(
                    {
                        "clientId": cid,
                        "userData": {
                            "clientName": str(user.get("clientName") or ""),
                            "creationDate": str(user.get("creationDate") or ""),
                        },
                    }
                )
        return out
    return []


def dump_clients_table(rows: list[dict]) -> str:
    return json.dumps(rows, ensure_ascii=False, indent=4) + "\n"


def client_name_of(row: dict) -> str:
    user = row.get("userData") if isinstance(row.get("userData"), dict) else {}
    return str(user.get("clientName") or "").strip()


def client_created_of(row: dict) -> str:
    user = row.get("userData") if isinstance(row.get("userData"), dict) else {}
    return str(user.get("creationDate") or "").strip()


def sanitize_name(name: str) -> str:
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        raise AmneziaError("Укажите имя пользователя.")
    if len(text) > NAME_MAX:
        raise AmneziaError(f"Имя длиннее {NAME_MAX} символов.")
    return text


def next_client_ip(server_address: str, peers: list[dict]) -> str:
    last_ips: list[str] = []
    used: set[str] = set()
    server_host = (server_address or "").split("/", 1)[0].strip()
    if server_host:
        used.add(server_host)
    for peer in peers:
        ip = peer_allowed_ip(peer)
        if ip:
            last_ips.append(ip)
            used.add(ip)
    if last_ips:
        last = ipaddress.IPv4Address(last_ips[-1])
    else:
        base = server_host or "10.8.1.0"
        last = ipaddress.IPv4Address(base)
    last_octet = int(last) & 0xFF
    if last_octet == 254:
        candidate = ipaddress.IPv4Address(int(last) + 3)
    elif last_octet == 255:
        candidate = ipaddress.IPv4Address(int(last) + 2)
    else:
        candidate = ipaddress.IPv4Address(int(last) + 1)
    network = None
    if server_address and "/" in server_address:
        try:
            network = ipaddress.IPv4Interface(server_address).network
        except Exception:
            network = None
    for _ in range(512):
        host = str(candidate)
        if host not in used and (network is None or candidate in network) and not host.endswith(".0"):
            return host
        candidate = ipaddress.IPv4Address(int(candidate) + 1)
        if network is not None and candidate not in network:
            break
    raise AmneziaError("В подсети AmneziaVPN нет свободного адреса.", 409)


def remove_peer_from_config(text: str, public_key: str) -> str:
    lines = (text or "").splitlines(keepends=True)
    sections: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip().startswith("[") and current:
            sections.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append(current)
    kept: list[str] = []
    removed = False
    for section in sections:
        body = "".join(section)
        if "[Peer]" in body and public_key in body and not removed:
            removed = True
            continue
        kept.extend(section)
    if not removed:
        raise AmneziaError("Пользователь не найден в конфигурации сервера.", 404)
    out = "".join(kept)
    if not out.endswith("\n"):
        out += "\n"
    return out


def append_peer(text: str, public_key: str, psk: str, address: str) -> str:
    body = text or ""
    if body and not body.endswith("\n"):
        body += "\n"
    block = (
        "\n[Peer]\n"
        f"PublicKey = {public_key}\n"
        f"PresharedKey = {psk}\n"
        f"AllowedIPs = {address}/32\n"
    )
    return body + block


def parse_show(text: str) -> dict[str, dict]:
    peers: dict[str, dict] = {}
    current = None
    for line in (text or "").splitlines():
        trimmed = line.strip()
        if trimmed.startswith("peer:"):
            current = trimmed.split(":", 1)[1].strip()
            peers[current] = {"latest_handshake": "", "transfer": "", "allowed_ips": ""}
        elif current and trimmed.startswith("latest handshake:"):
            peers[current]["latest_handshake"] = trimmed.split(":", 1)[1].strip()
        elif current and trimmed.startswith("transfer:"):
            peers[current]["transfer"] = trimmed.split(":", 1)[1].strip()
        elif current and trimmed.startswith("allowed ips:"):
            peers[current]["allowed_ips"] = trimmed.split(":", 1)[1].strip()
    return peers


def wg_keypair() -> tuple[str, str]:
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    except Exception as ex:
        raise AmneziaError("На сервере нет библиотеки для генерации ключей.", 500) from ex
    priv = X25519PrivateKey.generate()
    priv_raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(priv_raw).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")


def qcompress(data: bytes, level: int = 8) -> bytes:
    return len(data).to_bytes(4, "big") + zlib.compress(data, level)


def pack_vpn_payload(payload: dict) -> tuple[str, bytes]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = qcompress(raw, 8)
    uri = "vpn://" + base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")
    return uri, packed


def encode_vpn_uri(payload: dict) -> str:
    uri, _packed = pack_vpn_payload(payload)
    return uri


def qr_chunk_payloads(packed: bytes) -> list[str]:
    if not packed:
        return []
    chunks_count = max(1, math.ceil(len(packed) / QR_CHUNK))
    out = []
    for index in range(chunks_count):
        start = index * QR_CHUNK
        piece = packed[start : start + QR_CHUNK]
        chunk_id = int(round(start / QR_CHUNK))
        blob = struct.pack(">hBB", QR_MAGIC, chunks_count, chunk_id) + struct.pack(">I", len(piece)) + piece
        out.append(base64.urlsafe_b64encode(blob).decode("ascii").rstrip("="))
    return out


def _read_webui_env_value(key: str, default: str = "") -> str:
    env_path = cfg_dir() / "webui.env"
    if env_path.is_file():
        prefix = f"{key}="
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            line = line.strip()
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return (os.environ.get(key) or default).strip()


def webui_tls_self_signed() -> bool:
    mode = _read_webui_env_value("AWG_UI_TLS_MODE", "self-signed").strip().lower()
    return mode not in ("letsencrypt", "le")


def load_access_obj() -> dict:
    path = cfg_dir() / "access.json"
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        obj = {}
    return obj if isinstance(obj, dict) else {}


def domain_cover_host() -> str:
    access = load_access_obj()
    domain = str(access.get("domain") or "").strip()
    if domain and HOST_RE.fullmatch(domain):
        return domain
    if (cfg_dir() / "access.json").is_file():
        return ""
    domain = _read_webui_env_value("AWG_UI_DOMAIN", "").strip()
    if domain and not webui_tls_self_signed() and HOST_RE.fullmatch(domain):
        return domain
    return ""


def is_unusable_client_ip(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return True
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    if addr.version == 4:
        return bool(
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or addr in CGNAT_NET
        )
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified)


def usable_client_host(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return text if HOST_RE.fullmatch(text) else ""
    if is_unusable_client_ip(text):
        return ""
    return text


def load_iface_obj() -> dict:
    path = cfg_dir() / "interfaces.json"
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        obj = {}
    return obj if isinstance(obj, dict) else {}


def iface_is_split(obj: dict) -> bool:
    egress_ip = str(obj.get("egress_ip") or "").strip()
    ingress_ip = str(obj.get("ingress_ip") or "").strip()
    egress_dev = str(obj.get("egress_dev") or "").strip()
    ingress_dev = str(obj.get("ingress_dev") or "").strip()
    return bool(ingress_ip and ingress_dev and (ingress_ip != egress_ip or ingress_dev != egress_dev))


def default_iface_public_ip() -> str:
    obj = load_iface_obj()
    egress_ip = str(obj.get("egress_ip") or "").strip()
    ingress_ip = str(obj.get("ingress_ip") or "").strip()
    if iface_is_split(obj):
        return ingress_ip
    return egress_ip or ingress_ip


def public_ingress_host() -> str:
    access = load_access_obj()
    explicit = usable_client_host(str(access.get("public_ip") or "").strip())
    if explicit:
        return explicit
    legacy = usable_client_host(str(load_iface_obj().get("public_ingress_ip") or "").strip())
    if legacy:
        return legacy
    return usable_client_host(default_iface_public_ip())


def client_facing_host() -> str:
    domain = domain_cover_host()
    if domain:
        return domain
    return public_ingress_host()


def admin_ssh_host() -> str:
    return client_facing_host()


def amnezia_connection_name(host: str, username: str, *, admin: bool) -> str:
    """Name shown in the Amnezia app: client host, then role and username."""
    host_text = str(host or "").strip()
    user_text = re.sub(r"\s+", " ", str(username or "")).strip()
    role = "admin" if admin else "user"
    return " ".join(part for part in (host_text, role, user_text) if part)


def load_iface_endpoint() -> str:
    return client_facing_host()


def protocol_version_from_iface(iface: dict) -> str:
    def has(key: str) -> bool:
        return bool(str(iface.get(key) or "").strip())

    awg3 = (
        "HeaderProtectionKey",
        "ContentPaddingAddition",
        "RekeyAfterTime",
        "RekeyTimeout",
        "RejectAfterTime",
        "KeepaliveTimeout",
        "MaxHandshakeAttempts",
    )
    if any(has(key) for key in awg3):
        return "3.1"
    for key in ("RandomTrailers", "DisableCookies"):
        val = str(iface.get(key) or "").strip()
        if val and val.lower() != "off":
            return "3.1"
    if has("S3") or has("S4") or any("-" in str(iface.get(key) or "") for key in ("H1", "H2", "H3", "H4")):
        return "2"
    if any(has(key) for key in ("I1", "I2", "I3", "I4", "I5")):
        return "1.5"
    return ""


def server_settings_from_iface(iface: dict) -> dict:
    address = str(iface.get("Address") or "10.8.1.1/24")
    host, _, cidr = address.partition("/")
    settings = {
        "port": str(iface.get("ListenPort") or "55424"),
        "transport_proto": "udp",
        "subnet_address": host or "10.8.1.1",
        "subnet_cidr": cidr or "24",
    }
    version = protocol_version_from_iface(iface)
    if version:
        settings["protocol_version"] = version
    for key in AWG_SERVER_KEYS:
        val = str(iface.get(key) or "").strip()
        if val:
            settings[key] = val
    return settings


def build_last_config_json(
    *,
    config_text: str,
    host: str,
    port: int,
    client_ip: str,
    client_priv: str,
    client_pub: str,
    server_pub: str,
    psk: str,
    keepalive: str,
    mtu: str,
    iface: dict,
) -> str:
    payload = {
        "config": config_text,
        "hostName": host,
        "port": port,
        "client_ip": client_ip,
        "client_priv_key": client_priv,
        "client_pub_key": client_pub,
        "server_pub_key": server_pub,
        "psk_key": psk,
        "clientId": client_pub,
        "allowed_ips": ["0.0.0.0/0", "::/0"],
        "persistent_keep_alive": keepalive,
        "mtu": mtu,
    }
    for key in AWG_SERVER_KEYS:
        val = str(iface.get(key) or "").strip()
        if val:
            payload[key] = val
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def ensure_running(backend: DockerBackend, name: str) -> None:
    if not backend.container_exists(name):
        raise AmneziaError(f"Контейнер {name} не установлен.", 404)
    if not backend.container_running(name):
        backend.start(name)
        for _ in range(20):
            if backend.container_running(name):
                return
            time.sleep(0.25)
        raise AmneziaError(f"Контейнер {name} не запущен.", 500)


def strip_for_syncconf(text: str) -> str:
    """Drop awg-quick interface keys so the file can be passed to awg/wg syncconf."""
    lines_out: list[str] = []
    section = ""
    for line in (text or "").splitlines():
        raw = line.strip()
        if raw.startswith("[") and raw.endswith("]"):
            section = raw[1:-1].strip().lower()
            lines_out.append(line)
            continue
        if section == "interface":
            body = line.split("#", 1)[0]
            if "=" in body and body.split("=", 1)[0].strip().lower() in SYNC_DROP_KEYS:
                continue
        lines_out.append(line)
    out = "\n".join(lines_out)
    if out and not out.endswith("\n"):
        out += "\n"
    return out


def interface_ready(backend: DockerBackend, spec: dict) -> bool:
    shown = backend.exec(spec["name"], [spec["bin"], "show", spec["iface"]], timeout=8.0)
    return shown.returncode == 0


def live_peer_ids(backend: DockerBackend, spec: dict) -> set[str] | None:
    shown = backend.exec(spec["name"], [spec["bin"], "show", spec["iface"], "peers"], timeout=8.0)
    if shown.returncode != 0:
        return None
    return {line.strip() for line in (shown.stdout or "").splitlines() if line.strip()}


def _remove_sync_file(backend: DockerBackend, name: str) -> None:
    backend.exec(name, ["rm", "-f", SYNC_CONF_PATH], timeout=8.0)


def _write_sync_file(backend: DockerBackend, spec: dict, conf: str) -> None:
    stripped = strip_for_syncconf(conf)
    if "privatekey" not in stripped.lower():
        raise AmneziaError("В конфигурации сервера нет ключа интерфейса.", 500)
    backend.write_file(spec["name"], SYNC_CONF_PATH, stripped)
    backend.exec(spec["name"], ["chmod", "600", SYNC_CONF_PATH], timeout=8.0)


def start_interface(backend: DockerBackend, spec: dict, conf: str) -> None:
    """Bring the existing container interface up. The container itself is not recreated."""
    if interface_ready(backend, spec):
        return
    backend.exec(spec["name"], [spec["quick"], "up", spec["config"]], timeout=25.0)
    if interface_ready(backend, spec):
        return
    parsed = parse_server_config(conf)
    added = backend.exec(
        spec["name"],
        ["ip", "link", "add", "dev", spec["iface"], "type", "amneziawg"],
        timeout=10.0,
    )
    if added.returncode != 0 and not interface_ready(backend, spec):
        daemon = "amneziawg-go" if spec["dialect"] == "awg2" else "wireguard-go"
        started = backend.exec(spec["name"], ["sh", "-c", f"{daemon} {spec['iface']}"], timeout=8.0)
        if started.returncode != 0 and not interface_ready(backend, spec) and daemon != "amneziawg-go":
            backend.exec(spec["name"], ["sh", "-c", "amneziawg-go " + spec["iface"]], timeout=8.0)
    if not interface_ready(backend, spec):
        # The userspace daemon creates the interface; show fails until it exists.
        for _ in range(20):
            if interface_ready(backend, spec):
                break
            time.sleep(0.15)
    if not interface_ready(backend, spec):
        # Interface node can exist before the control socket answers.
        link = backend.exec(spec["name"], ["ip", "link", "show", "dev", spec["iface"]], timeout=8.0)
        if link.returncode != 0:
            raise AmneziaError("Не удалось запустить интерфейс AmneziaVPN в контейнере.", 500)
    _write_sync_file(backend, spec, conf)
    try:
        applied = backend.exec(
            spec["name"],
            [spec["bin"], "setconf", spec["iface"], SYNC_CONF_PATH],
            timeout=20.0,
        )
        if applied.returncode != 0:
            raise AmneziaError("Не удалось запустить интерфейс AmneziaVPN в контейнере.", 500)
    finally:
        _remove_sync_file(backend, spec["name"])
    address = str(parsed["interface"].get("Address") or "").strip()
    if address:
        backend.exec(
            spec["name"],
            ["ip", "address", "replace", address, "dev", spec["iface"]],
            timeout=8.0,
        )
    mtu = str(parsed["interface"].get("MTU") or "1420").strip() or "1420"
    backend.exec(
        spec["name"],
        ["ip", "link", "set", "mtu", mtu, "up", "dev", spec["iface"]],
        timeout=8.0,
    )
    if not interface_ready(backend, spec):
        raise AmneziaError("Не удалось запустить интерфейс AmneziaVPN в контейнере.", 500)


def apply_live_config(
    backend: DockerBackend,
    spec: dict,
    *,
    expect_peer: str = "",
    absent_peer: str = "",
    fail_message: str,
) -> None:
    conf = backend.read_file(spec["name"], spec["config"])
    if conf is None:
        raise AmneziaError("В контейнере нет конфигурации сервера.", 500)
    start_interface(backend, spec, conf)
    _write_sync_file(backend, spec, conf)
    try:
        sync = backend.exec(
            spec["name"],
            [spec["bin"], "syncconf", spec["iface"], SYNC_CONF_PATH],
            timeout=20.0,
        )
        if sync.returncode != 0:
            raise AmneziaError(fail_message, 500)
    finally:
        _remove_sync_file(backend, spec["name"])
    peers = live_peer_ids(backend, spec)
    if peers is None:
        raise AmneziaError(fail_message, 500)
    if expect_peer and expect_peer not in peers:
        raise AmneziaError(fail_message, 500)
    if absent_peer and absent_peer in peers:
        raise AmneziaError(fail_message, 500)


def restore_container_files(backend: DockerBackend, spec: dict, conf: str, table_raw: str | None) -> None:
    backend.write_file(spec["name"], spec["config"], conf)
    backend.write_file(spec["name"], CLIENTS_TABLE, table_raw if table_raw is not None else "[]\n")


def installed_vpn_containers(backend: DockerBackend) -> list[dict]:
    found = []
    for spec in CONTAINERS:
        if backend.container_exists(spec["name"]):
            found.append(spec)
    return found


def discover_table(peers: list[dict], table: list[dict]) -> tuple[list[dict], bool]:
    if table:
        return table, False
    rebuilt = []
    count = 1
    seen = set()
    for peer in peers:
        pub = str(peer.get("PublicKey") or "").strip()
        if not pub or pub in seen:
            continue
        seen.add(pub)
        rebuilt.append(
            {
                "clientId": pub,
                "userData": {"clientName": f"Client {count}", "creationDate": ""},
            }
        )
        count += 1
    return rebuilt, bool(rebuilt)


def public_user_row(peer: dict | None, row: dict | None, live: dict | None) -> dict:
    pub = ""
    if row:
        pub = str(row.get("clientId") or "").strip()
    if not pub and peer:
        pub = str(peer.get("PublicKey") or "").strip()
    address = peer_allowed_ip(peer or {})
    name = client_name_of(row or {})
    if not name:
        name = "Без имени"
    live = live or {}
    return {
        "id": pub,
        "name": name,
        "address": address,
        "created": client_created_of(row or {}),
        "in_config": bool(peer),
        "in_table": bool(row),
        "latest_handshake": str(live.get("latest_handshake") or ""),
        "transfer": str(live.get("transfer") or ""),
    }


def list_container_users(backend: DockerBackend, spec: dict, *, persist_discovery: bool) -> dict:
    name = spec["name"]
    running = backend.container_running(name)
    info = {
        "name": name,
        "dialect": spec["dialect"],
        "present": True,
        "running": running,
        "users": [],
        "error": "",
    }
    conf = backend.read_file(name, spec["config"])
    if conf is None:
        info["error"] = "В контейнере нет конфигурации сервера."
        info["image"] = backend.container_image(name)
        info["version"] = backend.container_version(name, spec["dialect"])
        info["amnezia_version"] = read_amnezia_version(backend, spec, None, running)
        info["dns_attached"] = backend.container_on_network(name, "amnezia-dns-net")
        return info
    parsed = parse_server_config(conf)
    table_raw = backend.read_file(name, CLIENTS_TABLE)
    table = parse_clients_table(table_raw)
    table, discovered = discover_table(parsed["peers"], table)
    if discovered and persist_discovery:
        backend.write_file(name, CLIENTS_TABLE, dump_clients_table(table))
    live_map = {}
    if running:
        show = backend.exec(name, [spec["bin"], "show", "all"], timeout=15.0)
        if show.returncode == 0:
            live_map = parse_show(show.stdout or "")
    table_by_id = {str(row.get("clientId") or "").strip(): row for row in table}
    peer_by_id = {}
    for peer in parsed["peers"]:
        pub = str(peer.get("PublicKey") or "").strip()
        if pub:
            peer_by_id[pub] = peer
    users = []
    seen = set()
    for row in table:
        cid = str(row.get("clientId") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        users.append(public_user_row(peer_by_id.get(cid), row, live_map.get(cid)))
    for cid, peer in peer_by_id.items():
        if cid in seen:
            continue
        users.append(public_user_row(peer, None, live_map.get(cid)))
    info["users"] = users
    info["listen_port"] = parsed["interface"].get("ListenPort") or ""
    info["address"] = parsed["interface"].get("Address") or ""
    info["image"] = backend.container_image(name)
    info["version"] = backend.container_version(name, spec["dialect"])
    info["amnezia_version"] = read_amnezia_version(backend, spec, conf, running)
    info["dns_attached"] = backend.container_on_network(name, "amnezia-dns-net")
    return info


def status_payload(backend: DockerBackend | None = None) -> dict:
    backend = backend or DockerBackend()
    docker_present = bool(shutil.which("docker"))
    daemon = docker_ok(backend) if docker_present else False
    containers = []
    if daemon:
        for spec in CONTAINERS:
            if not backend.container_exists(spec["name"]):
                continue
            containers.append(list_container_users(backend, spec, persist_discovery=True))
        dns_present = backend.container_exists("amnezia-dns")
        dns_running = backend.container_running("amnezia-dns") if dns_present else False
        dns_image = backend.container_image("amnezia-dns") if dns_present else ""
        dns_version = backend.container_version("amnezia-dns", "dns") if dns_present else ""
        dns_attached = backend.container_on_network("amnezia-dns", "amnezia-dns-net") if dns_present else False
    else:
        dns_present = False
        dns_running = False
        dns_image = ""
        dns_version = ""
        dns_attached = False
    vpn_present = any(item.get("present") for item in containers)
    return {
        "ok": True,
        "docker": daemon,
        "dns": {
            "present": dns_present,
            "running": dns_running,
            "name": "amnezia-dns",
            "image": dns_image,
            "version": dns_version,
            "dns_attached": dns_attached,
        },
        "containers": containers,
        "vpn_present": vpn_present,
        "endpoint": load_iface_endpoint(),
    }


def build_client_config(
    *,
    dialect: str,
    iface: dict,
    client_priv: str,
    client_ip: str,
    server_pub: str,
    psk: str,
    endpoint_host: str,
    dns1: str,
    dns2: str,
) -> str:
    listen = str(iface.get("ListenPort") or "55424").strip() or "55424"
    host = endpoint_host or "127.0.0.1"
    keepalive = "25-35" if dialect == "awg2" and (
        iface.get("HeaderProtectionKey")
        or iface.get("RekeyAfterTime")
        or iface.get("RandomTrailers")
    ) else "25"
    mtu = str(iface.get("MTU") or "1280").strip() or "1280"
    dns = dns1 if not dns2 else f"{dns1}, {dns2}"
    lines = [
        "[Interface]",
        f"Address = {client_ip}/32",
        f"DNS = {dns}",
        f"PrivateKey = {client_priv}",
        f"MTU = {mtu}",
    ]
    for key in IFACE_KEYS:
        if key in {"MTU", "ListenPort", "Address"}:
            continue
        val = str(iface.get(key) or "").strip()
        if val:
            lines.append(f"{key} = {val}")
    lines.extend(
        [
            "",
            "[Peer]",
            f"PublicKey = {server_pub}",
            f"PresharedKey = {psk}",
            "AllowedIPs = 0.0.0.0/0, ::/0",
            f"Endpoint = {host}:{listen}",
            f"PersistentKeepalive = {keepalive}",
            "",
        ]
    )
    return "\n".join(lines)


def create_user(backend: DockerBackend, container: str, name: str, endpoint: str | None = None) -> dict:
    spec = spec_for(container)
    client_name = sanitize_name(name)
    host = usable_client_host(endpoint or "") or load_iface_endpoint()
    if not host:
        raise AmneziaError(
            "Нет публичного адреса входа. Укажите домен или публичный IP в разделе «Доступ».",
            400,
        )
    ensure_running(backend, spec["name"])
    conf = backend.read_file(spec["name"], spec["config"])
    if conf is None:
        raise AmneziaError("В контейнере нет конфигурации сервера.", 500)
    parsed = parse_server_config(conf)
    table = parse_clients_table(backend.read_file(spec["name"], CLIENTS_TABLE))
    table, discovered = discover_table(parsed["peers"], table)
    server_pub = (backend.read_file(spec["name"], SERVER_PUB) or "").strip()
    psk = (backend.read_file(spec["name"], SERVER_PSK) or "").strip()
    if not server_pub or not psk:
        raise AmneziaError("В контейнере нет ключей сервера AmneziaVPN.", 500)
    client_priv, client_pub = wg_keypair()
    address = next_client_ip(parsed["interface"].get("Address") or "10.8.1.0/24", parsed["peers"])
    new_conf = append_peer(conf, client_pub, psk, address)
    table_raw = backend.read_file(spec["name"], CLIENTS_TABLE)
    backend.write_file(spec["name"], spec["config"], new_conf)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    table.append({"clientId": client_pub, "userData": {"clientName": client_name, "creationDate": now}})
    backend.write_file(spec["name"], CLIENTS_TABLE, dump_clients_table(table))
    try:
        apply_live_config(
            backend,
            spec,
            expect_peer=client_pub,
            fail_message="Пользователь записан, но syncconf не применился.",
        )
    except Exception:
        restore_container_files(backend, spec, conf, table_raw)
        raise
    dns_on = backend.container_exists("amnezia-dns")
    dns1 = AMNEZIA_DNS_IP if dns_on else "1.1.1.1"
    dns2 = AMNEZIA_DNS_IP if dns_on else "1.0.0.1"
    config_text = build_client_config(
        dialect=spec["dialect"],
        iface=parsed["interface"],
        client_priv=client_priv,
        client_ip=address,
        server_pub=server_pub,
        psk=psk,
        endpoint_host=host,
        dns1=dns1,
        dns2=dns2,
    )
    listen = str(parsed["interface"].get("ListenPort") or "55424").strip() or "55424"
    keepalive = "25-35" if spec["dialect"] == "awg2" and (
        parsed["interface"].get("HeaderProtectionKey")
        or parsed["interface"].get("RekeyAfterTime")
        or parsed["interface"].get("RandomTrailers")
    ) else "25"
    mtu = str(parsed["interface"].get("MTU") or "1280").strip() or "1280"
    try:
        listen_port = int(listen)
    except ValueError:
        listen_port = 55424
    awg = server_settings_from_iface(parsed["interface"])
    awg["last_config"] = build_last_config_json(
        config_text=config_text,
        host=host,
        port=listen_port,
        client_ip=address,
        client_priv=client_priv,
        client_pub=client_pub,
        server_pub=server_pub,
        psk=psk,
        keepalive=keepalive,
        mtu=mtu,
        iface=parsed["interface"],
    )
    vpn, packed = pack_vpn_payload(
        {
            "format_version": FORMAT_VERSION,
            "hostName": host,
            "description": amnezia_connection_name(host, client_name, admin=False),
            "defaultContainer": spec["name"],
            "dns1": dns1,
            "dns2": dns2,
            "containers": [
                {
                    "container": spec["name"],
                    "awg": awg,
                }
            ],
        }
    )
    return {
        "ok": True,
        "container": spec["name"],
        "user": {
            "id": client_pub,
            "name": client_name,
            "address": address,
            "created": now,
        },
        "config_text": config_text,
        "vpn_uri": vpn,
        "qr_chunks": qr_chunk_payloads(packed),
        "discovered": discovered,
    }


def rename_user(backend: DockerBackend, container: str, client_id: str, name: str) -> dict:
    spec = spec_for(container)
    client_name = sanitize_name(name)
    cid = str(client_id or "").strip()
    if not cid:
        raise AmneziaError("Не указан пользователь.")
    ensure_running(backend, spec["name"])
    conf = backend.read_file(spec["name"], spec["config"]) or ""
    parsed = parse_server_config(conf)
    table = parse_clients_table(backend.read_file(spec["name"], CLIENTS_TABLE))
    table, _ = discover_table(parsed["peers"], table)
    found = False
    for row in table:
        if str(row.get("clientId") or "").strip() == cid:
            user = row.get("userData") if isinstance(row.get("userData"), dict) else {}
            user["clientName"] = client_name
            row["userData"] = user
            found = True
            break
    if not found:
        peer_ids = {str(p.get("PublicKey") or "").strip() for p in parsed["peers"]}
        if cid not in peer_ids:
            raise AmneziaError("Пользователь не найден.", 404)
        table.append({"clientId": cid, "userData": {"clientName": client_name, "creationDate": ""}})
    backend.write_file(spec["name"], CLIENTS_TABLE, dump_clients_table(table))
    return {"ok": True, "container": spec["name"], "user": {"id": cid, "name": client_name}}


def revoke_user(backend: DockerBackend, container: str, client_id: str) -> dict:
    spec = spec_for(container)
    cid = str(client_id or "").strip()
    if not cid:
        raise AmneziaError("Не указан пользователь.")
    ensure_running(backend, spec["name"])
    conf = backend.read_file(spec["name"], spec["config"])
    if conf is None:
        raise AmneziaError("В контейнере нет конфигурации сервера.", 500)
    parsed = parse_server_config(conf)
    peer_ids = {str(p.get("PublicKey") or "").strip() for p in parsed["peers"]}
    if cid in peer_ids:
        new_conf = remove_peer_from_config(conf, cid)
        backend.write_file(spec["name"], spec["config"], new_conf)
        try:
            apply_live_config(
                backend,
                spec,
                absent_peer=cid,
                fail_message="Пользователь удалён из файла, но syncconf не применился.",
            )
        except Exception:
            backend.write_file(spec["name"], spec["config"], conf)
            raise
    table = parse_clients_table(backend.read_file(spec["name"], CLIENTS_TABLE))
    new_table = [row for row in table if str(row.get("clientId") or "").strip() != cid]
    if cid not in peer_ids and len(new_table) == len(table):
        raise AmneziaError("Пользователь не найден.", 404)
    backend.write_file(spec["name"], CLIENTS_TABLE, dump_clients_table(new_table))
    _drop_client_route(spec["name"], cid)
    return {"ok": True, "container": spec["name"], "id": cid}


def _drop_client_route(container: str, client_id: str) -> None:
    routes_py = Path(__file__).resolve().parent / "awg-uplink-amnezia-client-routes.py"
    if not routes_py.is_file():
        return
    run(
        [sys.executable, str(routes_py), "set-route", "--container", container, "--id", client_id, "--route", "common"],
        timeout=10.0,
    )


def redact_secrets(text: str) -> str:
    out = text or ""
    out = re.sub(r"(?im)^(PrivateKey|PresharedKey|HeaderProtectionKey)\s*=\s*.+$", r"\1 = [hidden]", out)
    return out


def self_test() -> None:
    conf = """[Interface]
PrivateKey = SERVERPRIVATE
Address = 10.8.1.0/24
ListenPort = 55424
Jc = 4
H1 = 1
# I1 = abc

[Peer]
PublicKey = PUB1
PresharedKey = PSK
AllowedIPs = 10.8.1.1/32
"""
    parsed = parse_server_config(conf)
    assert classify_amnezia_version(parsed["interface"]) == "2.0"
    assert classify_amnezia_version({"Jc": "4", "S3": "12", "S4": "12", "H1": "1"}) == "2.0"
    assert classify_amnezia_version({"HeaderProtectionKey": "abc", "Jc": "4"}) == "3.1"
    assert classify_amnezia_version({"RandomTrailers": "on"}) == "3.1"
    assert classify_amnezia_version({}) == ""
    assert classify_amnezia_version(iface_from_show("interface: awg0\n  header protection key: (hidden)\n  jc: 4\n")) == "3.1"
    assert parsed["interface"]["PrivateKey"] == "SERVERPRIVATE"
    assert parsed["interface"]["I1"] == "abc"
    assert parsed["peers"][0]["PublicKey"] == "PUB1"
    assert next_client_ip("10.8.1.0/24", parsed["peers"]) == "10.8.1.2"
    empty_next = next_client_ip("10.8.1.0/24", [])
    assert empty_next == "10.8.1.1"
    table = parse_clients_table('{"PUB1": {"clientName": "Phone"}}')
    assert table[0]["userData"]["clientName"] == "Phone"
    discovered, changed = discover_table(parsed["peers"], [])
    assert changed and discovered[0]["clientId"] == "PUB1"
    removed = remove_peer_from_config(conf, "PUB1")
    assert "PUB1" not in removed
    assert "SERVERPRIVATE" in removed
    stripped = strip_for_syncconf(conf)
    assert "Address" not in stripped
    assert "PrivateKey = SERVERPRIVATE" in stripped
    assert "ListenPort = 55424" in stripped
    assert "PublicKey = PUB1" in stripped
    assert "Jc = 4" in stripped
    assert "# I1 = abc" in stripped
    listed = public_user_row(parsed["peers"][0], table[0], {})
    blob = json.dumps(listed)
    assert "SERVERPRIVATE" not in blob
    assert "PrivateKey" not in blob
    priv, pub = wg_keypair()
    cfg = build_client_config(
        dialect="awg2",
        iface=parsed["interface"],
        client_priv=priv,
        client_ip="10.8.1.2",
        server_pub="SERVERPUB",
        psk="PSK",
        endpoint_host="203.0.113.10",
        dns1=AMNEZIA_DNS_IP,
        dns2=AMNEZIA_DNS_IP,
    )
    assert "PrivateKey = " + priv in cfg
    last_config = build_last_config_json(
        config_text=cfg,
        host="203.0.113.10",
        port=55424,
        client_ip="10.8.1.2",
        client_priv=priv,
        client_pub=pub,
        server_pub="SERVERPUB",
        psk="PSK",
        keepalive="25",
        mtu="1280",
        iface=parsed["interface"],
    )
    last_obj = json.loads(last_config)
    assert last_obj["config"] == cfg
    assert last_obj["hostName"] == "203.0.113.10"
    assert last_obj["client_priv_key"] == priv
    awg = server_settings_from_iface(parsed["interface"])
    awg["last_config"] = last_config
    payload = {
        "format_version": FORMAT_VERSION,
        "hostName": "203.0.113.10",
        "description": amnezia_connection_name("203.0.113.10", "phone", admin=False),
        "defaultContainer": "amnezia-awg2",
        "containers": [{"container": "amnezia-awg2", "awg": awg}],
    }
    uri, packed = pack_vpn_payload(payload)
    assert uri.startswith("vpn://")
    decoded = json.loads(zlib.decompress(packed[4:]).decode("utf-8"))
    assert decoded["format_version"] == 1
    stored = json.loads(decoded["containers"][0]["awg"]["last_config"])
    assert decoded["description"] == "203.0.113.10 user phone"
    assert stored["config"].startswith("[Interface]")
    assert stored["hostName"] == "203.0.113.10"
    assert "description" not in stored
    assert decoded["containers"][0]["awg"]["Jc"] == "4"
    chunks = qr_chunk_payloads(packed)
    assert chunks
    blob = base64.urlsafe_b64decode(chunks[0] + "=" * ((4 - len(chunks[0]) % 4) % 4))
    magic, count, chunk_id = struct.unpack(">hBB", blob[:4])
    assert magic == QR_MAGIC and count == len(chunks) and chunk_id == 0
    length = struct.unpack(">I", blob[4:8])[0]
    assert blob[8 : 8 + length] == packed[:length]
    assert usable_client_host("192.168.0.84") == ""
    assert usable_client_host("100.64.1.2") == ""
    assert usable_client_host("203.0.113.10") == ""
    assert usable_client_host("168.222.192.214") == "168.222.192.214"
    assert usable_client_host("docs.bfslab.ru") == "docs.bfslab.ru"
    assert amnezia_connection_name("docs.bfslab.ru", "phone", admin=False) == "docs.bfslab.ru user phone"
    assert amnezia_connection_name("168.222.192.214", "phone", admin=False) == "168.222.192.214 user phone"
    assert amnezia_connection_name("docs.bfslab.ru", "antspopov_phone", admin=True) == "docs.bfslab.ru admin antspopov_phone"
    assert amnezia_connection_name("8.8.4.4", "  Office  Phone  ", admin=False) == "8.8.4.4 user Office Phone"
    _host_self_test()
    _container_card_self_test()
    print("self-test ok")


def _container_card_self_test() -> None:
    class FakeBackend:
        def __init__(self) -> None:
            self.present = {"amnezia-awg", "amnezia-dns"}
            self.running = {"amnezia-awg", "amnezia-dns"}
            self.files = {
                ("amnezia-awg", "/opt/amnezia/awg/wg0.conf"): """[Interface]
PrivateKey = SERVERPRIVATE
Address = 10.8.1.0/24
ListenPort = 51820
Jc = 4
S3 = 12
S4 = 12
H1 = 1

[Peer]
PublicKey = PUB1
PresharedKey = PSK
AllowedIPs = 10.8.1.1/32
""",
                ("amnezia-awg", CLIENTS_TABLE): '[{"clientId": "PUB1", "userData": {"clientName": "Phone"}}]',
            }
            self.images = {
                "amnezia-awg": "amneziavpn/amnezia-wg:latest",
                "amnezia-dns": "amneziavpn/amnezia-dns:latest",
            }

        def container_exists(self, name: str) -> bool:
            return name in self.present

        def container_running(self, name: str) -> bool:
            return name in self.running

        def container_image(self, name: str) -> str:
            return self.images.get(name, "")

        def container_on_network(self, name: str, network: str) -> bool:
            return name in self.present and network == "amnezia-dns-net"

        def container_version(self, name: str, dialect: str) -> str:
            if name not in self.running:
                return ""
            if dialect == "dns":
                return "unbound 1.19.0"
            if dialect == "awg":
                return "wireguard-tools v1.0.20210914"
            return ""

        def read_file(self, name: str, path: str) -> str | None:
            return self.files.get((name, path))

        def write_file(self, name: str, path: str, text: str) -> None:
            self.files[(name, path)] = text

        def exec(self, name: str, argv: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess:
            if name == "amnezia-awg" and argv[:2] == ["wg", "show"]:
                stdout = (
                    "interface: wg0\n"
                    "  jc: 4\n"
                    "  s3: 12\n"
                    "  s4: 12\n"
                    "  h1: 1\n"
                    "peer: PUB1\n"
                    "  allowed ips: 10.8.1.1/32\n"
                )
                return subprocess.CompletedProcess(argv, 0, stdout, "")
            return subprocess.CompletedProcess(argv, 1, "", "missing")

    saved_which = shutil.which
    saved_ok = docker_ok

    def fake_which(name: str) -> str | None:
        if name == "docker":
            return "/usr/bin/docker"
        return saved_which(name)

    shutil.which = fake_which  # type: ignore[assignment]
    globals()["docker_ok"] = lambda backend: True
    try:
        payload = status_payload(FakeBackend())
    finally:
        shutil.which = saved_which  # type: ignore[assignment]
        globals()["docker_ok"] = saved_ok

    assert payload["ok"] is True
    assert payload["vpn_present"] is True
    assert len(payload["containers"]) == 1
    vpn = payload["containers"][0]
    assert vpn["name"] == "amnezia-awg"
    assert vpn["running"] is True
    assert vpn["amnezia_version"] == "2.0"
    assert "dns" not in vpn
    dns = payload["dns"]
    assert dns["name"] == "amnezia-dns"
    assert dns["present"] is True
    assert dns["running"] is True
    assert "amnezia_version" not in dns
    blob = json.dumps(payload)
    assert "SERVERPRIVATE" not in blob
    assert "PrivateKey" not in blob

    app_js = Path(__file__).resolve().parents[1] / "webui" / "app.js"
    source = app_js.read_text(encoding="utf-8")
    assert "function isAmneziaDnsContainer(item)" in source
    assert 'if (!dnsCard) {' in source
    assert 'addMeta("Версия"' in source
    assert 'if (dnsCard && dns) {' in source
    assert 'addMeta("DNS"' in source
    assert "appendAmneziaContainerCard(body, c, dns" not in source
    assert "amnezia_version: dns.amnezia_version" not in source


def _host_self_test() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="awg-amn-host-"))
    old = os.environ.get("AWG_WEBUI_CFG_DIR")
    os.environ["AWG_WEBUI_CFG_DIR"] = str(tmp)
    try:
        (tmp / "interfaces.json").write_text(
            json.dumps(
                {
                    "egress_ip": "192.168.0.109",
                    "ingress_ip": "192.168.0.84",
                    "egress_dev": "eth0",
                    "ingress_dev": "eth1",
                }
            ),
            encoding="utf-8",
        )
        (tmp / "access.json").write_text(
            json.dumps({"public_ip": "168.222.192.214", "domain": "docs.bfslab.ru"}),
            encoding="utf-8",
        )
        (tmp / "webui.env").write_text("AWG_UI_DOMAIN=docs.bfslab.ru\nAWG_UI_TLS_MODE=letsencrypt\n", encoding="utf-8")
        assert domain_cover_host() == "docs.bfslab.ru"
        assert load_iface_endpoint() == "docs.bfslab.ru"
        assert admin_ssh_host() == "docs.bfslab.ru"
        assert load_iface_endpoint() != "192.168.0.109"
        assert (
            amnezia_connection_name(load_iface_endpoint(), "phone", admin=False)
            == "docs.bfslab.ru user phone"
        )
        (tmp / "access.json").write_text(
            json.dumps({"public_ip": "168.222.192.214", "domain": ""}),
            encoding="utf-8",
        )
        (tmp / "webui.env").write_text("AWG_UI_DOMAIN=wb.ru\nAWG_UI_TLS_MODE=self-signed\n", encoding="utf-8")
        assert domain_cover_host() == ""
        assert load_iface_endpoint() == "168.222.192.214"
        assert admin_ssh_host() == "168.222.192.214"
        assert (
            amnezia_connection_name(load_iface_endpoint(), "phone", admin=False)
            == "168.222.192.214 user phone"
        )
        (tmp / "access.json").write_text(json.dumps({"public_ip": "", "domain": ""}), encoding="utf-8")
        assert load_iface_endpoint() == ""
        assert admin_ssh_host() == ""
        (tmp / "interfaces.json").write_text(
            json.dumps(
                {
                    "egress_ip": "203.0.113.10",
                    "ingress_ip": "",
                    "egress_dev": "eth0",
                    "ingress_dev": "",
                }
            ),
            encoding="utf-8",
        )
        assert load_iface_endpoint() == ""
        (tmp / "interfaces.json").write_text(
            json.dumps(
                {
                    "egress_ip": "8.8.8.8",
                    "ingress_ip": "",
                    "egress_dev": "eth0",
                    "ingress_dev": "",
                }
            ),
            encoding="utf-8",
        )
        assert load_iface_endpoint() == "8.8.8.8"
        (tmp / "interfaces.json").write_text(
            json.dumps(
                {
                    "egress_ip": "192.168.0.109",
                    "ingress_ip": "8.8.4.4",
                    "egress_dev": "eth0",
                    "ingress_dev": "eth1",
                }
            ),
            encoding="utf-8",
        )
        assert load_iface_endpoint() == "8.8.4.4"
        assert admin_ssh_host() == "8.8.4.4"
        assert load_iface_endpoint() != "192.168.0.109"
        assert (
            amnezia_connection_name(load_iface_endpoint(), "phone", admin=False)
            == "8.8.4.4 user phone"
        )
    finally:
        if old is None:
            os.environ.pop("AWG_WEBUI_CFG_DIR", None)
        else:
            os.environ["AWG_WEBUI_CFG_DIR"] = old
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AmneziaVPN container users")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("self-test")
    p_create = sub.add_parser("create")
    p_create.add_argument("--container", required=True)
    p_create.add_argument("--name", required=True)
    p_create.add_argument("--endpoint", default="")
    p_rename = sub.add_parser("rename")
    p_rename.add_argument("--container", required=True)
    p_rename.add_argument("--id", required=True)
    p_rename.add_argument("--name", required=True)
    p_revoke = sub.add_parser("revoke")
    p_revoke.add_argument("--container", required=True)
    p_revoke.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "self-test":
            self_test()
            return 0
        backend = DockerBackend()
        with clients_lock():
            if args.cmd == "status":
                payload = status_payload(backend)
            elif args.cmd == "create":
                payload = create_user(backend, args.container, args.name, args.endpoint or None)
            elif args.cmd == "rename":
                payload = rename_user(backend, args.container, args.id, args.name)
            elif args.cmd == "revoke":
                payload = revoke_user(backend, args.container, args.id)
            else:
                raise AmneziaError("unknown command")
        json.dump(payload, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    except AmneziaError as ex:
        json.dump({"ok": False, "error": str(ex)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 2 if ex.status < 500 else 1
    except Exception as ex:
        json.dump({"ok": False, "error": "Внутренняя ошибка управления AmneziaVPN."}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        print(f"amnezia-clients: {type(ex).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
