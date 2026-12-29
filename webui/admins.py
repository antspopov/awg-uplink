#!/usr/bin/env python3
"""Panel administrator accounts: hashed passwords, digest HA1, env migration."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

REALM = "AWG Split Gate webui"
DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "change-me"
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MAX_PASSWORD_LEN = 256


def cfg_dir() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))


def admins_file() -> Path:
    override = os.environ.get("AWG_WEBUI_ADMINS_FILE", "").strip()
    if override:
        return Path(override)
    return cfg_dir() / "admins.json"


def env_file() -> Path:
    return cfg_dir() / "webui.env"


def sessions_file() -> Path:
    return Path(os.environ.get("AWG_WEBUI_SESSIONS_FILE", "/var/lib/awg-uplink-webui/sessions.json"))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def digest_ha1(password: str, realm: str = REALM) -> str:
    """HA1 for digest login. Username is omitted so rename does not need the password."""
    return sha256_hex(f"{realm}:{password}")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n_s, r_s, p_s, salt_b64, hash_b64 = stored.split("$")
        if kind != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = _b64d(salt_b64)
        expected = _b64d(hash_b64)
        got = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(got, expected)
    except Exception:
        return False


def validate_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.match(name):
        raise ValueError("Логин: 1–64 символа, латиница, цифры, точка, подчёркивание или дефис.")
    return name


def validate_password(password: str) -> str:
    if not isinstance(password, str) or password == "":
        raise ValueError("Пароль не может быть пустым.")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError("Пароль слишком длинный.")
    return password


def make_admin_record(username: str, password: str, realm: str = REALM) -> dict:
    name = validate_username(username)
    pwd = validate_password(password)
    return {
        "username": name,
        "password_hash": hash_password(pwd),
        "ha1": digest_ha1(pwd, realm),
    }


def _empty_store(realm: str = REALM) -> dict:
    return {"version": 1, "realm": realm, "admins": []}


def _normalize_store(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("admins.json повреждён")
    admins_in = raw.get("admins")
    if not isinstance(admins_in, list):
        raise ValueError("admins.json повреждён")
    realm = str(raw.get("realm") or REALM)
    admins: list[dict] = []
    seen: set[str] = set()
    for item in admins_in:
        if not isinstance(item, dict):
            continue
        username = str(item.get("username") or "").strip()
        password_hash = str(item.get("password_hash") or "").strip()
        ha1 = str(item.get("ha1") or "").strip()
        if not username or not password_hash or not ha1:
            continue
        if username in seen:
            continue
        seen.add(username)
        admins.append({"username": username, "password_hash": password_hash, "ha1": ha1})
    return {"version": 1, "realm": realm, "admins": admins}


class _AdminsLock:
    def __init__(self, path: Path):
        self.path = path
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = open(self.lock_path, "a+", encoding="utf-8")
        fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
            finally:
                self.fd.close()
                self.fd = None
        return False


def _read_store_unlocked(path: Path) -> dict | None:
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    store = _normalize_store(raw)
    if not store["admins"]:
        raise ValueError("admins.json не содержит администраторов")
    return store


def _write_store_unlocked(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(store, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_store() -> dict:
    path = admins_file()
    with _AdminsLock(path):
        store = _read_store_unlocked(path)
        if store is None:
            raise FileNotFoundError(str(path))
        return store


def list_usernames() -> list[str]:
    store = load_store()
    return [a["username"] for a in store["admins"]]


def find_admin(username: str) -> dict | None:
    name = (username or "").strip()
    if not name:
        return None
    try:
        store = load_store()
    except (FileNotFoundError, ValueError, json.JSONDecodeError, OSError):
        return None
    for admin in store["admins"]:
        if admin["username"] == name:
            return admin
    return None


def admin_exists(username: str) -> bool:
    return find_admin(username) is not None


def _read_env_map(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _env_credentials() -> tuple[str, str]:
    user = (os.environ.get("AWG_UI_USER") or "").strip()
    pwd = (os.environ.get("AWG_UI_PASS") or "").strip()
    file_vals = _read_env_map(env_file())
    if not user:
        user = (file_vals.get("AWG_UI_USER") or "").strip()
    if not pwd:
        pwd = (file_vals.get("AWG_UI_PASS") or "").strip()
    return user, pwd


def scrub_env_password() -> None:
    """Remove plaintext AWG_UI_PASS from webui.env after hashes are stored."""
    path = env_file()
    if not path.is_file():
        return
    try:
        original = path.read_text(encoding="utf-8")
    except OSError:
        return
    lines = original.splitlines(keepends=True)
    kept = [ln for ln in lines if not ln.lstrip().startswith("AWG_UI_PASS=")]
    if kept == lines:
        return
    text = "".join(kept)
    if text and not text.endswith("\n"):
        text += "\n"
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
    os.environ.pop("AWG_UI_PASS", None)


def ensure_admins_migrated() -> dict:
    """Create hashed admins from env on first start. Existing store is left intact."""
    path = admins_file()
    with _AdminsLock(path):
        store = None
        if path.is_file():
            store = _read_store_unlocked(path)
        if store is None:
            user, pwd = _env_credentials()
            if not user or not pwd:
                raise SystemExit(
                    "Нет файла администраторов и нет AWG_UI_USER/AWG_UI_PASS для переноса. "
                    "Задайте учётные данные или выполните сброс администратора."
                )
            store = _empty_store()
            store["admins"] = [make_admin_record(user, pwd, store["realm"])]
            _write_store_unlocked(path, store)
        scrub_env_password()
        return store


def reset_to_default() -> dict:
    path = admins_file()
    with _AdminsLock(path):
        store = _empty_store()
        store["admins"] = [make_admin_record(DEFAULT_USERNAME, DEFAULT_PASSWORD, store["realm"])]
        _write_store_unlocked(path, store)
    scrub_env_password()
    sess = sessions_file()
    try:
        if sess.is_file():
            sess.write_text("{}\n", encoding="utf-8")
            os.chmod(sess, 0o600)
    except OSError:
        pass
    return store


def create_admin(username: str, password: str) -> None:
    path = admins_file()
    record = make_admin_record(username, password)
    with _AdminsLock(path):
        store = _read_store_unlocked(path)
        if store is None:
            raise ValueError("Файл администраторов не найден.")
        if any(a["username"] == record["username"] for a in store["admins"]):
            raise ValueError("Такой логин уже есть.")
        store["admins"].append(record)
        _write_store_unlocked(path, store)


def rename_admin(username: str, new_username: str) -> str:
    old = validate_username(username)
    new = validate_username(new_username)
    path = admins_file()
    with _AdminsLock(path):
        store = _read_store_unlocked(path)
        if store is None:
            raise ValueError("Файл администраторов не найден.")
        if old == new:
            return new
        if any(a["username"] == new for a in store["admins"]):
            raise ValueError("Такой логин уже есть.")
        found = False
        for admin in store["admins"]:
            if admin["username"] == old:
                admin["username"] = new
                found = True
                break
        if not found:
            raise ValueError("Администратор не найден.")
        _write_store_unlocked(path, store)
    return new


def set_admin_password(username: str, password: str) -> None:
    name = validate_username(username)
    pwd = validate_password(password)
    path = admins_file()
    with _AdminsLock(path):
        store = _read_store_unlocked(path)
        if store is None:
            raise ValueError("Файл администраторов не найден.")
        found = False
        for admin in store["admins"]:
            if admin["username"] == name:
                admin["password_hash"] = hash_password(pwd)
                admin["ha1"] = digest_ha1(pwd, store["realm"])
                found = True
                break
        if not found:
            raise ValueError("Администратор не найден.")
        _write_store_unlocked(path, store)


def delete_admin(username: str) -> None:
    name = validate_username(username)
    path = admins_file()
    with _AdminsLock(path):
        store = _read_store_unlocked(path)
        if store is None:
            raise ValueError("Файл администраторов не найден.")
        if len(store["admins"]) <= 1:
            raise ValueError("Нельзя удалить последнего администратора.")
        next_admins = [a for a in store["admins"] if a["username"] != name]
        if len(next_admins) == len(store["admins"]):
            raise ValueError("Администратор не найден.")
        store["admins"] = next_admins
        _write_store_unlocked(path, store)


def public_admin_list() -> list[dict]:
    store = load_store()
    return [{"username": a["username"]} for a in store["admins"]]


def cli(argv: list[str] | None = None) -> int:
    import argparse
    import subprocess
    import sys

    parser = argparse.ArgumentParser(description="AWG Split Gate panel administrators")
    parser.add_argument("command", choices=("migrate", "reset", "list"))
    args = parser.parse_args(argv)

    if args.command == "migrate":
        store = ensure_admins_migrated()
        print(f"Администраторов: {len(store['admins'])}")
        return 0

    if args.command == "list":
        try:
            names = list_usernames()
        except Exception as ex:
            print(f"Не удалось прочитать администраторов: {ex}", file=sys.stderr)
            return 1
        for name in names:
            print(name)
        return 0

    reset_to_default()
    restarted = False
    if os.geteuid() == 0:
        rc = subprocess.run(
            ["systemctl", "restart", "awg-uplink-webui.service"],
            capture_output=True,
            text=True,
        )
        restarted = rc.returncode == 0
    print("Администратор панели сброшен к значению по умолчанию.")
    print(f"Логин: {DEFAULT_USERNAME}")
    print("Пароль: значение по умолчанию из документации.")
    if restarted:
        print("Сервис awg-uplink-webui перезапущен, прежние сессии сброшены.")
    else:
        print("Перезапустите awg-uplink-webui, чтобы сбросить текущие сессии.")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
