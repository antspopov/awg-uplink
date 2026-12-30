#!/usr/bin/env python3
"""AmneziaVPN management admins: one server user, one SSH key, sudo docker only.

VPN client users stay in the container files. This script does not create them
and does not change Amnezia containers.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import importlib.util
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

NAME_MAX = 64
USERNAME_RE = re.compile(r"^amadm[0-9a-f]{8}$")
QR_MAGIC = 1984
QR_CHUNK = 850
FORMAT_VERSION = 1
AMNEZIA_DNS_IP = "172.29.172.254"
SUDOERS_MARK = "Managed by awg-uplink Amnezia admins"
LOCK_WAIT_SEC = 25.0


class AdminError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def cfg_dir() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))


def registry_path() -> Path:
    override = os.environ.get("AWG_AMNEZIA_ADMINS_FILE", "").strip()
    if override:
        return Path(override)
    return cfg_dir() / "amnezia-admins.json"


def keys_dir() -> Path:
    override = os.environ.get("AWG_AMNEZIA_ADMIN_KEYS", "").strip()
    if override:
        return Path(override)
    return cfg_dir() / "amnezia-admin-keys"


def lock_path() -> Path:
    preferred = Path(os.environ.get("AWG_AMNEZIA_ADMINS_LOCK", "/run/awg-uplink-amnezia-admins.lock"))
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        with open(preferred, "a+", encoding="utf-8"):
            pass
        return preferred
    except OSError:
        return Path("/tmp/awg-uplink-amnezia-admins.lock")


def run(cmd: list[str], *, timeout: float = 30.0, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=input_text,
    )


@contextmanager
def admins_lock():
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    deadline = time.time() + LOCK_WAIT_SEC
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise AdminError("Управление администраторами AmneziaVPN занято. Повторите попытку.", 503)
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def require_root() -> None:
    if os.geteuid() != 0 and os.environ.get("AWG_AMNEZIA_ADMIN_ALLOW_NONROOT") != "1":
        raise AdminError("Управление администраторами AmneziaVPN нужно выполнять от root.", 500)


def sanitize_name(name: str) -> str:
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        raise AdminError("Укажите имя администратора.")
    if len(text) > NAME_MAX:
        raise AdminError(f"Имя длиннее {NAME_MAX} символов.")
    return text


def load_registry() -> dict:
    path = registry_path()
    if not path.exists():
        return {"admins": []}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as ex:
        raise AdminError("Не удалось прочитать список администраторов AmneziaVPN.", 500) from ex
    if not isinstance(obj, dict):
        return {"admins": []}
    rows = obj.get("admins")
    if not isinstance(rows, list):
        rows = []
    return {"admins": [row for row in rows if isinstance(row, dict)]}


def save_registry(data: dict) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"admins": data.get("admins") or []}, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix="amnezia-admins-", suffix=".json", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def public_row(row: dict) -> dict:
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "username": str(row.get("username") or ""),
        "fingerprint": str(row.get("fingerprint") or ""),
        "created": str(row.get("created") or ""),
        "disabled": bool(row.get("disabled")),
        "host": str(row.get("host") or ""),
        "port": int(row.get("port") or 0),
    }


def list_admins() -> dict:
    data = load_registry()
    host, port = share_endpoint()
    rows = []
    for row in data["admins"]:
        if row.get("disabled"):
            continue
        item = public_row(row)
        item["host"] = host
        item["port"] = port
        rows.append(item)
    return {"ok": True, "admins": rows, "host": host, "port": port}


def find_admin(data: dict, admin_id: str) -> dict:
    wanted = str(admin_id or "").strip()
    for row in data["admins"]:
        if str(row.get("id") or "") == wanted:
            return row
    raise AdminError("Администратор AmneziaVPN не найден.", 404)


def new_username(existing: set[str]) -> str:
    for _ in range(32):
        name = "amadm" + secrets.token_hex(4)
        if name in existing:
            continue
        if user_exists(name):
            continue
        return name
    raise AdminError("Не удалось подобрать имя пользователя.", 500)


def user_exists(username: str) -> bool:
    if not USERNAME_RE.match(username):
        return False
    p = run(["id", "-u", username], timeout=5.0)
    return p.returncode == 0


def docker_bin() -> str:
    found = shutil.which("docker")
    if found:
        return str(Path(found).resolve())
    return "/usr/bin/docker"


def sudoers_path(username: str) -> Path:
    return Path("/etc/sudoers.d") / f"awg-amnezia-{username}"


def sudoers_text(username: str) -> str:
    docker = docker_bin()
    return (
        f"# {SUDOERS_MARK}\n"
        f"{username} ALL=(root) NOPASSWD: {docker}\n"
    )


def install_sudoers(username: str) -> None:
    path = sudoers_path(username)
    text = sudoers_text(username)
    fd, tmp = tempfile.mkstemp(prefix="awg-amnezia-sudo-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o440)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        check = run(["visudo", "-cf", tmp], timeout=8.0)
        if check.returncode != 0:
            raise AdminError("Проверка sudoers не прошла.", 500)
        os.replace(tmp, path)
        os.chmod(path, 0o440)
        os.chown(path, 0, 0)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def remove_sudoers(username: str) -> None:
    path = sudoers_path(username)
    if path.exists():
        path.unlink()


def key_paths(admin_id: str) -> tuple[Path, Path]:
    # ssh-keygen -f NAME writes the public half to NAME.pub
    priv = keys_dir() / f"{admin_id}.key"
    return priv, Path(str(priv) + ".pub")


def generate_ed25519(admin_id: str, comment: str) -> tuple[str, str, str]:
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise AdminError("На сервере нет ssh-keygen.", 500)
    keys_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(keys_dir(), 0o700)
    priv, pub = key_paths(admin_id)
    for path in (priv, pub):
        if path.exists():
            path.unlink()
    made = run(
        [keygen, "-q", "-t", "ed25519", "-a", "64", "-N", "", "-C", comment, "-f", str(priv)],
        timeout=15.0,
    )
    if made.returncode != 0 or not priv.is_file() or not pub.is_file():
        raise AdminError("Не удалось создать ключ ED25519.", 500)
    os.chmod(priv, 0o600)
    os.chmod(pub, 0o644)
    private_text = priv.read_text(encoding="utf-8")
    public_text = pub.read_text(encoding="utf-8").strip()
    if "BEGIN" not in private_text or "PRIVATE KEY" not in private_text:
        raise AdminError("Ключ получился в неподдерживаемом формате.", 500)
    if "ENCRYPTED" in private_text or "Proc-Type:" in private_text:
        raise AdminError("Ключ должен быть без пароля.", 500)
    probe = run([keygen, "-y", "-P", "", "-f", str(priv)], timeout=8.0)
    if probe.returncode != 0:
        raise AdminError("Ключ не открывается без пароля.", 500)
    finger = run([keygen, "-lf", str(pub)], timeout=8.0)
    fingerprint = ""
    if finger.returncode == 0:
        fingerprint = (finger.stdout or "").strip().split(" ", 2)[1] if finger.stdout else ""
    return private_text, public_text, fingerprint


def home_dir(username: str) -> Path:
    p = run(["getent", "passwd", username], timeout=5.0)
    if p.returncode != 0:
        raise AdminError("Пользователь администратора не найден.", 500)
    parts = (p.stdout or "").strip().split(":")
    if len(parts) < 6 or not parts[5]:
        raise AdminError("У пользователя нет домашнего каталога.", 500)
    return Path(parts[5])


def install_authorized_key(username: str, public_text: str) -> None:
    home = home_dir(username)
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    auth = ssh_dir / "authorized_keys"
    line = public_text.strip() + "\n"
    auth.write_text(line, encoding="utf-8")
    os.chmod(ssh_dir, 0o700)
    os.chmod(auth, 0o600)
    pw = run(["id", "-u", username], timeout=5.0)
    uid = int((pw.stdout or "0").strip() or "0")
    gr = run(["id", "-g", username], timeout=5.0)
    gid = int((gr.stdout or "0").strip() or "0")
    os.chown(ssh_dir, uid, gid)
    os.chown(auth, uid, gid)


def remove_authorized_key(username: str) -> None:
    if not user_exists(username):
        return
    try:
        auth = home_dir(username) / ".ssh" / "authorized_keys"
    except AdminError:
        return
    if auth.exists():
        auth.write_text("", encoding="utf-8")
        os.chmod(auth, 0o600)


def create_system_user(username: str, display_name: str) -> None:
    comment = re.sub(r"[:\n]", " ", display_name)[:60] or "Amnezia admin"
    made = run(
        [
            "useradd",
            "--create-home",
            "--user-group",
            "--shell",
            "/bin/bash",
            "--comment",
            comment,
            username,
        ],
        timeout=15.0,
    )
    if made.returncode != 0:
        err = (made.stderr or made.stdout or "useradd failed").strip()
        raise AdminError(f"Не удалось создать пользователя {username}: {err}", 500)
    locked = run(["passwd", "-l", username], timeout=8.0)
    if locked.returncode != 0:
        raise AdminError(f"Не удалось отключить пароль пользователя {username}.", 500)
    # Keep the account out of sudo/wheel/docker. Docker is allowed only through sudoers.
    for group in ("sudo", "wheel", "docker", "adm"):
        run(["gpasswd", "-d", username, group], timeout=5.0)


def disable_system_user(username: str) -> None:
    if not user_exists(username):
        return
    remove_authorized_key(username)
    remove_sudoers(username)
    run(["passwd", "-l", username], timeout=8.0)
    nologin = "/usr/sbin/nologin" if Path("/usr/sbin/nologin").exists() else "/bin/false"
    run(["usermod", "--expiredate", "1", "--shell", nologin, username], timeout=8.0)
    run(["pkill", "-u", username], timeout=5.0)


def sshd_files() -> list[Path]:
    files = []
    main = Path("/etc/ssh/sshd_config")
    if main.is_file():
        files.append(main)
    extra = Path("/etc/ssh/sshd_config.d")
    if extra.is_dir():
        files.extend(sorted(p for p in extra.iterdir() if p.is_file() and p.suffix == ".conf"))
    return files


def ssh_port() -> int:
    port = 22
    for path in sshd_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            raw = line.split("#", 1)[0].strip()
            if not raw:
                continue
            parts = raw.split()
            if len(parts) >= 2 and parts[0].lower() == "port" and parts[1].isdigit():
                value = int(parts[1])
                if 1 <= value <= 65535:
                    port = value
    return port


def _directive_values(name: str) -> list[str]:
    found: list[str] = []
    for path in sshd_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            raw = line.split("#", 1)[0].strip()
            if not raw:
                continue
            parts = raw.split()
            if parts and parts[0].lower() == name.lower():
                found = parts[1:]
    return found


def ensure_ssh_allows(username: str) -> None:
    allow_users = _directive_values("AllowUsers")
    allow_groups = _directive_values("AllowGroups")
    changed = False
    if allow_users and username not in allow_users:
        _append_sshd_token("AllowUsers", username)
        changed = True
    if allow_groups and username not in allow_groups:
        # useradd --user-group makes the primary group match the username.
        _append_sshd_token("AllowGroups", username)
        changed = True
    if changed:
        reload_sshd()


def _append_sshd_token(directive: str, token: str) -> None:
    paths = sshd_files()
    if not paths:
        return
    # Prefer the last file that already sets the directive.
    chosen = None
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            raw = line.split("#", 1)[0].strip()
            parts = raw.split()
            if parts and parts[0].lower() == directive.lower():
                chosen = path
    if chosen is None:
        return
    text = chosen.read_text(encoding="utf-8", errors="replace")
    out = []
    done = False
    for line in text.splitlines():
        raw = line.split("#", 1)[0].strip()
        parts = raw.split()
        if not done and parts and parts[0].lower() == directive.lower():
            if token not in parts[1:]:
                line = line.rstrip() + " " + token
            done = True
        out.append(line)
    chosen.write_text("\n".join(out) + "\n", encoding="utf-8")


def reload_sshd() -> None:
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if Path(sshd).exists():
        check = run([sshd, "-t"], timeout=8.0)
        if check.returncode != 0:
            raise AdminError("Проверка sshd после правки доступа не прошла.", 500)
    for unit in ("ssh", "sshd"):
        p = run(["systemctl", "reload", unit], timeout=8.0)
        if p.returncode == 0:
            return


def _valid_host(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return bool(re.fullmatch(r"[A-Za-z0-9.-]{1,253}", text))


def share_endpoint() -> tuple[str, int]:
    host = ""
    mod = _clients_module()
    if mod is not None and hasattr(mod, "client_facing_host"):
        host = str(mod.client_facing_host() or "").strip()
    elif mod is not None and hasattr(mod, "admin_ssh_host"):
        host = str(mod.admin_ssh_host() or "").strip()
    return host, ssh_port()


def _admin_label(row: dict) -> str:
    display = re.sub(r"\s+", " ", str(row.get("name") or "")).strip()
    if display:
        return display
    return re.sub(r"\s+", " ", str(row.get("username") or "")).strip()


def _connection_name(host: str, label: str) -> str:
    mod = _clients_module()
    if mod is not None and hasattr(mod, "amnezia_connection_name"):
        return str(mod.amnezia_connection_name(host, label, admin=True))
    host_text = str(host or "").strip()
    user_text = re.sub(r"\s+", " ", str(label or "")).strip()
    return " ".join(part for part in (host_text, "admin", user_text) if part)


def _private_or_cgnat(value: str) -> bool:
    text = str(value or "").strip()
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
            or addr in ipaddress.IPv4Network("100.64.0.0/10")
        )
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def _clients_module():
    candidates = [
        Path(__file__).resolve().parent / "awg-uplink-amnezia-clients.py",
        Path("/usr/local/sbin/awg-uplink-amnezia-clients.py"),
        Path("/opt/awg-uplink/lib/awg-uplink-amnezia-clients.py"),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location("awg_amnezia_clients", path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return None


def _protocol_version(iface: dict) -> str:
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
    version = _protocol_version(iface)
    if version:
        settings["protocol_version"] = version
    for key in (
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
    ):
        val = str(iface.get(key) or "").strip()
        if val:
            settings[key] = val
    return settings


def read_share_containers() -> tuple[list[dict], str, str, str]:
    """Read live container settings. Does not write container files."""
    containers: list[dict] = []
    default = ""
    dns1 = "1.1.1.1"
    dns2 = "1.0.0.1"
    mod = _clients_module()
    if mod is None or not shutil.which("docker"):
        return containers, default, dns1, dns2
    backend = mod.DockerBackend()
    if not mod.docker_ok(backend):
        return containers, default, dns1, dns2
    for spec in mod.CONTAINERS:
        name = spec["name"]
        if not backend.container_exists(name) or not backend.container_running(name):
            continue
        conf = backend.read_file(name, spec["config"])
        if not conf:
            continue
        parsed = mod.parse_server_config(conf)
        containers.append({"container": name, "awg": server_settings_from_iface(parsed["interface"])})
        if not default:
            default = name
    if backend.container_exists("amnezia-dns") and backend.container_running("amnezia-dns"):
        containers.append({"container": "amnezia-dns", "dns": {}})
        dns1 = AMNEZIA_DNS_IP
        dns2 = AMNEZIA_DNS_IP
    if any(item.get("container") == "amnezia-awg2" for item in containers):
        default = "amnezia-awg2"
    return containers, default, dns1, dns2


def qcompress(data: bytes, level: int = 8) -> bytes:
    return len(data).to_bytes(4, "big") + zlib.compress(data, level)


def encode_vpn_uri(payload: dict) -> tuple[str, bytes]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = qcompress(raw, 8)
    uri = "vpn://" + base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")
    return uri, packed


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


def build_share(row: dict, private_text: str) -> dict:
    host, port = share_endpoint()
    if not host:
        raise AdminError("Нет публичного хоста SSH для администратора AmneziaVPN.", 400)
    if port <= 0:
        raise AdminError("Не удалось определить порт SSH.", 500)
    username = str(row.get("username") or "")
    if not username or username == "root":
        raise AdminError("Для доступа нужен отдельный пользователь, не root.", 500)
    containers, default, dns1, dns2 = read_share_containers()
    payload = {
        "format_version": FORMAT_VERSION,
        "description": _connection_name(host, _admin_label(row)),
        "hostName": host,
        "userName": username,
        "password": private_text,
        "port": port,
        "dns1": dns1,
        "dns2": dns2,
    }
    if containers:
        payload["containers"] = containers
    if default:
        payload["defaultContainer"] = default
    uri, packed = encode_vpn_uri(payload)
    return {
        "host": host,
        "port": port,
        "username": username,
        "private_key": private_text,
        "vpn_uri": uri,
        "qr_chunks": qr_chunk_payloads(packed),
        "containers": [item.get("container") for item in containers],
    }


def load_private_key(admin_id: str) -> str:
    priv, _pub = key_paths(admin_id)
    if not priv.is_file():
        raise AdminError("Закрытый ключ администратора не найден.", 404)
    text = priv.read_text(encoding="utf-8")
    if "BEGIN" not in text or "PRIVATE KEY" not in text:
        raise AdminError("Закрытый ключ администратора повреждён.", 500)
    return text


def create_admin(name: str) -> dict:
    require_root()
    display = sanitize_name(name)
    host, _port = share_endpoint()
    if not host:
        raise AdminError("Нет публичного хоста SSH для администратора AmneziaVPN.", 400)
    data = load_registry()
    existing = {str(row.get("username") or "") for row in data["admins"]}
    admin_id = secrets.token_hex(8)
    username = new_username(existing)
    private_text = ""
    try:
        create_system_user(username, display)
        private_text, public_text, fingerprint = generate_ed25519(admin_id, f"amnezia-admin:{admin_id}")
        install_authorized_key(username, public_text)
        install_sudoers(username)
        ensure_ssh_allows(username)
        host, port = share_endpoint()
        row = {
            "id": admin_id,
            "name": display,
            "username": username,
            "fingerprint": fingerprint,
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "disabled": False,
            "host": host,
            "port": port,
        }
        data["admins"].append(row)
        save_registry(data)
        share = build_share(row, private_text)
        return {"ok": True, "admin": public_row(row), "share": share}
    except Exception:
        disable_system_user(username)
        priv, pub = key_paths(admin_id)
        for path in (priv, pub):
            if path.exists():
                path.unlink()
        raise


def share_admin(admin_id: str) -> dict:
    data = load_registry()
    row = find_admin(data, admin_id)
    if row.get("disabled"):
        raise AdminError("Этот администратор уже отозван.")
    private_text = load_private_key(str(row.get("id") or ""))
    return {"ok": True, "admin": public_row(row), "share": build_share(row, private_text)}


def revoke_admin(admin_id: str) -> dict:
    require_root()
    data = load_registry()
    row = find_admin(data, admin_id)
    username = str(row.get("username") or "")
    if username == "root" or not USERNAME_RE.match(username):
        raise AdminError("Некорректный пользователь администратора.", 500)
    disable_system_user(username)
    priv, pub = key_paths(str(row.get("id") or ""))
    for path in (priv, pub):
        if path.exists():
            path.unlink()
    row["disabled"] = True
    row["revoked"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    save_registry(data)
    return {"ok": True, "admin": public_row(row)}


def disable_all() -> dict:
    require_root()
    data = load_registry()
    count = 0
    for row in data["admins"]:
        if row.get("disabled"):
            continue
        username = str(row.get("username") or "")
        if USERNAME_RE.match(username):
            disable_system_user(username)
        priv, pub = key_paths(str(row.get("id") or ""))
        for path in (priv, pub):
            if path.exists():
                path.unlink()
        row["disabled"] = True
        count += 1
    save_registry(data)
    return {"ok": True, "disabled": count}


def self_test() -> None:
    assert USERNAME_RE.match("amadmdeadbeef")
    assert not USERNAME_RE.match("root")
    settings = server_settings_from_iface(
        {
            "Address": "10.8.1.1/24",
            "ListenPort": "41820",
            "Jc": "4",
            "Jmin": "10",
            "Jmax": "50",
            "S1": "12",
            "S2": "12",
            "H1": "1",
            "H2": "2",
            "H3": "3",
            "H4": "4",
            "HeaderProtectionKey": "abc",
        }
    )
    assert settings["port"] == "41820"
    assert settings["subnet_address"] == "10.8.1.1"
    assert settings["protocol_version"] == "3.1"
    assert "PrivateKey" not in settings
    payload = {
        "format_version": 1,
        "description": _connection_name("203.0.113.10", "antspopov_phone"),
        "hostName": "203.0.113.10",
        "userName": "amadmdeadbeef",
        "password": "-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n",
        "port": 22,
    }
    uri, packed = encode_vpn_uri(payload)
    assert uri.startswith("vpn://")
    raw = zlib.decompress(packed[4:])
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded["description"] == "203.0.113.10 admin antspopov_phone"
    assert decoded["userName"] != "root"
    assert decoded["port"] == 22
    assert "password" in decoded
    assert "panel" not in json.dumps(decoded)
    chunks = qr_chunk_payloads(packed)
    assert chunks
    blob = base64.urlsafe_b64decode(chunks[0] + "=" * ((4 - len(chunks[0]) % 4) % 4))
    magic, count, chunk_id = struct.unpack(">hBB", blob[:4])
    assert magic == QR_MAGIC and count == len(chunks) and chunk_id == 0
    length = struct.unpack(">I", blob[4:8])[0]
    assert blob[8 : 8 + length] == packed[:length]
    text = sudoers_text("amadmdeadbeef")
    assert "NOPASSWD:" in text
    assert "docker" in text
    assert "ALL=(root) NOPASSWD: ALL" not in text
    assert not _private_or_cgnat("docs.bfslab.ru")
    assert _private_or_cgnat("192.168.0.109")
    assert _private_or_cgnat("100.64.0.1")
    assert not _private_or_cgnat("95.163.227.33")
    clients = Path(__file__).resolve().parent / "awg-uplink-amnezia-clients.py"
    source = clients.read_text(encoding="utf-8")
    assert "amnezia-admins" not in source
    assert "useradd" not in source
    tmp = Path(tempfile.mkdtemp(prefix="awg-amn-admin-"))
    old_cfg = os.environ.get("AWG_WEBUI_CFG_DIR")
    old_reg = os.environ.get("AWG_AMNEZIA_ADMINS_FILE")
    os.environ["AWG_WEBUI_CFG_DIR"] = str(tmp)
    os.environ["AWG_AMNEZIA_ADMINS_FILE"] = str(tmp / "amnezia-admins.json")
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
        (tmp / "webui.env").write_text(
            "AWG_UI_DOMAIN=docs.bfslab.ru\nAWG_UI_TLS_MODE=letsencrypt\n",
            encoding="utf-8",
        )
        host, _port = share_endpoint()
        assert host == "docs.bfslab.ru"
        assert host != "192.168.0.109"
        assert _admin_label({"name": "antspopov_phone", "username": "amadmdeadbeef"}) == "antspopov_phone"
        assert _admin_label({"name": "", "username": "amadmdeadbeef"}) == "amadmdeadbeef"
        assert _connection_name(host, "antspopov_phone") == "docs.bfslab.ru admin antspopov_phone"
        share = build_share(
            {"id": "a1", "name": "antspopov_phone", "username": "amadmdeadbeef"},
            "-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n",
        )
        share_uri = str(share.get("vpn_uri") or "")
        assert share_uri.startswith("vpn://")
        packed = base64.urlsafe_b64decode(share_uri[6:] + "=" * ((4 - len(share_uri[6:]) % 4) % 4))
        share_obj = json.loads(zlib.decompress(packed[4:]).decode("utf-8"))
        assert share_obj["description"] == "docs.bfslab.ru admin antspopov_phone"
        assert share_obj["hostName"] == "docs.bfslab.ru"
        assert share_obj["userName"] == "amadmdeadbeef"
        assert "amadmdeadbeef" not in share_obj["description"]
        fallback = build_share(
            {"id": "a1", "name": "", "username": "amadmdeadbeef"},
            "-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n",
        )
        fallback_uri = str(fallback.get("vpn_uri") or "")
        packed = base64.urlsafe_b64decode(fallback_uri[6:] + "=" * ((4 - len(fallback_uri[6:]) % 4) % 4))
        fallback_obj = json.loads(zlib.decompress(packed[4:]).decode("utf-8"))
        assert fallback_obj["description"] == "docs.bfslab.ru admin amadmdeadbeef"
        (tmp / "amnezia-admins.json").write_text(
            json.dumps(
                {
                    "admins": [
                        {"id": "a1", "name": "keep", "username": "amadmdeadbeef", "disabled": False},
                        {"id": "a2", "name": "gone", "username": "amadmfeedface", "disabled": True},
                    ]
                }
            ),
            encoding="utf-8",
        )
        listed = list_admins()
        assert [row["id"] for row in listed["admins"]] == ["a1"]
        assert listed["host"] == "docs.bfslab.ru"
        assert listed["admins"][0]["host"] == "docs.bfslab.ru"
        (tmp / "access.json").write_text(
            json.dumps({"public_ip": "168.222.192.214", "domain": ""}),
            encoding="utf-8",
        )
        listed = list_admins()
        assert listed["host"] == "168.222.192.214"
        assert listed["admins"][0]["host"] == "168.222.192.214"
        assert _connection_name(listed["host"], "antspopov_phone") == "168.222.192.214 admin antspopov_phone"
        share = build_share(
            {"id": "a1", "name": "antspopov_phone", "username": "amadmdeadbeef"},
            "-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----\n",
        )
        share_uri = str(share.get("vpn_uri") or "")
        packed = base64.urlsafe_b64decode(share_uri[6:] + "=" * ((4 - len(share_uri[6:]) % 4) % 4))
        share_obj = json.loads(zlib.decompress(packed[4:]).decode("utf-8"))
        assert share_obj["description"] == "168.222.192.214 admin antspopov_phone"
        assert share_obj["hostName"] == "168.222.192.214"
        assert "amadmdeadbeef" not in share_obj["description"]
    finally:
        if old_cfg is None:
            os.environ.pop("AWG_WEBUI_CFG_DIR", None)
        else:
            os.environ["AWG_WEBUI_CFG_DIR"] = old_cfg
        if old_reg is None:
            os.environ.pop("AWG_AMNEZIA_ADMINS_FILE", None)
        else:
            os.environ["AWG_AMNEZIA_ADMINS_FILE"] = old_reg
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AmneziaVPN management admins")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("self-test")
    sub.add_parser("disable-all")
    created = sub.add_parser("create")
    created.add_argument("--name", required=True)
    shared = sub.add_parser("share")
    shared.add_argument("--id", required=True)
    revoked = sub.add_parser("revoke")
    revoked.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "self-test":
            self_test()
            return 0
        with admins_lock():
            if args.cmd == "list":
                payload = list_admins()
            elif args.cmd == "create":
                payload = create_admin(args.name)
            elif args.cmd == "share":
                payload = share_admin(args.id)
            elif args.cmd == "revoke":
                payload = revoke_admin(args.id)
            elif args.cmd == "disable-all":
                payload = disable_all()
            else:
                raise AdminError("unknown command")
        json.dump(payload, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    except AdminError as ex:
        json.dump({"ok": False, "error": str(ex)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 2 if ex.status < 500 else 1
    except Exception:
        json.dump({"ok": False, "error": "Внутренняя ошибка администраторов AmneziaVPN."}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        print("amnezia-admins: internal error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
