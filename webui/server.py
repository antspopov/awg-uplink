#!/usr/bin/env python3
import argparse
import base64
import calendar
import hashlib
import hmac
import html as html_lib
import ipaddress
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import zlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import admins as panel_admins

_fw_lib = Path(__file__).resolve().parent.parent / "lib"
if _fw_lib.is_dir() and str(_fw_lib) not in sys.path:
    sys.path.insert(0, str(_fw_lib))
if Path("/usr/local/sbin/awg_uplink_fw_services.py").is_file() and "/usr/local/sbin" not in sys.path:
    sys.path.insert(0, "/usr/local/sbin")
import awg_uplink_fw_services as fwsvc


def _require_env(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise SystemExit(f"Missing required env: {name}")
    return v


def _normalize_base_path(p: str) -> str:
    p = (p or "/").strip()
    if not p.startswith("/"):
        p = "/" + p
    if not p.endswith("/"):
        p = p + "/"
    return p


def _env_bool(name: str, default: bool = False) -> bool:
    raw = str(os.environ.get(name, "")).strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "y")


def _amnezia_clients_script() -> str:
    candidates = [
        "/usr/local/sbin/awg-uplink-amnezia-clients.py",
        str(Path(__file__).resolve().parent.parent / "lib" / "awg-uplink-amnezia-clients.py"),
        str(Path("/opt/awg-uplink/lib/awg-uplink-amnezia-clients.py")),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return candidates[0]


def _amnezia_client_routes_script() -> str:
    candidates = [
        "/usr/local/sbin/awg-uplink-amnezia-client-routes.py",
        str(Path(__file__).resolve().parent.parent / "lib" / "awg-uplink-amnezia-client-routes.py"),
        str(Path("/opt/awg-uplink/lib/awg-uplink-amnezia-client-routes.py")),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return candidates[0]


_CLIENT_ROUTES_MODULE = None


def _load_client_routes_module():
    global _CLIENT_ROUTES_MODULE
    if _CLIENT_ROUTES_MODULE is not None:
        return _CLIENT_ROUTES_MODULE
    script = _amnezia_client_routes_script()
    path = Path(script)
    if not path.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("awg_uplink_amnezia_client_routes", path)
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _CLIENT_ROUTES_MODULE = mod
    return mod


AMNEZIA_USER_ROUTES = frozenset({"common", "egress", "tunnel", "geo"})


def _amnezia_install_script() -> str:
    candidates = [
        "/usr/local/sbin/awg-uplink-amnezia-install.sh",
        str(Path(__file__).resolve().parent.parent / "lib" / "awg-uplink-amnezia-install.sh"),
        str(Path("/opt/awg-uplink/lib/awg-uplink-amnezia-install.sh")),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return candidates[0]


def _amnezia_admins_script() -> str:
    candidates = [
        "/usr/local/sbin/awg-uplink-amnezia-admins.py",
        str(Path(__file__).resolve().parent.parent / "lib" / "awg-uplink-amnezia-admins.py"),
        str(Path("/opt/awg-uplink/lib/awg-uplink-amnezia-admins.py")),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return candidates[0]


def _run_amnezia_admins(args: list[str], timeout: float = 40.0) -> tuple[int, dict]:
    script = _amnezia_admins_script()
    if not Path(script).is_file():
        return 1, {"ok": False, "error": "Скрипт администраторов AmneziaVPN не установлен."}
    try:
        rc, out, err = _run(["python3", script, *args], timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, {"ok": False, "error": "Управление администраторами AmneziaVPN не ответило вовремя."}
    payload: dict = {}
    try:
        parsed = json.loads(out or "{}")
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = {"ok": False, "error": "Некорректный ответ администраторов AmneziaVPN."}
    if rc != 0 and payload.get("ok") is not False:
        payload = {"ok": False, "error": (err or "ошибка администраторов AmneziaVPN").strip()}
    return rc, payload


def _run_amnezia_clients(args: list[str], timeout: float = 40.0) -> tuple[int, dict]:
    script = _amnezia_clients_script()
    if not Path(script).is_file():
        return 1, {"ok": False, "error": "Скрипт управления пользователями AmneziaVPN не установлен."}
    try:
        rc, out, err = _run(["python3", script, *args], timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, {"ok": False, "error": "Управление пользователями AmneziaVPN не ответило вовремя."}
    payload: dict = {}
    try:
        parsed = json.loads(out or "{}")
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = {"ok": False, "error": "Некорректный ответ управления AmneziaVPN."}
    if rc != 0 and payload.get("ok") is not False:
        payload = {"ok": False, "error": (err or out or "ошибка управления AmneziaVPN").strip()}
    return rc, payload


def _webui_sessions_file() -> Path:
    return Path(os.environ.get("AWG_WEBUI_SESSIONS_FILE", "/var/lib/awg-uplink-webui/sessions.json"))


def _load_webui_sessions_from_disk() -> dict[str, dict]:
    """Restore cookie sessions across webui process restarts (tokens still valid by exp)."""
    p = _webui_sessions_file()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    out: dict[str, dict] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or len(k) > 256:
            continue
        if not isinstance(v, dict):
            continue
        exp = v.get("exp")
        u = v.get("u")
        if not isinstance(exp, (int, float)) or exp < now:
            continue
        if not isinstance(u, str) or not u.strip():
            continue
        out[k] = {"u": u, "exp": float(exp)}
    return out


def _save_webui_sessions_to_disk(sessions: dict[str, dict]) -> None:
    p = _webui_sessions_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(sessions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _json_bytes(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def _run(cmd: list[str], timeout: float = 2.5) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


_DEV_VERSION_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)-dev(?:[.\s+-]+([0-9a-f]+))?$",
    re.IGNORECASE,
)


def _normalize_version_string(s: str) -> str:
    return " ".join((s or "").strip().lower().lstrip("v").split())


def _semver_tuple(s: str) -> tuple[int, int, int]:
    t = (s or "").strip().lower().lstrip("v")
    if not t:
        return (0, 0, 0)
    chunk = t.split("-", 1)[0].strip()
    parts = chunk.split(".")
    nums: list[int] = []
    for p in parts[:3]:
        acc = ""
        for ch in p:
            if ch.isdigit():
                acc += ch
            else:
                break
        nums.append(int(acc) if acc else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _plain_version(s: str) -> str:
    major, minor, patch = _semver_tuple(s)
    return f"{major}.{minor}.{patch}"


def _parse_dev_version(s: str) -> tuple[tuple[int, int, int], str] | None:
    """Return ((major, minor, patch), commit) for 2.0.0-dev plus an optional commit."""
    m = _DEV_VERSION_RE.match(_normalize_version_string(s))
    if not m:
        return None
    return ((int(m.group(1)), int(m.group(2)), int(m.group(3))), (m.group(4) or "").lower())


def _is_dev_version(s: str) -> bool:
    return _parse_dev_version(s) is not None


def _short_commit(sha: str) -> str:
    hex_only = re.sub(r"[^0-9a-fA-F]", "", sha or "")
    return hex_only[:7].lower()


def _format_dev_version(version: str, commit: str) -> str:
    base = _plain_version(version)
    short = _short_commit(commit)
    if short:
        return f"{base}-dev {short}"
    return f"{base}-dev"


def _version_strings_equal(a: str, b: str) -> bool:
    na, nb = _normalize_version_string(a), _normalize_version_string(b)
    if na == nb:
        return True
    pa, pb = _parse_dev_version(a), _parse_dev_version(b)
    if not pa or not pb or pa[0] != pb[0]:
        return False
    ca, cb = pa[1], pb[1]
    if not ca and not cb:
        return True
    if ca and cb and (ca.startswith(cb) or cb.startswith(ca)):
        return True
    return False


def _semver_gt(a: str, b: str) -> bool:
    """True when version a should be treated as newer than version b.

    Plain major.minor.patch stays the release compare. A same-number
    2.0.0-dev plus commit is newer than plain 2.0.0, and a different
    commit on that same dev line is newer when the strings differ.
    """
    ta, tb = _semver_tuple(a), _semver_tuple(b)
    if ta != tb:
        return ta > tb
    if _version_strings_equal(a, b):
        return False
    return _is_dev_version(a) or _is_dev_version(b)


def _fetch_remote_version(repo: str, branch: str) -> str:
    """VERSION с GitHub: raw + Contents API (API не зависит от CDN-кэша raw.githubusercontent.com)."""
    found: list[str] = []
    br_q = urllib.parse.quote(branch, safe="")
    try:
        v = _http_get_text(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION", timeout=10.0)
        v = v.splitlines()[0].strip() if v else ""
        if v:
            found.append(v)
    except Exception:
        pass
    try:
        data = _http_get_json(
            f"https://api.github.com/repos/{repo}/contents/VERSION?ref={br_q}",
            timeout=12.0,
        )
        if isinstance(data, dict) and str(data.get("encoding") or "") == "base64":
            raw = base64.b64decode(str(data.get("content") or ""))
            v = raw.decode("utf-8", errors="replace").splitlines()[0].strip()
            if v:
                found.append(v)
    except Exception:
        pass
    if not found:
        return ""
    best = found[0]
    for v in found[1:]:
        if _semver_gt(v, best):
            best = v
        elif not _semver_gt(best, v) and not _version_strings_equal(v, best):
            # Same numeric line: prefer the later source (Contents API).
            best = v
    if (branch or "").strip().lower() == "dev" or _is_dev_version(best):
        return _format_dev_version(best, _fetch_branch_commit(repo, branch))
    return best


def _commit_sha(value: str) -> str:
    hex_only = re.sub(r"[^0-9a-fA-F]", "", value or "")
    if len(hex_only) >= 7:
        return hex_only.lower()
    return ""


def _fetch_branch_commit_atom(repo: str, branch: str) -> str:
    """Branch tip from the public commits feed. This is not the REST commits API."""
    br_q = urllib.parse.quote(branch, safe="")
    try:
        text = _http_get_text(
            f"https://github.com/{repo}/commits/{br_q}.atom?t={int(time.time())}",
            timeout=12.0,
        )
    except Exception:
        return ""
    m = re.search(r"Grit::Commit/([0-9a-fA-F]{7,40})", text or "")
    return _commit_sha(m.group(1) if m else "")


def _fetch_branch_commit_git(repo: str, branch: str) -> str:
    try:
        p = subprocess.run(
            ["git", "ls-remote", f"https://github.com/{repo}.git", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=20.0,
        )
    except Exception:
        return ""
    if p.returncode != 0:
        return ""
    line = (p.stdout or "").splitlines()[0] if p.stdout else ""
    sha = line.split()[0] if line.split() else ""
    return _commit_sha(sha)


def _fetch_branch_commit_api(repo: str, branch: str) -> str:
    br_q = urllib.parse.quote(branch, safe="")
    try:
        data = _http_get_json(
            f"https://api.github.com/repos/{repo}/commits/{br_q}",
            timeout=12.0,
        )
        if isinstance(data, dict):
            return _commit_sha(str(data.get("sha") or ""))
    except Exception:
        pass
    return ""


def _fetch_branch_commit(repo: str, branch: str) -> str:
    """Resolve the branch commit. Call the commits API only when the feed and git have no SHA."""
    for getter in (
        _fetch_branch_commit_git,
        _fetch_branch_commit_atom,
        _fetch_branch_commit_api,
    ):
        sha = getter(repo, branch)
        if sha:
            return sha
    return ""


def _dev_commit_sidecar_path() -> Path:
    return Path(__file__).resolve().parent.parent / ".dev-commit"


def _restore_dev_version_commit() -> None:
    """If VERSION is 2.0.0-dev without a commit, write the short commit back."""
    cur = _read_installed_app_version()
    parsed = _parse_dev_version(cur)
    if not parsed or parsed[1]:
        return
    sha = _commit_sha(_read_text(str(_dev_commit_sidecar_path()), ""))
    if not sha:
        repo = (os.environ.get("AWG_UI_UPDATE_REPO") or "antspopov/awg-uplink").strip()
        if "/" not in repo:
            repo = "antspopov/awg-uplink"
        sha = _fetch_branch_commit(repo, "dev")
    short = _short_commit(sha)
    if not short:
        return
    ver_path = Path(__file__).resolve().parent.parent / "VERSION"
    try:
        _write_text(str(ver_path), f"{_plain_version(cur)}-dev {short}\n")
    except Exception:
        pass


def _http_get_text(url: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "awg-uplink-webui-update/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def _http_get_json(url: str, timeout: float = 10.0):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "awg-uplink-webui-update/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _parse_changelog_section(text: str, version: str) -> str:
    ver = str(version or "").strip()
    if not ver or not text:
        return ""
    hdr = re.compile(rf"^#{{1,3}}\s*\[?{re.escape(ver)}\]?\s*(?:\s|$)", re.IGNORECASE)
    any_hdr = re.compile(r"^#{1,3}\s+")
    body: list[str] = []
    in_section = False
    for line in text.splitlines():
        s = line.strip()
        if hdr.match(s):
            in_section = True
            continue
        if in_section and any_hdr.match(s) and not hdr.match(s):
            break
        if in_section:
            body.append(line.rstrip())
    return "\n".join(body).strip()


_CHANGELOG_VER_HDR = re.compile(
    r"^#{1,3}\s*\[?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?)\]?\s*(?:\s|$)",
    re.IGNORECASE,
)


def _split_changelog_sections(text: str) -> list[tuple[str, str]]:
    """Список (version, body) в порядке файла."""
    if not text:
        return []
    sections: list[tuple[str, str]] = []
    cur_ver = ""
    cur_lines: list[str] = []
    for line in text.splitlines():
        m = _CHANGELOG_VER_HDR.match(line.strip())
        if m:
            if cur_ver:
                sections.append((cur_ver, "\n".join(cur_lines).strip()))
            cur_ver = m.group(1).strip()
            cur_lines = []
            continue
        if cur_ver:
            cur_lines.append(line.rstrip())
    if cur_ver:
        sections.append((cur_ver, "\n".join(cur_lines).strip()))
    return sections


def _parse_changelog_range(text: str, current: str, latest: str) -> str:
    """Все секции CHANGELOG с версией (current, latest] — для пропуска нескольких релизов."""
    cur = str(current or "").strip()
    lat = str(latest or "").strip()
    if not lat or not text:
        return ""
    picked: list[tuple[tuple[int, int, int], str, str]] = []
    for ver, body in _split_changelog_sections(text):
        if not ver or not body:
            continue
        if cur and not (_semver_tuple(ver) > _semver_tuple(cur)):
            continue
        if _semver_tuple(ver) > _semver_tuple(lat):
            continue
        picked.append((_semver_tuple(ver), ver, body))
    if not picked:
        return _parse_changelog_section(text, lat) or _parse_changelog_section(text, _plain_version(lat))
    picked.sort(key=lambda x: x[0], reverse=True)
    blocks = [f"## {ver}\n{body}" for _, ver, body in picked]
    return "\n\n".join(blocks).strip()


def _mtproto_upstream_reload_keys(parsed: dict) -> tuple[str, str]:
    up = parsed.get("upstream", {})
    if not isinstance(up, dict):
        up = {}
    typ = str(up.get("type", "") or "").strip().lower()
    tun = parsed.get("upstream.tunnel", {})
    if not isinstance(tun, dict):
        tun = {}
    iface = str(tun.get("interface", "") or "").strip()
    return typ, iface


def _mtproto_cfg_requires_full_restart(before_text: str, after_text: str) -> bool:
    """MTProto logs restart required for upstream mode, tunnel iface, middle_proxy_nat_ip, mask_port."""
    if not before_text.strip() or not after_text.strip():
        return False
    before = _parse_simple_toml(before_text)
    after = _parse_simple_toml(after_text)
    if _mtproto_upstream_reload_keys(before) != _mtproto_upstream_reload_keys(after):
        return True
    for section, key in (("server", "middle_proxy_nat_ip"),):
        bsec = before.get(section, {})
        asec = after.get(section, {})
        if not isinstance(bsec, dict):
            bsec = {}
        if not isinstance(asec, dict):
            asec = {}
        bval = str(bsec.get(key, "") or "").strip()
        aval = str(asec.get(key, "") or "").strip()
        if bval != aval:
            return True
    bc = before.get("censorship", {})
    ac = after.get("censorship", {})
    if not isinstance(bc, dict):
        bc = {}
    if not isinstance(ac, dict):
        ac = {}
    try:
        bmp = int(bc.get("mask_port", 0) or 0)
    except Exception:
        bmp = 0
    try:
        amp = int(ac.get("mask_port", 0) or 0)
    except Exception:
        amp = 0
    return bmp != amp


def _reload_or_restart_service(
    unit: str,
    reload_timeout: float = 8.0,
    restart_timeout: float = 20.0,
    *,
    force_restart: bool = False,
) -> tuple[int, str, str, str]:
    """
    Try systemctl reload first to avoid short connection drops,
    fallback to restart when reload is unsupported or fails.
    When force_restart is set, skip reload (needed when mtproto-proxy accepts
    SIGHUP but still runs with old upstream/NAT settings).
    Returns (rc, out, err, action), where action is "reload" or "restart".
    """
    u = str(unit or "").strip()
    if not u:
        return 1, "", "empty unit name", "restart"
    if force_restart:
        rc, out, err = _run(["systemctl", "restart", u], timeout=restart_timeout)
        return rc, out, err, "restart"
    rc, out, err = _run(["systemctl", "reload", u], timeout=reload_timeout)
    if rc == 0:
        return rc, out, err, "reload"
    rc, out, err = _run(["systemctl", "restart", u], timeout=restart_timeout)
    return rc, out, err, "restart"


def _schedule_mtproto_user_config_restart(unit: str, defer_s: float = 0.25, restart_timeout: float = 25.0) -> None:
    """
    MTProto picks up [access.users] changes only after a full restart; reload is not enough.
    When the browser uses the same :443 front (e.g. via the proxy), an in-request restart
    drops the TCP session and breaks the API call. Schedule restart after a short defer so
    the HTTP response can be delivered first.
    """

    def _worker():
        try:
            time.sleep(defer_s)
        except Exception:
            pass
        u = str(unit or "").strip()
        if not u:
            return
        rc, out, err = _run(["systemctl", "restart", u], timeout=restart_timeout)
        if rc != 0:
            msg = (err or out or "unknown error").strip()
            print(f"[awg-webui] deferred systemctl restart failed for {u}: {msg}", flush=True)

    threading.Thread(target=_worker, daemon=True).start()


def _read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return default


def _read_installed_app_version() -> str:
    """Single-line version from /opt/awg-uplink/VERSION (next to webui/)."""
    p = Path(__file__).resolve().parent.parent / "VERSION"
    raw = _read_text(str(p), "").strip()
    if raw:
        return raw.splitlines()[0].strip()
    return "0.0.0"


def _write_text(path: str, data: str):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


def _validate_toml_text(cfg_text: str) -> tuple[bool, str]:
    try:
        tomllib.loads(cfg_text)
        return True, ""
    except Exception as ex:
        return False, str(ex)


_AMNEZIA_INSTALL_LOCK = threading.Lock()
_AMNEZIA_INSTALL_STATE: dict = {
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "ok": None,
    "error": "",
    "log": "",
}

_MTPROTO_INSTALL_LOCK = threading.Lock()
_MTPROTO_INSTALL_STATE: dict = {
    "running": False,
    "action": "",
    "started_at": 0,
    "finished_at": 0,
    "ok": None,
    "error": "",
    "warnings": [],
    "phase": "",
}


def _mtproto_install_status_path() -> Path:
    return Path(os.environ.get("AWG_WEBUI_STATE_DIR", "/var/lib/awg-uplink-webui")) / "mtproto-install-status.json"


def _persist_mtproto_install_status(state: dict) -> None:
    path = _mtproto_install_status_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _load_mtproto_install_status() -> None:
    path = _mtproto_install_status_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return
    if not isinstance(raw, dict):
        return
    with _MTPROTO_INSTALL_LOCK:
        _MTPROTO_INSTALL_STATE.update(raw)
        if _MTPROTO_INSTALL_STATE.get("running"):
            _MTPROTO_INSTALL_STATE["running"] = False
            if _MTPROTO_INSTALL_STATE.get("ok") is not True:
                _MTPROTO_INSTALL_STATE["ok"] = False
                _MTPROTO_INSTALL_STATE["phase"] = "failed"
                if not str(_MTPROTO_INSTALL_STATE.get("error") or "").strip():
                    _MTPROTO_INSTALL_STATE["error"] = "установка MTProto прервана перезапуском панели"
        _persist_mtproto_install_status(dict(_MTPROTO_INSTALL_STATE))

_ASYNC_OPS_LOCK = threading.Lock()
_ASYNC_OPS: dict[str, dict] = {}

_UPDATE_CHECK_LOCK = threading.Lock()
_UPDATE_CHECK_CACHE: dict[str, tuple[float, dict]] = {}
_UPDATE_CHECK_TTL_SEC = 120.0
_UPDATE_SETTINGS_LOCK = threading.Lock()
_UPDATE_CHANNEL_CHOICES = ("main", "dev")


def _sanitize_tunnel_config(cfg_text: str) -> str:
    lines = cfg_text.splitlines()
    out: list[str] = []
    in_iface = False
    saw_iface = False
    table_written = False
    table_pending = False

    def flush_table_if_needed():
        nonlocal table_pending, table_written
        if table_pending and not table_written:
            out.append("Table = off")
            table_written = True
            table_pending = False

    for raw in lines:
        line = raw.rstrip("\r\n")
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            flush_table_if_needed()
            sec = s[1:-1].strip().lower()
            in_iface = sec == "interface"
            if in_iface:
                saw_iface = True
                table_written = False
                table_pending = True
            out.append(line)
            continue

        if in_iface:
            # Remove DNS lines and all routing hooks for this stage.
            # AWG obfuscation keys (2.0 and 3.1) are preserved as-is:
            # Jc/Jmin/Jmax, S1–S4, H1–H4, I1–I5, HeaderProtectionKey,
            # ContentPaddingAddition, RekeyAfterTime, RekeyTimeout, RejectAfterTime,
            # KeepaliveTimeout, MaxHandshakeAttempts, RandomTrailers, DisableCookies.
            if re.match(r"^\s*DNS\s*=", line):
                continue
            if re.match(r"^\s*PostUp\s*=", line) or re.match(r"^\s*PostDown\s*=", line):
                continue
            # Remove empty Amnezia I* keys (awg-quick on older tools chokes on I1=).
            m_i = re.match(r"^\s*I[0-9]+\s*=\s*(.*)$", line)
            if m_i and not m_i.group(1).strip():
                continue
            # Force table off and avoid duplicates.
            if re.match(r"^\s*Table\s*=", line):
                if not table_written:
                    out.append("Table = off")
                    table_written = True
                table_pending = False
                continue

        if re.match(r"^\s*AllowedIPs\s*=", line):
            pfx = re.match(r"^(\s*AllowedIPs\s*=\s*)(.*)$", line)
            if pfx:
                vals = [x.strip() for x in pfx.group(2).split(",")]
                vals = [x for x in vals if x and ":" not in x]
                if not vals:
                    vals = ["0.0.0.0/0"]
                line = pfx.group(1) + ", ".join(vals)

        # Insert Table=off before first non-empty key inside [Interface] if missing.
        if in_iface and table_pending and s and not s.startswith("#"):
            out.append("Table = off")
            table_written = True
            table_pending = False
        out.append(line)

    flush_table_if_needed()
    if not saw_iface:
        raise ValueError("invalid config: [Interface] section not found")
    return "\n".join(out).rstrip() + "\n"


_AWG31_KEYS = frozenset(
    {
        "headerprotectionkey",
        "contentpaddingaddition",
        "rekeyaftertime",
        "rekeytimeout",
        "rejectaftertime",
        "keepalivetimeout",
        "maxhandshakeattempts",
        "randomtrailers",
        "disablecookies",
    }
)
_AWG31_RANGE_KEYS = frozenset(
    {
        "contentpaddingaddition",
        "rekeyaftertime",
        "rekeytimeout",
        "rejectaftertime",
        "keepalivetimeout",
        "maxhandshakeattempts",
    }
)
_AWG31_ONOFF_KEYS = frozenset({"randomtrailers", "disablecookies"})
_AWG_KEY_DISPLAY = {
    "headerprotectionkey": "HeaderProtectionKey",
    "contentpaddingaddition": "ContentPaddingAddition",
    "rekeyaftertime": "RekeyAfterTime",
    "rekeytimeout": "RekeyTimeout",
    "rejectaftertime": "RejectAfterTime",
    "keepalivetimeout": "KeepaliveTimeout",
    "maxhandshakeattempts": "MaxHandshakeAttempts",
    "randomtrailers": "RandomTrailers",
    "disablecookies": "DisableCookies",
}
_AWG_RANGE_RE = re.compile(r"^\d+(-\d+)?$")
_AWG_ONOFF_RE = re.compile(r"^(on|off)$", re.I)


def _iface_kv_from_conf(cfg_text: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    in_iface = False
    for raw in cfg_text.splitlines():
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            in_iface = s[1:-1].strip().lower() == "interface"
            continue
        if not in_iface or not s or s.startswith("#"):
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip().lower()
        if key:
            kv[key] = v.strip()
    return kv


def _classify_awg_protocol(cfg_text: str) -> str:
    """Вернуть '3.1' / '2.0' / '1.x' / 'unknown' по ключам [Interface]."""
    kv = _iface_kv_from_conf(cfg_text)
    if not kv:
        return "unknown"
    if any(kv.get(k) for k in _AWG31_KEYS):
        return "3.1"
    has_20 = bool(kv.get("s3") or kv.get("s4"))
    if not has_20:
        for i in range(1, 6):
            if kv.get(f"i{i}"):
                has_20 = True
                break
    if not has_20:
        for h in ("h1", "h2", "h3", "h4"):
            val = kv.get(h, "")
            if "-" in val and _AWG_RANGE_RE.match(val.replace(" ", "")):
                has_20 = True
                break
    if has_20:
        return "2.0"
    if any(kv.get(k) for k in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4")):
        return "1.x"
    return "unknown"


def _parse_awg_uint(val: str) -> int | None:
    s = (val or "").strip()
    if not s.isdigit():
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _validate_awg_obfuscation(cfg_text: str) -> str:
    """Пустая строка = ок; иначе текст ошибки по ключам AWG 3.1/2.0."""
    kv = _iface_kv_from_conf(cfg_text)
    hp = kv.get("headerprotectionkey", "")
    if hp:
        for sk in ("s1", "s2", "s3", "s4"):
            n = _parse_awg_uint(kv.get(sk, "0"))
            if n is None or n < 12:
                return (
                    "HeaderProtectionKey требует S1–S4 не меньше 12 байт "
                    f"(сейчас {sk.upper()}={kv.get(sk, '') or '0'})"
                )
    for key in _AWG31_ONOFF_KEYS:
        val = kv.get(key)
        if val and not _AWG_ONOFF_RE.match(val):
            label = _AWG_KEY_DISPLAY.get(key, key)
            return f"{label}: ожидается on или off, получено {val!r}"
    for key in _AWG31_RANGE_KEYS:
        val = kv.get(key)
        if not val:
            continue
        compact = val.replace(" ", "")
        label = _AWG_KEY_DISPLAY.get(key, key)
        if not _AWG_RANGE_RE.match(compact):
            return f"{label}: ожидается число или диапазон a-b, получено {val!r}"
        if "-" in compact:
            a, b = compact.split("-", 1)
            try:
                if int(a) > int(b):
                    return f"{label}: левая граница диапазона больше правой ({val})"
            except ValueError:
                return f"{label}: некорректный диапазон {val!r}"
    return ""


def _awg_version_blob(cmd_out: str) -> str:
    return (cmd_out or "").strip()


def _parse_awg_semver(raw: str) -> tuple[int, int] | None:
    m = re.search(r"(\d+)\.(\d+)", raw or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _semver_ge_31(ver: tuple[int, int] | None) -> bool:
    if not ver:
        return False
    maj, minor = ver
    return maj > 3 or (maj == 3 and minor >= 1)


def _awg_tools_version() -> str:
    if not shutil.which("awg"):
        return ""
    try:
        p = subprocess.run(
            ["awg", "--version"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except Exception:
        return ""
    return _awg_version_blob(p.stdout or p.stderr or "")


def _awg_module_version() -> str:
    sys_path = Path("/sys/module/amneziawg/version")
    try:
        if sys_path.is_file():
            return sys_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not shutil.which("modinfo"):
        return ""
    try:
        p = subprocess.run(
            ["modinfo", "-F", "version", "amneziawg"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except Exception:
        return ""
    return _awg_version_blob(p.stdout or "")


def _stack_supports_awg31() -> bool:
    return _semver_ge_31(_parse_awg_semver(_awg_tools_version())) and _semver_ge_31(
        _parse_awg_semver(_awg_module_version())
    )


def _awg_stack_payload() -> dict:
    tools = _awg_tools_version()
    module = _awg_module_version()
    return {
        "tools_version": tools,
        "module_version": module,
        "supports_awg31": _stack_supports_awg31(),
    }


def _validate_tunnel_config(cfg_text: str) -> tuple[bool, str]:
    try:
        sanitized = _sanitize_tunnel_config(cfg_text)
    except Exception as e:
        return False, str(e)

    if "[Interface]" not in sanitized:
        return False, "missing [Interface] section"
    if not re.search(r"^\s*PrivateKey\s*=\s*\S+", sanitized, flags=re.M):
        return False, "missing Interface.PrivateKey"
    if not re.search(r"^\s*\[Peer\]\s*$", sanitized, flags=re.M):
        return False, "missing [Peer] section"
    if not re.search(r"^\s*PublicKey\s*=\s*\S+", sanitized, flags=re.M):
        return False, "missing Peer.PublicKey"

    # Validate private key format via awg pubkey when available.
    m = re.search(r"^\s*PrivateKey\s*=\s*(\S+)\s*$", sanitized, flags=re.M)
    if m and shutil.which("awg"):
        key = m.group(1).strip()
        p = subprocess.run(
            ["awg", "pubkey"],
            input=f"{key}\n",
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if p.returncode != 0:
            return False, f"invalid PrivateKey: {(p.stderr or p.stdout).strip()}"

    obf_err = _validate_awg_obfuscation(sanitized)
    if obf_err:
        return False, obf_err
    proto = _classify_awg_protocol(sanitized)
    if proto == "3.1" and not _stack_supports_awg31():
        tools = _awg_tools_version() or "нет"
        module = _awg_module_version() or "нет"
        return (
            False,
            "конфиг AmneziaWG 3.1 требует модуль и awg-tools ≥ 3.1 "
            f"(сейчас tools={tools}, модуль={module}). "
            "Обновите стек через bootstrap или обновление из панели; "
            "конфиг 3.1 нельзя урезать до 2.0.",
        )
    return True, ""


_VPN_URI_RE = re.compile(r"^\s*vpn://", re.I)
_VPN_PAYLOAD_MAX_BYTES = 512 * 1024
_VPN_UNCOMPRESSED_MAX_BYTES = 1024 * 1024
_AMNEZIA_WG_PROTO_KEYS = ("awg", "wireguard")

_TUNNEL_VALIDATE_ERROR_RU = {
    "missing [Interface] section": "нет секции [Interface]",
    "missing Interface.PrivateKey": "нет PrivateKey в секции [Interface]",
    "missing [Peer] section": "нет секции [Peer]",
    "missing Peer.PublicKey": "нет PublicKey в секции [Peer]",
    "invalid config: [Interface] section not found": "в тексте нет секции [Interface]",
}


def _looks_like_amnezia_vpn_uri(cfg_text: str) -> bool:
    return bool(_VPN_URI_RE.match(cfg_text or ""))


def _b64decode_amnezia_payload(payload: str) -> bytes:
    compact = re.sub(r"\s+", "", payload or "")
    if not compact:
        raise ValueError("empty")
    pad = "=" * ((4 - (len(compact) % 4)) % 4)
    try:
        return base64.urlsafe_b64decode(compact + pad)
    except Exception:
        return base64.b64decode(compact + pad)


def _quncompress_amnezia(data: bytes) -> bytes | None:
    """Qt qUncompress: 4-byte big-endian size + zlib payload."""
    if len(data) <= 4:
        return None
    expected = int.from_bytes(data[:4], "big")
    if expected <= 0 or expected > _VPN_UNCOMPRESSED_MAX_BYTES:
        return None
    try:
        out = zlib.decompress(data[4:])
    except zlib.error:
        return None
    if len(out) != expected:
        return None
    return out


def _last_config_native_conf(last_config) -> str:
    parsed = last_config
    if isinstance(parsed, str):
        raw = parsed.strip()
        if not raw:
            return ""
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return ""
        elif "[Interface]" in raw and "[Peer]" in raw:
            return raw
        else:
            return ""
    if not isinstance(parsed, dict):
        return ""
    conf = parsed.get("config")
    if isinstance(conf, str) and conf.strip():
        return conf
    return ""


def _container_wg_conf(container: dict) -> str:
    if not isinstance(container, dict):
        return ""
    for proto in _AMNEZIA_WG_PROTO_KEYS:
        proto_obj = container.get(proto)
        if not isinstance(proto_obj, dict):
            continue
        conf = _last_config_native_conf(proto_obj.get("last_config"))
        if conf:
            return conf
    return ""


def _extract_amnezia_vpn_conf(obj: dict) -> str:
    containers = obj.get("containers")
    if not isinstance(containers, list) or not containers:
        raise ValueError("В строке AmneziaVPN нет конфига туннеля AmneziaWG или WireGuard.")
    default_name = str(obj.get("defaultContainer") or "").strip()
    chosen = ""
    if default_name:
        for item in containers:
            if isinstance(item, dict) and str(item.get("container") or "").strip() == default_name:
                chosen = _container_wg_conf(item)
                if chosen:
                    break
    if not chosen:
        for item in containers:
            chosen = _container_wg_conf(item)
            if chosen:
                break
    if not chosen:
        raise ValueError("В строке AmneziaVPN нет конфига туннеля AmneziaWG или WireGuard.")
    dns1 = str(obj.get("dns1") or "").strip()
    dns2 = str(obj.get("dns2") or "").strip()
    if dns1:
        chosen = chosen.replace("$PRIMARY_DNS", dns1)
    if dns2:
        chosen = chosen.replace("$SECONDARY_DNS", dns2)
    return chosen


def _decode_amnezia_vpn_uri(cfg_text: str) -> str:
    match = _VPN_URI_RE.match(cfg_text or "")
    if not match:
        raise ValueError("Строка не является конфигом туннеля.")
    payload = (cfg_text or "")[match.end() :]
    try:
        raw = _b64decode_amnezia_payload(payload)
    except Exception as ex:
        raise ValueError("Не удалось разобрать строку AmneziaVPN: некорректная кодировка.") from ex
    if not raw:
        raise ValueError("Не удалось разобрать строку AmneziaVPN: некорректная кодировка.")
    if len(raw) > _VPN_PAYLOAD_MAX_BYTES:
        raise ValueError("Не удалось разобрать строку AmneziaVPN: слишком большие данные.")
    uncompressed = _quncompress_amnezia(raw)
    blob = uncompressed if uncompressed is not None else raw
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError as ex:
        raise ValueError("Не удалось разобрать строку AmneziaVPN: повреждённые данные.") from ex
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as ex:
        raise ValueError("Не удалось разобрать строку AmneziaVPN: внутри нет конфигурации JSON.") from ex
    if not isinstance(obj, dict):
        raise ValueError("Строка AmneziaVPN не содержит конфиг туннеля.")
    return _extract_amnezia_vpn_conf(obj)


def _prepare_tunnel_config_text(cfg_text: str) -> str:
    text = cfg_text or ""
    if _looks_like_amnezia_vpn_uri(text):
        return _decode_amnezia_vpn_uri(text)
    return text


def _tunnel_config_error_ru(verr: str) -> str:
    msg = (verr or "").strip()
    if not msg:
        return "конфиг туннеля некорректен"
    mapped = _TUNNEL_VALIDATE_ERROR_RU.get(msg)
    if mapped:
        return mapped
    if msg.startswith("invalid PrivateKey:"):
        return "некорректный PrivateKey"
    return msg


def _ip_in_subnet(ip: str, cidr: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(cidr, strict=False)
    except Exception:
        return False


def _guess_gateway_from_cidr(cidr: str) -> str:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        if net.num_addresses <= 2:
            return ""
        return str(next(net.hosts()))
    except Exception:
        return ""


def _valid_ipv4(value: str) -> bool:
    try:
        return ipaddress.ip_address(str(value or "").strip()).version == 4
    except Exception:
        return False


def _iface_lookup_names(dev: str) -> list[str]:
    name = str(dev or "").strip()
    if not name:
        return []
    names = [name]
    if ":" in name:
        parent = name.split(":", 1)[0].strip()
        if parent and parent not in names:
            names.append(parent)
    return names


def _gateway_from_ifupdown(dev: str) -> str:
    names = set(_iface_lookup_names(dev))
    if not names:
        return ""
    paths = [Path("/etc/network/interfaces")]
    extra = Path("/etc/network/interfaces.d")
    if extra.is_dir():
        paths.extend(sorted(p for p in extra.iterdir() if p.is_file()))
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        current = ""
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            if parts[0] == "iface" and len(parts) >= 2:
                current = parts[1]
                continue
            if current in names and parts[0] == "gateway" and len(parts) >= 2 and _valid_ipv4(parts[1]):
                return parts[1]
    return ""


def _gateway_from_netplan_obj(obj, names: set[str]) -> str:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if str(key) in names and isinstance(val, dict):
                gw = str(val.get("gateway4") or "").strip()
                if _valid_ipv4(gw):
                    return gw
                routes = val.get("routes")
                if isinstance(routes, list):
                    for route in routes:
                        if not isinstance(route, dict):
                            continue
                        via = str(route.get("via") or "").strip()
                        to = str(route.get("to") or "").strip()
                        if _valid_ipv4(via) and to in ("", "default", "0.0.0.0/0"):
                            return via
            found = _gateway_from_netplan_obj(val, names)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _gateway_from_netplan_obj(item, names)
            if found:
                return found
    return ""


def _gateway_from_netplan(dev: str) -> str:
    names = set(_iface_lookup_names(dev))
    root = Path("/etc/netplan")
    if not names or not root.is_dir():
        return ""
    try:
        import yaml
    except Exception:
        yaml = None
    files = sorted(root.glob("*.yaml")) + sorted(root.glob("*.yml"))
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if yaml is not None:
            try:
                data = yaml.safe_load(text)
            except Exception:
                data = None
            found = _gateway_from_netplan_obj(data, names)
            if found:
                return found
            continue
        if not any(name in text for name in names):
            continue
        vias = []
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            m = re.search(r"\b(?:gateway4|via):\s*['\"]?([0-9.]+)", line)
            if m and _valid_ipv4(m.group(1)):
                vias.append(m.group(1))
        if len(set(vias)) == 1:
            return vias[0]
    return ""


def _configured_gateway(dev: str) -> str:
    return _gateway_from_ifupdown(dev) or _gateway_from_netplan(dev)


def _mkdir(path: str):
    Path(path).mkdir(parents=True, exist_ok=True)


def _parse_simple_toml(text: str) -> dict:
    data: dict = {}
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            data.setdefault(section, {})
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if "#" in val:
            val = val.split("#", 1)[0].strip()
        if val.startswith('"') and val.endswith('"') and len(val) >= 2:
            parsed = val[1:-1]
        elif val.lower() in ("true", "false"):
            parsed = val.lower() == "true"
        else:
            try:
                parsed = int(val)
            except Exception:
                try:
                    parsed = float(val)
                except Exception:
                    parsed = val
        sec = data.setdefault(section, {})
        if isinstance(sec, dict):
            sec[key] = parsed
    return data


def _extract_access_users(cfg_text: str) -> dict[str, str]:
    parsed = _parse_simple_toml(cfg_text)
    sec = parsed.get("access.users", {})
    if not isinstance(sec, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in sec.items():
        out[str(k)] = str(v)
    return out


def _extract_disabled_users(cfg_text: str) -> dict[str, str]:
    parsed = _parse_simple_toml(cfg_text)
    sec = parsed.get("access.disabled_users", {})
    if not isinstance(sec, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in sec.items():
        out[str(k)] = str(v)
    return out


def _replace_named_section(cfg_text: str, section_name: str, values: dict[str, str]) -> str:
    lines = cfg_text.splitlines()
    start = -1
    end = len(lines)
    for i, line in enumerate(lines):
        if line.strip() == f"[{section_name}]":
            start = i
            break
    if start != -1:
        for j in range(start + 1, len(lines)):
            s = lines[j].strip()
            if s.startswith("[") and s.endswith("]"):
                end = j
                break
        before = lines[:start]
        after = lines[end:]
    else:
        before = lines[:]
        after = []

    section_lines = [f"[{section_name}]"]
    for name in sorted(values.keys()):
        section_lines.append(f'{name} = "{values[name]}"')

    merged = before
    if merged and merged[-1].strip():
        merged.append("")
    merged.extend(section_lines)
    if after:
        if merged and merged[-1].strip():
            merged.append("")
        merged.extend(after)
    return "\n".join(merged).rstrip() + "\n"


def _replace_access_users_section(cfg_text: str, users: dict[str, str]) -> str:
    return _replace_named_section(cfg_text, "access.users", users)


def _replace_disabled_users_section(cfg_text: str, users: dict[str, str]) -> str:
    return _replace_named_section(cfg_text, "access.disabled_users", users)


def _toml_remove_upstream_tree(text: str) -> str:
    """Drop [upstream] and every [upstream.*] subsection (socks5/http/tunnel/…)."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            sec = stripped[1:-1].strip()
            if sec == "upstream" or sec.startswith("upstream."):
                i += 1
                while i < n:
                    s2 = lines[i].strip()
                    if s2.startswith("[") and s2.endswith("]"):
                        break
                    i += 1
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _toml_insert_before_section(text: str, before_section: str, block: str) -> str:
    lines = text.splitlines()
    anchor = f"[{before_section}]"
    block_lines = [ln for ln in block.strip().splitlines()]
    if not block_lines:
        return text
    for i, line in enumerate(lines):
        if line.strip() == anchor:
            new_lines = lines[:i] + block_lines + [""] + lines[i:]
            return "\n".join(new_lines).rstrip() + "\n"
    sep = "" if text.endswith("\n") or not text.strip() else "\n"
    return text.rstrip() + sep + "\n".join(block_lines) + "\n"


def _patch_mtproto_upstream_cfg(cfg_text: str, mode: str, egress_dev: str, tunnel_iface: str) -> str:
    """mtproto.zig [upstream]: direct | tunnel+interface (egress или тунельный интерфейс)."""
    m = str(mode or "").strip().lower()
    cleaned = _toml_remove_upstream_tree(cfg_text)
    if m == "direct":
        block = '[upstream]\ntype = "direct"'
    else:
        iface = (
            str(egress_dev or "").strip()
            if m == "egress"
            else (str(tunnel_iface or "").strip() or "awg-uplink")
        )
        block = f'[upstream]\ntype = "tunnel"\n\n[upstream.tunnel]\ninterface = "{iface}"'
    for anchor in ("censorship", "access.users", "monitor", "metrics"):
        if f"[{anchor}]" in cleaned:
            return _toml_insert_before_section(cleaned, anchor, block)
    sep = "\n" if cleaned.strip() else ""
    return cleaned.rstrip() + sep + block + "\n"


def _iface_split_active(iface: dict) -> bool:
    egress_dev = str(iface.get("egress_dev", "")).strip()
    egress_ip = str(iface.get("egress_ip", "")).strip()
    ingress_dev = str(iface.get("ingress_dev", "")).strip()
    ingress_ip = str(iface.get("ingress_ip", "")).strip()
    return bool(ingress_ip and ingress_dev and (ingress_ip != egress_ip or ingress_dev != egress_dev))


def _iface_roles_swapped(prev: dict | None, cfg: dict | None) -> bool:
    """Роли ingress и egress поменялись местами."""
    if not isinstance(prev, dict) or not isinstance(cfg, dict):
        return False
    prev_eg = str(prev.get("egress_dev") or "").strip()
    prev_in = str(prev.get("ingress_dev") or "").strip() or prev_eg
    new_eg = str(cfg.get("egress_dev") or "").strip()
    new_in = str(cfg.get("ingress_dev") or "").strip() or new_eg
    if not prev_eg or not new_eg or not prev_in or not new_in:
        return False
    if prev_eg == prev_in:
        return False
    return new_eg == prev_in and new_in == prev_eg and (new_eg != prev_eg or new_in != prev_in)


def _mtproto_public_ip_from_iface(iface: dict) -> str:
    """Публичный адрес для ссылок: ingress при split, иначе egress (egress = ingress)."""
    egress_ip = str(iface.get("egress_ip", "")).strip()
    ingress_ip = str(iface.get("ingress_ip", "")).strip()
    if not _iface_split_active(iface):
        return egress_ip
    return ingress_ip


def _is_gray_ipv4(ip: str) -> bool:
    """Серые адреса: RFC1918 и CGNAT 100.64.0.0/10 (как в awg-webui-iface-routing-apply.sh)."""
    try:
        addr = ipaddress.IPv4Address(str(ip).strip())
    except Exception:
        return False
    if addr.is_private:
        return True
    try:
        return addr in ipaddress.IPv4Network("100.64.0.0/10")
    except Exception:
        return False


def _fetch_external_ipv4(bind_dev: str = "") -> str:
    if not shutil.which("curl"):
        return ""
    probes = [
        "https://api.ipify.org",
        "https://ifconfig.me/ip",
    ]
    for url in probes:
        cmd = ["curl", "-4", "--connect-timeout", "2", "--max-time", "5", "-fsSL", url]
        dev = str(bind_dev or "").strip()
        if dev:
            cmd[2:2] = ["--interface", dev]
        rc, out, _ = _run(cmd, timeout=6.0)
        if rc != 0:
            continue
        ip = (out or "").strip()
        if _ipv4_literal_ok(ip):
            return ip
    return ""


def _mtproto_link_server_host(iface: dict) -> str:
    """Хост для tg:// / t.me ссылок MTProto (не public_ip из config.toml)."""
    if not isinstance(iface, dict):
        iface = {}
    host = _client_facing_host(iface)
    if host and not _is_gray_ipv4(host):
        return host

    ip = host or _mtproto_public_ip_from_iface(iface)
    if not ip:
        return host

    if not _is_gray_ipv4(ip):
        return ip

    egress_dev = str(iface.get("egress_dev", "")).strip()
    ingress_dev = str(iface.get("ingress_dev", "")).strip()
    bind_dev = ingress_dev if _iface_split_active(iface) else egress_dev
    # Incoming links stay on ingress when a separate ingress exists.
    probe_devs = (bind_dev,) if _iface_split_active(iface) else (bind_dev, egress_dev, "")
    for dev in probe_devs:
        ext = _fetch_external_ipv4(dev)
        if ext and not _is_gray_ipv4(ext):
            return ext
    return ip


def _mtproto_tls_domain(censor_sec: dict) -> str:
    if not isinstance(censor_sec, dict):
        return ""
    return str(censor_sec.get("tls_domain", "") or "").strip().strip('"')


def _mtproto_uses_faketls(censor_sec: dict) -> bool:
    if not isinstance(censor_sec, dict):
        return False
    mask_raw = str(censor_sec.get("mask", "")).strip().lower()
    mask_on = mask_raw in ("true", "1", "yes", "on")
    return mask_on and bool(_mtproto_tls_domain(censor_sec))


def _mtproto_link_secret_encoded(user_secret: str, censor_sec: dict) -> str:
    secret = str(user_secret or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", secret):
        return ""
    if _mtproto_uses_faketls(censor_sec):
        dom = _mtproto_tls_domain(censor_sec)
        try:
            dom_hex = dom.encode("ascii").hex()
        except Exception:
            return ""
        if not dom_hex:
            return ""
        return f"ee{secret}{dom_hex}"
    return f"dd{secret}"


def _build_mtproto_proxy_links(
    host: str, port: int, user_secret: str, censor_sec: dict
) -> tuple[str, str]:
    host = str(host or "").strip()
    encoded = _mtproto_link_secret_encoded(user_secret, censor_sec)
    if not host or not encoded:
        return "", ""
    try:
        port_i = int(port)
    except Exception:
        return "", ""
    if port_i <= 0 or port_i > 65535:
        return "", ""
    q = f"server={quote(host, safe='')}&port={port_i}&secret={encoded}"
    return f"tg://proxy?{q}", f"https://t.me/proxy?{q}"


def _mtproto_web_host(raw: str) -> str:
    """Имя, которое Telegram примет в tg://webproxy. IP и одно слово — нет."""
    host = str(raw or "").strip().strip(".").lower()
    if not host or _ipv4_literal_ok(host) or ":" in host or "." not in host:
        return ""
    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
        host,
    ):
        return ""
    return host


def _build_mtproto_web_links(host: str, user_secret: str) -> tuple[str, str]:
    """Как mtbuddy links: secret с префиксом dd, порт 443 в ссылку не входит."""
    secret = str(user_secret or "").strip().strip('"').lower()
    host = _mtproto_web_host(host)
    if not host or not re.fullmatch(r"[0-9a-f]{32}", secret):
        return "", ""
    q = f"server={quote(host, safe='')}&secret=dd{secret}"
    return f"tg://webproxy?{q}", f"https://t.me/webproxy?{q}"


def _mtproto_web_section(cfg_text: str) -> dict:
    parsed = _parse_simple_toml(cfg_text) if str(cfg_text or "").strip() else {}
    web = parsed.get("web")
    return web if isinstance(web, dict) else {}


def _mtproto_web_is_on(cfg_text: str) -> bool:
    return bool(_mtproto_web_section(cfg_text).get("enabled"))


def _mtproto_web_save_is_noop(
    enabled: bool,
    *,
    config_on: bool,
    relay_active: bool,
    site_enabled: bool,
) -> bool:
    """A re-save of the current WEB state must not rebuild nginx.

    Re-running mtbuddy while WEB is already on restarts nginx and closes the
    panel request on port 5000 before the success response is sent.
    """
    if enabled:
        return bool(config_on and relay_active and site_enabled)
    return not config_on


def _mtproto_letsencrypt_pair(domain: str) -> tuple[str, str]:
    raw = str(domain or "").strip().strip(".")
    host = _mtproto_web_host(raw)
    names: list[str] = []
    for item in (raw, host):
        if item and item not in names:
            names.append(item)
    live = _le_live_dir()
    for name in names:
        cert = live / name / "fullchain.pem"
        key = live / name / "privkey.pem"
        if cert.is_file() and key.is_file():
            return str(cert), str(key)
    return "", ""


def _mtproto_web_panel_domain() -> str:
    domain = _access_domain_value()
    if domain:
        return domain
    return _read_webui_env_value("AWG_UI_DOMAIN", "").strip()


def _mtproto_web_availability() -> tuple[bool, str, str]:
    """(можно включить, причина отказа, домен панели)."""
    raw_domain = _mtproto_web_panel_domain()
    host = _mtproto_web_host(raw_domain)
    if _webui_tls_self_signed():
        return (
            False,
            "Нужен сертификат Let's Encrypt: WebView Telegram не принимает самоподписанный сертификат.",
            host,
        )
    if not host:
        return False, "WEB-прокси требует доменное имя с точкой. IP-адрес клиент отвергает.", ""
    cert, key = _mtproto_letsencrypt_pair(raw_domain)
    if not cert or not key:
        return False, "Сертификат Let's Encrypt для домена панели не найден.", host
    return True, "", host


def _upsert_toml_section_values(cfg_text: str, section_name: str, values: dict[str, str]) -> str:
    """Подставить уже отформатированные значения в секцию TOML, остальные строки сохранить."""
    text = cfg_text or ""
    header = f"[{section_name}]"
    if header not in text:
        text = text.rstrip() + ("\n" if text.strip() else "") + f"\n{header}\n"
    start = text.index(header)
    rest = text[start:]
    m = re.search(r"\n\[[^\n]+\]", rest[1:])
    end = start + (m.start() + 1 if m else len(rest))
    section = text[start:end]

    def replace_or_add(section_text: str, key: str, value: str) -> str:
        pattern = re.compile(rf"(?m)^(\s*{re.escape(key)}\s*=\s*).*$")
        if pattern.search(section_text):
            return pattern.sub(lambda match: match.group(1) + value, section_text)
        if not section_text.endswith("\n"):
            section_text += "\n"
        return section_text + f"{key} = {value}\n"

    for key, value in values.items():
        section = replace_or_add(section, key, value)
    return text[:start] + section + text[end:]


def _webui_panel_port() -> str:
    return str(os.environ.get("AWG_WEBUI_PORT", "") or "8080").strip() or "8080"


def _mtproto_web_front_maps(relay_port: str, ws_path: str, panel_port: str) -> str:
    panel = f"127.0.0.1:{panel_port}"
    relay = f"127.0.0.1:{relay_port}"
    return (
        "# awg-uplink-panel-front\n"
        "map $arg_bridge $awg_web_is_bridge {\n"
        '    ""      0;\n'
        "    default 1;\n"
        "}\n"
        "map $arg_b $awg_web_is_b {\n"
        '    ""      0;\n'
        "    default 1;\n"
        "}\n"
        "map $uri $awg_web_is_ws {\n"
        "    default 0;\n"
        f"    {ws_path} 1;\n"
        "}\n"
        'map "$awg_web_is_bridge$awg_web_is_b$awg_web_is_ws" $awg_upstream {\n'
        f"    default http://{panel};\n"
        f"    ~1      http://{relay};\n"
        "}\n\n"
    )


def _patch_mtproto_web_vhost_text(
    original: str, *, relay_port: str, ws_path: str, panel_port: str
) -> str:
    """Обычный заход на WEB-домен идёт на панель. Мост Telegram остаётся у релея."""
    text = original
    if "awg-uplink-panel-front" not in text:
        text = _mtproto_web_front_maps(relay_port, ws_path, panel_port) + text
    text, _ = re.subn(
        r"proxy_pass\s+http://127\.0\.0\.1:\d+\s*;",
        "proxy_pass $awg_upstream;",
        text,
    )
    if "proxy_pass $awg_upstream;" not in text:
        raise RuntimeError("не удалось направить обычные заходы домена на обложку")
    if "client_max_body_size" not in text:
        text = text.replace(
            "ssl_session_cache shared:MTPROTOWEB:2m;",
            "ssl_session_cache shared:MTPROTOWEB:2m;\n    client_max_body_size 0;",
            1,
        )
    return text


def _patch_mtproto_masking_vhost_text(original: str, *, panel_port: str, domain: str) -> str:
    """Пробы без имени WEB-домена тоже видят обложку сайта, а не отдельную страницу mtbuddy."""
    text = original
    if domain:
        text = re.sub(
            rf"(?m)^(\s*)server_name\s+{re.escape(domain)}\s*;",
            r"\1server_name _;",
            text,
            count=1,
        )
    if "awg-uplink-cover-front" in text and f"proxy_pass http://127.0.0.1:{panel_port};" in text:
        return text
    panel = f"127.0.0.1:{panel_port}"
    replacement = (
        "location / {\n"
        "        # awg-uplink-cover-front\n"
        f"        proxy_pass http://{panel};\n"
        "        proxy_http_version 1.1;\n"
        "        proxy_set_header Host $host;\n"
        "        proxy_set_header X-Real-IP $remote_addr;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto https;\n"
        "        proxy_set_header Upgrade $http_upgrade;\n"
        "        proxy_set_header Connection \"upgrade\";\n"
        "    }"
    )
    text, n = re.subn(
        r"location\s+/\s*\{.*?\n\s*\}",
        replacement,
        text,
        count=1,
        flags=re.S,
    )
    if n != 1:
        raise RuntimeError("не удалось направить сайт маскировки на обложку")
    return text


def _read_webui_env_value(key: str, default: str = "") -> str:
    env_path = Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui")) / "webui.env"
    if not env_path.is_file():
        return (os.environ.get(key) or default).strip()
    prefix = f"{key}="
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return (os.environ.get(key) or default).strip()


def _webui_tls_self_signed() -> bool:
    mode = _read_webui_env_value("AWG_UI_TLS_MODE", "self-signed").strip().lower()
    return mode not in ("letsencrypt", "le")


def _webui_cfg_path() -> Path:
    return Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))


def _load_json_file(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _access_domain_ok(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 253 or text.startswith(".") or text.endswith("."):
        return False
    if _ipv4_literal_ok(text):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9.-]+", text) and "." in text)


def _default_access_public_ip(iface: dict) -> str:
    if not isinstance(iface, dict):
        iface = {}
    ip = _mtproto_public_ip_from_iface(iface)
    return ip if _ipv4_literal_ok(ip) else ""


def _load_access_config() -> dict:
    return _load_json_file(_webui_cfg_path() / "access.json")


def _access_domain_value(access: dict | None = None) -> str:
    cfg = access if isinstance(access, dict) else _load_access_config()
    domain = str(cfg.get("domain") or "").strip()
    if domain and _access_domain_ok(domain):
        return domain
    if (_webui_cfg_path() / "access.json").is_file() and "domain" in cfg:
        return ""
    env_domain = _read_webui_env_value("AWG_UI_DOMAIN", "").strip()
    if env_domain and not _webui_tls_self_signed() and _access_domain_ok(env_domain):
        return env_domain
    return ""


def _access_public_ip_value(iface: dict | None = None, access: dict | None = None) -> str:
    cfg = access if isinstance(access, dict) else _load_access_config()
    public_ip = str(cfg.get("public_ip") or "").strip()
    if public_ip and _ipv4_literal_ok(public_ip):
        return public_ip
    if not isinstance(iface, dict):
        iface = _load_json_file(_webui_cfg_path() / "interfaces.json")
    legacy = str(iface.get("public_ingress_ip") or "").strip()
    if legacy and _ipv4_literal_ok(legacy):
        return legacy
    return _default_access_public_ip(iface)


def _client_facing_host(iface: dict | None = None) -> str:
    if not isinstance(iface, dict):
        iface = _load_json_file(_webui_cfg_path() / "interfaces.json")
    domain = _access_domain_value()
    if domain:
        return domain
    public_ip = _access_public_ip_value(iface)
    if public_ip:
        return public_ip
    return ""


def _ntfy_subscription_display_name(iface: dict | None = None) -> str:
    host = str(_client_facing_host(iface) or "").strip()
    if host:
        return f"AWG SG {host}"
    return "AWG SG"


_CERT_RENEW_WITHIN_SEC = 30 * 24 * 3600


def _le_live_dir() -> Path:
    return Path(os.environ.get("AWG_UI_LE_LIVE_DIR", "/etc/letsencrypt/live"))


def _self_signed_cert_dir() -> Path:
    return Path(os.environ.get("AWG_UI_SELF_SIGNED_CERT_DIR", "/etc/ssl/awg-uplink-webui"))


def _tls_mode_normalized(tls_mode: str, domain: str = "") -> str:
    mode = str(tls_mode or "").strip().lower()
    host = str(domain or "").strip()
    if mode in ("letsencrypt", "le") and host:
        return "letsencrypt"
    return "self-signed"


def _cert_paths(domain: str, tls_mode: str) -> tuple[Path, Path, str, str]:
    mode = _tls_mode_normalized(tls_mode, domain)
    host = str(domain or "").strip()
    if mode == "letsencrypt":
        live = _le_live_dir() / host
        return live / "fullchain.pem", live / "privkey.pem", mode, "Let's Encrypt"
    base = _self_signed_cert_dir()
    return base / "fullchain.pem", base / "privkey.pem", mode, "самоподписанный"


def _parse_openssl_enddate(raw: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    if "=" in text:
        text = text.split("=", 1)[-1].strip()
    text = " ".join(text.replace("GMT", "").replace("UTC", "").split())
    for fmt in ("%b %d %H:%M:%S %Y", "%b  %d %H:%M:%S %Y"):
        try:
            return int(calendar.timegm(time.strptime(text, fmt)))
        except Exception:
            continue
    return 0


def _cert_end_unix(cert_path: Path) -> int:
    if not cert_path.is_file():
        return 0
    try:
        rc, out, _ = _run(
            ["openssl", "x509", "-in", str(cert_path), "-noout", "-enddate"],
            timeout=4.0,
        )
    except Exception:
        return 0
    if rc != 0:
        return 0
    return _parse_openssl_enddate(out)


def _cert_covers_host(cert_path: Path, host: str) -> bool:
    name = str(host or "").strip()
    if not name or not cert_path.is_file():
        return False
    try:
        rc, out, _ = _run(
            ["openssl", "x509", "-in", str(cert_path), "-noout", "-checkhost", name],
            timeout=4.0,
        )
    except Exception:
        return False
    text = (out or "").strip().lower()
    return rc == 0 and "does match" in text


def _cert_not_after_label(end_unix: int) -> str:
    if end_unix <= 0:
        return ""
    try:
        stamp = time.gmtime(end_unix)
        months = (
            "января",
            "февраля",
            "марта",
            "апреля",
            "мая",
            "июня",
            "июля",
            "августа",
            "сентября",
            "октября",
            "ноября",
            "декабря",
        )
        return f"{stamp.tm_mday} {months[stamp.tm_mon - 1]} {stamp.tm_year}, {stamp.tm_hour:02d}:{stamp.tm_min:02d} UTC"
    except Exception:
        return ""


def _cert_days_left_label(days_left: int | None, state: str) -> str:
    if state == "missing":
        return "—"
    if days_left is None:
        return "—"
    if state == "expired" or days_left < 0:
        return "истёк"
    if days_left == 0:
        return "меньше суток"
    if days_left == 1:
        return "1 день"
    if 2 <= days_left <= 4:
        return f"{days_left} дня"
    return f"{days_left} дн."


def _cert_state_from_end(end_unix: int, now: int | None = None) -> tuple[str, str, int | None]:
    current = int(now if now is not None else time.time())
    if end_unix <= 0:
        return "missing", "нет сертификата", None
    remaining = end_unix - current
    days_left = remaining // 86400
    if remaining <= 0:
        return "expired", "истёк", days_left
    if remaining <= _CERT_RENEW_WITHIN_SEC:
        return "expiring", "скоро истекает", days_left
    return "valid", "действителен", days_left


def _cert_live_status(domain: str, tls_mode: str) -> dict:
    cert_path, key_path, mode, kind = _cert_paths(domain, tls_mode)
    host = str(domain or "").strip() or "wb.ru"
    empty = {
        "tls_mode": mode,
        "cert_status": "нет сертификата",
        "cert_state": "missing",
        "cert_state_label": "нет сертификата",
        "cert_not_after": "",
        "cert_not_after_unix": 0,
        "cert_days_left": None,
        "cert_days_left_label": "—",
        "cert_kind": kind,
        "cert_reusable": False,
    }
    if not cert_path.is_file() or not key_path.is_file():
        return empty
    end_unix = _cert_end_unix(cert_path)
    if end_unix <= 0:
        empty["cert_status"] = "ошибка чтения"
        empty["cert_state"] = "error"
        empty["cert_state_label"] = "ошибка чтения"
        return empty
    state, label, days_left = _cert_state_from_end(end_unix)
    covers = _cert_covers_host(cert_path, host)
    if mode == "letsencrypt" and not covers:
        state, label = "mismatch", "домен не совпадает"
    reusable = covers and state == "valid"
    not_after = _cert_not_after_label(end_unix)
    return {
        "tls_mode": mode,
        "cert_status": label,
        "cert_state": state,
        "cert_state_label": label,
        "cert_not_after": not_after,
        "cert_not_after_unix": end_unix,
        "cert_days_left": days_left,
        "cert_days_left_label": _cert_days_left_label(days_left, state),
        "cert_kind": kind,
        "cert_reusable": reusable,
    }


def _access_save_dependent_settings() -> tuple[str, ...]:
    """Host settings that Access save must refresh after writing access.json."""
    return (
        "tls",
        "ntfy",
        "mtproto",
        "mtproto-masking",
        "iface-routing",
        "amnezia-client-dnat",
    )


def _access_tls_needs_apply(domain: str) -> bool:
    host = str(domain or "").strip()
    mode = "letsencrypt" if host else "self-signed"
    env_mode_raw = _read_webui_env_value("AWG_UI_TLS_MODE", "self-signed").strip().lower()
    env_domain = _read_webui_env_value("AWG_UI_DOMAIN", "").strip()
    env_mode = "letsencrypt" if env_mode_raw in ("letsencrypt", "le") else "self-signed"
    expected_domain = host or "wb.ru"
    if env_mode != mode:
        return True
    if env_domain.lower() != expected_domain.lower():
        return True
    live = _cert_live_status(host, mode)
    return not bool(live.get("cert_reusable"))


def _ipv4_literal_ok(s: str) -> bool:
    try:
        ipaddress.IPv4Address(str(s).strip())
        return True
    except Exception:
        return False


def _infer_mtproto_outbound_mode(parsed: dict, iface: dict) -> str:
    up = parsed.get("upstream", {})
    if not isinstance(up, dict):
        return "direct"
    typ = str(up.get("type", "auto") or "auto").strip().lower()
    if typ == "direct":
        return "direct"
    if typ != "tunnel":
        return "direct"
    tun = parsed.get("upstream.tunnel", {})
    if not isinstance(tun, dict):
        return "tunnel"
    ifname = str(tun.get("interface", "") or "").strip()
    egress_dev = str(iface.get("egress_dev", "")).strip()
    ingress_dev = str(iface.get("ingress_dev", "")).strip()
    if egress_dev and ifname == egress_dev:
        return "egress"
    if ifname == ingress_dev or ifname in ("awg-uplink", "awg-uplink-2"):
        return "tunnel"
    return "tunnel"


def _effective_mtproto_outbound_mode(prefs: dict, cfg_text: str, iface: dict) -> str:
    raw = str(prefs.get("outbound_mode", "")).strip().lower()
    if raw in ("direct", "egress", "tunnel"):
        return raw
    leg = str(prefs.get("upstream_target", "")).strip().lower()
    if leg == "tunnel":
        return "tunnel"
    if leg == "egress":
        return "direct"
    if cfg_text.strip():
        return _infer_mtproto_outbound_mode(_parse_simple_toml(cfg_text), iface)
    return "direct"


def _toml_merge_keys_in_section(cfg_text: str, section: str, string_values: dict[str, str]) -> str:
    """Задать строковые ключи в [section]; пустое значение — ключ не трогаем."""
    sec_header = f"[{section}]"
    lines = cfg_text.splitlines()
    start = -1
    end = len(lines)
    for i, line in enumerate(lines):
        if line.strip() == sec_header:
            start = i
            break
    to_set = {k: v.strip() for k, v in string_values.items() if str(v).strip()}
    if not to_set:
        return cfg_text if cfg_text.endswith("\n") else (cfg_text + "\n")

    def fmt_line(key: str, val: str) -> str:
        return f'{key} = "{val}"'

    if start == -1:
        block = [sec_header] + [fmt_line(k, v) for k, v in sorted(to_set.items())]
        sep = "\n" if cfg_text.strip() and not cfg_text.endswith("\n") else "\n"
        base = cfg_text.rstrip()
        return base + sep + "\n".join(block) + "\n"

    for j in range(start + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith("[") and s.endswith("]"):
            end = j
            break

    sec_body = lines[start + 1 : end]
    replaced = {k: False for k in to_set}
    key_patterns = {k: re.compile(rf"^\s*{re.escape(k)}\s*=") for k in to_set}
    new_body: list[str] = []
    for line in sec_body:
        raw_key = line.split("#", 1)[0].strip()
        hit = None
        for k, rx in key_patterns.items():
            if raw_key and rx.match(raw_key):
                hit = k
                break
        if hit is not None:
            new_body.append(fmt_line(hit, to_set[hit]))
            replaced[hit] = True
        else:
            new_body.append(line)
    for k in sorted(to_set.keys()):
        if not replaced[k]:
            new_body.append(fmt_line(k, to_set[k]))
    out = lines[:start] + [sec_header] + new_body + lines[end:]
    return "\n".join(out).rstrip() + "\n"


def _upsert_mtproto_censorship_cfg(cfg_text: str, domain: str, mask_port: int) -> str:
    text = cfg_text or ""
    if "[censorship]" not in text:
        text = text.rstrip() + ("\n" if text.strip() else "") + "\n[censorship]\n"
    start = text.index("[censorship]")
    rest = text[start:]
    m = re.search(r"\n\[[^\n]+\]", rest[1:])
    end = start + (m.start() + 1 if m else len(rest))
    section = text[start:end]

    def replace_or_add(section_text: str, key: str, value: str) -> str:
        pattern = re.compile(rf"(?m)^(\s*{re.escape(key)}\s*=\s*).*$")
        if pattern.search(section_text):
            return pattern.sub(rf"\g<1>{value}", section_text)
        if not section_text.endswith("\n"):
            section_text += "\n"
        return section_text + f"{key} = {value}\n"

    section = replace_or_add(section, "mask", "true")
    section = replace_or_add(section, "mask_port", str(int(mask_port)))
    # Install sets drs=true; do not overwrite on every sync — allow manual edits in config.toml.
    if not re.search(r"(?m)^\s*drs\s*=", section):
        section = replace_or_add(section, "drs", "true")
    dom = str(domain or "").strip()
    if dom:
        section = replace_or_add(section, "tls_domain", f'"{dom}"')
    return text[:start] + section + text[end:]


_MTPROTO_WEB_LOCK = threading.RLock()
_MTPROTO_WEB_MASK_PORT = 8443
_MTPROTO_WEB_MIN_VERSION = "1.11.0"
_MTPROTO_WEB_STATUS_LOCK = threading.Lock()
_MTPROTO_WEB_STATUS: dict = {
    "running": False,
    "target_enabled": False,
    "phase": "",
    "message": "",
    "ok": None,
    "error": "",
    "started_at": 0,
    "finished_at": 0,
}


def _mtproto_web_status_update(**kwargs) -> None:
    with _MTPROTO_WEB_STATUS_LOCK:
        _MTPROTO_WEB_STATUS.update(kwargs)


def _mtproto_web_status_snapshot() -> dict:
    with _MTPROTO_WEB_STATUS_LOCK:
        return dict(_MTPROTO_WEB_STATUS)


def _mtproto_web_status_fail(message: str) -> None:
    text = (message or "не удалось переключить WEB-прокси").strip()
    short = text.splitlines()[0][:180]
    _mtproto_web_status_update(
        running=False,
        phase="failed",
        message=short,
        ok=False,
        error=text,
    )


def _patch_mtproto_web_vhost_for_panel(cfg_text: str = "") -> None:
    """Обычный заход на домен открывает обложку. Мост Telegram и его сокет идут на релей."""
    path = Path("/etc/nginx/sites-available/mtproto-web")
    if not path.is_file():
        raise RuntimeError("vhost WEB-прокси не найден")
    original = path.read_text(encoding="utf-8")
    web = _mtproto_web_section(cfg_text) if cfg_text else {}
    relay_port = str(web.get("port") or "8081").strip() or "8081"
    ws_path = str(web.get("ws_path") or "/api/v1/socket").strip() or "/api/v1/socket"
    if not ws_path.startswith("/"):
        ws_path = "/" + ws_path
    panel_port = _webui_panel_port()
    text = _patch_mtproto_web_vhost_text(
        original, relay_port=relay_port, ws_path=ws_path, panel_port=panel_port
    )
    domain = _mtproto_web_host(str(web.get("domain") or "")) or _mtproto_web_host(
        _mtproto_web_panel_domain()
    )
    mask_path = Path("/etc/nginx/sites-available/mtproto-masking")
    mask_original = mask_path.read_text(encoding="utf-8") if mask_path.is_file() else ""
    mask_text = mask_original
    if mask_original:
        mask_text = _patch_mtproto_masking_vhost_text(
            mask_original, panel_port=panel_port, domain=domain
        )
    if text == original and mask_text == mask_original:
        return
    path.write_text(text, encoding="utf-8")
    if mask_path.is_file() and mask_text != mask_original:
        mask_path.write_text(mask_text, encoding="utf-8")
    rc, out, err = _run(["nginx", "-t"], timeout=20.0)
    if rc != 0:
        path.write_text(original, encoding="utf-8")
        if mask_path.is_file():
            mask_path.write_text(mask_original, encoding="utf-8")
        raise RuntimeError((err or out or "nginx -t failed").strip())
    rc, out, err = _run(["systemctl", "reload", "nginx"], timeout=20.0)
    if rc != 0:
        path.write_text(original, encoding="utf-8")
        if mask_path.is_file():
            mask_path.write_text(mask_original, encoding="utf-8")
        _run(["nginx", "-t"], timeout=20.0)
        _run(["systemctl", "reload", "nginx"], timeout=20.0)
        raise RuntimeError((err or out or "nginx reload failed").strip())


_AMNEZIA_STACK_CACHE_LOCK = threading.Lock()
_AMNEZIA_STACK_CACHE_MONO = 0.0
_AMNEZIA_STACK_CACHE_VAL = False
_AMNEZIA_STACK_CACHE_TTL = 55.0


def _amnezia_stack_probe_cached(probe_fn) -> bool:
    """TTL cache for Docker-based Amnezia probes (metrics are polled frequently)."""
    global _AMNEZIA_STACK_CACHE_MONO, _AMNEZIA_STACK_CACHE_VAL
    now = time.monotonic()
    with _AMNEZIA_STACK_CACHE_LOCK:
        if now - _AMNEZIA_STACK_CACHE_MONO < _AMNEZIA_STACK_CACHE_TTL:
            return _AMNEZIA_STACK_CACHE_VAL
    v = bool(probe_fn())
    with _AMNEZIA_STACK_CACHE_LOCK:
        _AMNEZIA_STACK_CACHE_MONO = now
        _AMNEZIA_STACK_CACHE_VAL = v
    return v


_COVER_HTML_MAX = 2 * 1024 * 1024
_COVER_FAVICON_MAX = 256 * 1024
_COVER_TITLE_MAX = 120
_COVER_DEFAULT_TITLE = "Офисные документы"
_COVER_DEFAULT_SITE_NAME = "Офисные документы"
_COVER_SITE_NAME_MAX = 80
_COVER_DEFAULT_FAVICON_TYPE = "image/svg+xml"
_COVER_TITLE_RE = re.compile(r"<title\b[^>]*>.*?</title>", re.I | re.S)
_COVER_ICON_RE = re.compile(
    r"<link\b[^>]*\brel\s*=\s*['\"][^'\"]*icon[^'\"]*['\"][^>]*>",
    re.I,
)
_COVER_HEAD_RE = re.compile(r"<head\b[^>]*>", re.I)
_COVER_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.I)
_COVER_HTML_TAG_RE = re.compile(r"<html\b", re.I)
_COVER_PUBLIC_PATHS = {
    "/",
    "/index.html",
    "/favicon.ico",
    "/cover-favicon",
    "/cover-favicon.svg",
    "/login.html",
    "/login.js",
    "/styles.css",
    "/admin-shell.css",
    "/config.js",
    "/admin-favicon.svg",
}


def _webui_dir() -> Path:
    return Path(__file__).resolve().parent


def _cover_default_html_path() -> Path:
    return _webui_dir() / "index.html"


def _cover_default_favicon_path() -> Path:
    return _webui_dir() / "cover-favicon.svg"


def _admin_favicon_path() -> Path:
    return _webui_dir() / "admin-favicon.svg"


def _inject_cover_html(raw: str, *, title: str, favicon_href: str, login_href: str) -> str:
    """Serve cover HTML with tab title, favicon, and a Войти button that does not depend on the pasted page."""
    doc = raw if isinstance(raw, str) else ""
    if not _COVER_HTML_TAG_RE.search(doc):
        doc = (
            "<!doctype html><html lang=\"ru\"><head>"
            "<meta charset=\"utf-8\" />"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />"
            "<title></title></head><body>"
            f"{doc}</body></html>"
        )

    safe_title = html_lib.escape((title or "").strip() or _COVER_DEFAULT_TITLE, quote=False)
    title_tag = f"<title>{safe_title}</title>"
    if _COVER_TITLE_RE.search(doc):
        doc = _COVER_TITLE_RE.sub(title_tag, doc, count=1)
    elif _COVER_HEAD_RE.search(doc):
        doc = _COVER_HEAD_RE.sub(lambda m: m.group(0) + title_tag, doc, count=1)
    else:
        doc = title_tag + doc

    doc = _COVER_ICON_RE.sub("", doc)
    safe_icon = html_lib.escape(favicon_href, quote=True)
    icon_tag = (
        f'<link rel="icon" href="{safe_icon}" />'
        f'<link rel="shortcut icon" href="{safe_icon}" />'
    )
    if _COVER_HEAD_RE.search(doc):
        doc = _COVER_HEAD_RE.sub(lambda m: m.group(0) + icon_tag, doc, count=1)
    else:
        doc = icon_tag + doc

    safe_login = html_lib.escape(login_href, quote=True)
    login_btn = (
        f'<a id="cover-login-btn" href="{safe_login}" '
        'style="position:fixed;top:14px;right:16px;z-index:2147483647;'
        "display:inline-flex;align-items:center;justify-content:center;"
        "min-width:88px;height:36px;padding:0 16px;border-radius:8px;"
        "background:#1e4d78;color:#fff;font:600 14px/1 Arial,Helvetica,sans-serif;"
        'text-decoration:none;box-shadow:0 8px 18px rgba(16,32,51,.24);">'
        "Войти</a>"
    )
    if _COVER_BODY_CLOSE_RE.search(doc):
        doc = _COVER_BODY_CLOSE_RE.sub(login_btn + "</body>", doc, count=1)
    else:
        doc += login_btn
    return doc


class WebUIHandler(SimpleHTTPRequestHandler):
    server_version = "AWG-Split-Gate-webui/0.2"

    def __init__(self, *args, directory=None, **kwargs):
        self._base_path = kwargs.pop("base_path")
        self._auth_enabled = kwargs.pop("auth_enabled")
        self._realm = kwargs.pop("realm")
        self._secret = kwargs.pop("secret")
        self._sessions = kwargs.pop("sessions")
        self._sessions_lock: threading.Lock = kwargs.pop("sessions_lock")
        self._nonces = kwargs.pop("nonces")
        super().__init__(*args, directory=directory, **kwargs)

    def _persist_sessions(self) -> None:
        if not self._auth_enabled:
            return
        try:
            _save_webui_sessions_to_disk(self._sessions)
        except OSError:
            pass

    def _strip_base(self, path: str) -> str | None:
        if not path.startswith(self._base_path):
            return None
        out = path[len(self._base_path) - 1 :]
        if not out.startswith("/"):
            out = "/" + out
        return out

    def _set_cookie(self, token: str, max_age_sec: int = 12 * 3600):
        p = self._base_path
        self.send_header(
            "Set-Cookie",
            f"AWGSESS={token}; Max-Age={max_age_sec}; Path={p}; HttpOnly; SameSite=Lax",
        )

    def _clear_cookie(self):
        p = self._base_path
        self.send_header("Set-Cookie", f"AWGSESS=; Max-Age=0; Path={p}; HttpOnly; SameSite=Lax")

    def _read_cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie", "")
        parts = [p.strip() for p in raw.split(";") if p.strip()]
        for p in parts:
            if "=" not in p:
                continue
            k, v = p.split("=", 1)
            if k == name:
                return v
        return None

    def _session_user(self) -> str | None:
        with self._sessions_lock:
            tok = self._read_cookie("AWGSESS")
            if not tok:
                return None
            s = self._sessions.get(tok)
            if not s:
                return None
            if s["exp"] < time.time():
                self._sessions.pop(tok, None)
                self._persist_sessions()
                return None
            username = s["u"]
        if self._auth_enabled and not panel_admins.admin_exists(username):
            with self._sessions_lock:
                self._sessions.pop(tok, None)
                self._persist_sessions()
            return None
        return username

    def _require_session(self) -> bool:
        if not self._auth_enabled:
            return True
        # allow cover site, login assets + auth endpoints without session
        p = self.path.split("?", 1)[0]
        sp = self._strip_base(p)
        if sp is None:
            return False
        if (
            sp in _COVER_PUBLIC_PATHS
            or sp.startswith("/login")
            or sp.startswith("/api/auth/")
        ):
            return True
        return self._session_user() is not None

    def _send_text(self, code: int, text: str):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write((text + "\n").encode("utf-8"))

    def _send_json(self, code: int, obj):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(_json_bytes(obj))

    def _read_json_body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return obj if isinstance(obj, dict) else {}

    def _new_nonce(self) -> str:
        nonce = secrets.token_hex(16)
        self._nonces[nonce] = time.time() + 120.0
        return nonce

    def _nonce_valid(self, nonce: str) -> bool:
        exp = self._nonces.get(nonce)
        if not exp:
            return False
        if exp < time.time():
            self._nonces.pop(nonce, None)
            return False
        return True

    def _verify_digest_login(self, body: dict) -> str | None:
        # Minimal RFC7616-like flow for our own JSON challenge-response.
        # HA1 is SHA-256(realm:password) and is stored hashed; the password itself is not kept.
        username = str(body.get("username", "")).strip()
        nonce = str(body.get("nonce", ""))
        realm = str(body.get("realm", ""))
        qop = str(body.get("qop", ""))
        algorithm = str(body.get("algorithm", ""))
        nc = str(body.get("nc", ""))
        cnonce = str(body.get("cnonce", ""))
        uri = str(body.get("uri", ""))
        method = str(body.get("method", ""))
        response = str(body.get("response", ""))

        admin = panel_admins.find_admin(username)
        if not admin:
            return None
        if realm != self._realm or qop != "auth" or algorithm != "SHA-256":
            return None
        if not self._nonce_valid(nonce):
            return None
        if not (nc and cnonce and uri and method and response):
            return None

        ha1 = str(admin.get("ha1") or "")
        ha2 = _sha256_hex(f"{method}:{uri}")
        expected = _sha256_hex(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
        if not ha1 or not hmac.compare_digest(expected, response):
            return None
        return username

    def _rewrite_sessions_user(self, old: str, new: str) -> None:
        changed = False
        with self._sessions_lock:
            for rec in self._sessions.values():
                if rec.get("u") == old:
                    rec["u"] = new
                    changed = True
            if changed:
                self._persist_sessions()

    def _drop_sessions_user(self, username: str) -> None:
        changed = False
        with self._sessions_lock:
            drop = [tok for tok, rec in self._sessions.items() if rec.get("u") == username]
            for tok in drop:
                self._sessions.pop(tok, None)
                changed = True
            if changed:
                self._persist_sessions()

    def _api_admins_list(self):
        current = self._session_user() or ""
        try:
            admins_list = panel_admins.public_admin_list()
        except Exception:
            return self._send_json(500, {"ok": False, "error": "Не удалось прочитать администраторов."})
        return self._send_json(200, {"ok": True, "admins": admins_list, "current": current})

    def _api_admins_mutate(self, action: str, body: dict):
        if not isinstance(body, dict):
            body = {}
        current = self._session_user() or ""
        try:
            if action == "create":
                panel_admins.create_admin(str(body.get("username") or ""), str(body.get("password") or ""))
            elif action == "rename":
                old = str(body.get("username") or "")
                new = panel_admins.rename_admin(old, str(body.get("new_username") or ""))
                if current == old.strip():
                    self._rewrite_sessions_user(old.strip(), new)
                    current = new
            elif action == "password":
                panel_admins.set_admin_password(str(body.get("username") or ""), str(body.get("password") or ""))
            elif action == "delete":
                target = str(body.get("username") or "").strip()
                panel_admins.delete_admin(target)
                self._drop_sessions_user(target)
                if current == target:
                    current = ""
            else:
                return self._send_json(400, {"ok": False, "error": "Неизвестное действие."})
        except ValueError as ex:
            return self._send_json(400, {"ok": False, "error": str(ex)})
        except Exception:
            return self._send_json(500, {"ok": False, "error": "Не удалось сохранить администраторов."})
        try:
            admins_list = panel_admins.public_admin_list()
        except Exception:
            admins_list = []
        payload = {"ok": True, "admins": admins_list, "current": current}
        if action == "delete" and not current:
            self.send_response(200)
            self._clear_cookie()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(_json_bytes(payload))
            return
        return self._send_json(200, payload)

    def _default_iface_firewall(self) -> dict:
        return fwsvc.compose_firewall({"enabled": True, "egress_tcp_ports": [22], "ingress_tcp_ports": [22]})

    def _ntfy_port(self) -> int:
        return fwsvc.ntfy_port()

    def _mask_port(self) -> int:
        return fwsvc.stored_panel_port_after_mtproto()

    def _panel_port(self) -> int:
        return fwsvc.panel_https_port()

    def _panel_https_url(self, host: str) -> str:
        name = str(host or "").strip()
        if not name:
            return ""
        return f"https://{name}:{self._panel_port()}/"

    def _ingress_reopen_host(self, iface: dict) -> str:
        cfg = iface if isinstance(iface, dict) else {}
        if not _iface_split_active(cfg):
            return _client_facing_host(cfg) or str(cfg.get("egress_ip") or "").strip()
        ingress_dev = str(cfg.get("ingress_dev") or "").strip()
        ext = _fetch_external_ipv4(ingress_dev) if ingress_dev else ""
        if ext and _ipv4_literal_ok(ext) and not _is_gray_ipv4(ext):
            return ext
        access = _load_access_config()
        public_ip = str(access.get("public_ip") or "").strip()
        egress_dev = str(cfg.get("egress_dev") or "").strip()
        egress_ext = _fetch_external_ipv4(egress_dev) if egress_dev else ""
        domain = _access_domain_value(access)
        if public_ip and public_ip != egress_ext:
            return domain or public_ip
        if domain and public_ip != egress_ext:
            return domain
        return str(cfg.get("ingress_ip") or "").strip() or public_ip or domain

    def _reserved_tcp_ports(self) -> list[int]:
        return fwsvc.reserved_tcp_ports()

    @staticmethod
    def _strip_reserved_ports(ports: list[int], reserved: set[int]) -> list[int]:
        return sorted({p for p in ports if p not in reserved})

    @staticmethod
    def _union_reserved_ports(ports: list[int], reserved: list[int]) -> list[int]:
        return sorted(set(ports) | set(reserved))

    def _firewall_reserved_apply_on(self, cfg: dict) -> str:
        return "ingress" if _iface_split_active(cfg if isinstance(cfg, dict) else {}) else "egress"

    @staticmethod
    def _coerce_firewall_enabled(val) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            return val.strip().lower() not in ("0", "false", "no", "off", "")
        return True

    def _iface_firewall_for_response(self, cfg: dict) -> dict:
        fw = cfg.get("firewall") if isinstance(cfg.get("firewall"), dict) else {}
        split = _iface_split_active(cfg if isinstance(cfg, dict) else {})
        enabled = self._coerce_firewall_enabled(fw.get("enabled", True))
        return fwsvc.firewall_payload(fw, split=split, fw_enabled=enabled)

    def _merge_iface_firewall_save(self, prev: dict, fw_body) -> dict:
        prev_cfg = prev if isinstance(prev, dict) else {}
        prev_fw = prev_cfg.get("firewall") if isinstance(prev_cfg.get("firewall"), dict) else {}
        cur = fwsvc.compose_firewall(prev_fw)
        if not isinstance(fw_body, dict):
            return self._store_iface_firewall_effective(prev_cfg, cur)
        if "enabled" in fw_body:
            cur["enabled"] = self._coerce_firewall_enabled(fw_body.get("enabled"))
        if isinstance(fw_body.get("services"), dict):
            incoming = dict(fw_body.get("services"))
            prev_services = cur.get("services") if isinstance(cur.get("services"), dict) else {}
            # Пустой список служб значит, что форма ролей стёрла карточку. Сохраняем прежние переключатели.
            if not incoming and prev_services:
                incoming = dict(prev_services)
                if isinstance(fw_body.get("custom_services"), list) and not fw_body.get("custom_services"):
                    fw_body = dict(fw_body)
                    fw_body.pop("custom_services", None)
            ports_now = fwsvc.service_ports()
            for sid in fwsvc.SERVICE_IDS:
                if fwsvc.service_available(sid, ports_now):
                    continue
                prev_row = prev_services.get(sid) if isinstance(prev_services.get(sid), dict) else {}
                incoming[sid] = {
                    "ingress": bool(prev_row.get("ingress")),
                    "egress": bool(prev_row.get("egress")),
                }
            cur["services"] = incoming
        if "custom_services" in fw_body:
            try:
                cur["custom_services"] = fwsvc.validate_custom_services(fw_body.get("custom_services"))
            except ValueError as ex:
                raise RuntimeError(str(ex)) from ex
            cur["extra_egress_tcp_ports"] = []
            cur["extra_ingress_tcp_ports"] = []
            cur.pop("egress_tcp_ports", None)
            cur.pop("ingress_tcp_ports", None)
        else:
            extra_eg = fw_body.get("extra_egress_tcp_ports", fw_body.get("egress_tcp_ports"))
            extra_ing = fw_body.get("extra_ingress_tcp_ports", fw_body.get("ingress_tcp_ports"))
            if extra_eg is not None:
                cur["extra_egress_tcp_ports"] = extra_eg
                cur.pop("egress_tcp_ports", None)
                cur.pop("custom_services", None)
            if extra_ing is not None:
                cur["extra_ingress_tcp_ports"] = extra_ing
                cur.pop("ingress_tcp_ports", None)
                cur.pop("custom_services", None)
        return self._store_iface_firewall_effective(prev_cfg, cur)

    def _store_iface_firewall_effective(self, iface_cfg: dict, fw: dict) -> dict:
        """Собирает службы и дополнительные порты для interfaces.json / UFW."""
        composed = fwsvc.compose_firewall(fw, enabled=fw.get("enabled", True) if isinstance(fw, dict) else True)
        if not _iface_split_active(iface_cfg if isinstance(iface_cfg, dict) else {}):
            merged = sorted(set(composed["egress_tcp_ports"]) | set(composed["ingress_tcp_ports"]))
            composed["egress_tcp_ports"] = merged
            merged_udp = sorted(
                set(composed.get("egress_udp_ports") or []) | set(composed.get("ingress_udp_ports") or [])
            )
            composed["egress_udp_ports"] = merged_udp
        return composed

    def _webui_cfg_dir(self) -> str:
        return os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui")

    def _cover_store_dir(self) -> Path:
        return Path(self._webui_cfg_dir()) / "cover"

    def _cover_meta_path(self) -> Path:
        return self._cover_store_dir() / "cover.json"

    def _cover_custom_html_path(self) -> Path:
        return self._cover_store_dir() / "index.html"

    def _load_cover_meta(self) -> dict:
        meta = {
            "title": _COVER_DEFAULT_TITLE,
            "site_name": _COVER_DEFAULT_SITE_NAME,
            "favicon_name": "",
            "favicon_type": "",
        }
        p = self._cover_meta_path()
        if not p.is_file():
            return meta
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return meta
        if not isinstance(raw, dict):
            return meta
        title = str(raw.get("title") or "").strip()
        if title:
            meta["title"] = title[:_COVER_TITLE_MAX]
        site_name = str(raw.get("site_name") or "").strip()
        if site_name:
            meta["site_name"] = site_name[:_COVER_SITE_NAME_MAX]
        name = str(raw.get("favicon_name") or "").strip()
        ftype = str(raw.get("favicon_type") or "").strip()
        if name and "/" not in name and "\\" not in name and name not in (".", ".."):
            meta["favicon_name"] = name
            meta["favicon_type"] = ftype
        return meta

    def _save_cover_meta(self, meta: dict) -> None:
        d = self._cover_store_dir()
        d.mkdir(parents=True, exist_ok=True)
        payload = {
            "title": str(meta.get("title") or _COVER_DEFAULT_TITLE).strip()[:_COVER_TITLE_MAX]
            or _COVER_DEFAULT_TITLE,
            "site_name": str(meta.get("site_name") or _COVER_DEFAULT_SITE_NAME).strip()[:_COVER_SITE_NAME_MAX]
            or _COVER_DEFAULT_SITE_NAME,
            "favicon_name": str(meta.get("favicon_name") or ""),
            "favicon_type": str(meta.get("favicon_type") or ""),
        }
        tmp = self._cover_meta_path().with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._cover_meta_path())

    def _load_cover_html(self) -> str:
        custom = self._cover_custom_html_path()
        if custom.is_file():
            return custom.read_text(encoding="utf-8")
        return _cover_default_html_path().read_text(encoding="utf-8")

    def _cover_favicon_bytes(self) -> tuple[bytes, str]:
        meta = self._load_cover_meta()
        name = meta.get("favicon_name") or ""
        if name:
            p = self._cover_store_dir() / name
            if p.is_file():
                ctype = meta.get("favicon_type") or "application/octet-stream"
                return p.read_bytes(), ctype
        default = _cover_default_favicon_path()
        return default.read_bytes(), _COVER_DEFAULT_FAVICON_TYPE

    def _send_bytes(self, code: int, data: bytes, content_type: str, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if getattr(self, "_head_only", False):
            return
        self.wfile.write(data)

    def _serve_cover_page(self):
        html = _inject_cover_html(
            self._load_cover_html(),
            title=self._load_cover_meta().get("title") or _COVER_DEFAULT_TITLE,
            favicon_href="./cover-favicon",
            login_href="./login.html",
        )
        self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _serve_admin_page(self):
        raw = (_webui_dir() / "admin.html").read_bytes()
        self._send_bytes(200, raw, "text/html; charset=utf-8")

    def _serve_login_page(self):
        raw = (_webui_dir() / "login.html").read_text(encoding="utf-8")
        meta = self._load_cover_meta()
        title = html_lib.escape((meta.get("title") or _COVER_DEFAULT_TITLE).strip() or _COVER_DEFAULT_TITLE, quote=False)
        site_name = html_lib.escape(
            (meta.get("site_name") or _COVER_DEFAULT_SITE_NAME).strip() or _COVER_DEFAULT_SITE_NAME,
            quote=False,
        )
        html = raw.replace("__COVER_TITLE__", title).replace("__COVER_SITE_NAME__", site_name)
        self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _serve_cover_favicon(self):
        data, ctype = self._cover_favicon_bytes()
        self._send_bytes(200, data, ctype, cache="no-cache")

    def _serve_admin_favicon(self):
        p = _admin_favicon_path()
        self._send_bytes(200, p.read_bytes(), "image/svg+xml", cache="no-cache")

    def _serve_root_favicon(self):
        if self._auth_enabled and not self._session_user():
            return self._serve_cover_favicon()
        return self._serve_admin_favicon()

    def _api_cover_get(self):
        meta = self._load_cover_meta()
        custom = self._cover_custom_html_path().is_file()
        return self._send_json(
            200,
            {
                "title": meta.get("title") or _COVER_DEFAULT_TITLE,
                "site_name": meta.get("site_name") or _COVER_DEFAULT_SITE_NAME,
                "html": self._load_cover_html(),
                "custom_html": custom,
                "custom_favicon": bool(meta.get("favicon_name")),
                "favicon_url": "cover-favicon",
                "default_title": _COVER_DEFAULT_TITLE,
                "default_site_name": _COVER_DEFAULT_SITE_NAME,
            },
        )

    def _decode_favicon_payload(self, body: dict) -> tuple[bytes, str, str] | None:
        raw_b64 = str(body.get("favicon_base64") or "").strip()
        if not raw_b64:
            return None
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            data = base64.b64decode(raw_b64, validate=False)
        except Exception as e:
            raise ValueError("Некорректный favicon") from e
        if not data:
            raise ValueError("Пустой favicon")
        if len(data) > _COVER_FAVICON_MAX:
            raise ValueError("Favicon слишком большой")
        ctype = str(body.get("favicon_type") or "").strip().lower()
        name = "favicon.bin"
        if data.startswith(b"\x89PNG"):
            ctype, name = "image/png", "favicon.png"
        elif data.startswith(b"\x00\x00\x01\x00") or data.startswith(b"\x00\x00\x02\x00"):
            ctype, name = "image/x-icon", "favicon.ico"
        elif data.lstrip().startswith(b"<svg") or data.lstrip().startswith(b"<?xml"):
            ctype, name = "image/svg+xml", "favicon.svg"
        elif data[:3] == b"\xff\xd8\xff":
            ctype, name = "image/jpeg", "favicon.jpg"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ctype, name = "image/webp", "favicon.webp"
        elif ctype in ("image/png", "image/x-icon", "image/vnd.microsoft.icon", "image/svg+xml", "image/jpeg", "image/webp"):
            ext = {
                "image/png": "png",
                "image/x-icon": "ico",
                "image/vnd.microsoft.icon": "ico",
                "image/svg+xml": "svg",
                "image/jpeg": "jpg",
                "image/webp": "webp",
            }[ctype]
            name = f"favicon.{ext}"
        else:
            raise ValueError("Поддерживаются PNG, ICO, SVG, JPEG и WebP")
        return data, name, ctype

    def _api_cover_save(self, body: dict):
        title = str(body.get("title") or "").strip()
        if not title:
            return self._send_text(400, "Укажите заголовок вкладки")
        if len(title) > _COVER_TITLE_MAX:
            return self._send_text(400, "Заголовок слишком длинный")
        site_name = str(body.get("site_name") or "").strip()
        if not site_name:
            return self._send_text(400, "Укажите название сайта")
        if len(site_name) > _COVER_SITE_NAME_MAX:
            return self._send_text(400, "Название сайта слишком длинное")
        html = body.get("html")
        if not isinstance(html, str) or not html.strip():
            return self._send_text(400, "Вставьте HTML обложки")
        encoded = html.encode("utf-8")
        if len(encoded) > _COVER_HTML_MAX:
            return self._send_text(400, "HTML слишком большой")

        store = self._cover_store_dir()
        store.mkdir(parents=True, exist_ok=True)
        html_path = self._cover_custom_html_path()
        tmp_html = html_path.with_suffix(".html.tmp")
        tmp_html.write_text(html, encoding="utf-8")
        os.replace(tmp_html, html_path)

        meta = self._load_cover_meta()
        meta["title"] = title
        meta["site_name"] = site_name
        if body.get("clear_favicon"):
            old = meta.get("favicon_name") or ""
            if old:
                try:
                    (store / old).unlink()
                except OSError:
                    pass
            meta["favicon_name"] = ""
            meta["favicon_type"] = ""
        else:
            try:
                decoded = self._decode_favicon_payload(body)
            except ValueError as e:
                return self._send_text(400, str(e))
            if decoded:
                data, name, ctype = decoded
                old = meta.get("favicon_name") or ""
                if old and old != name:
                    try:
                        (store / old).unlink()
                    except OSError:
                        pass
                fav_path = store / name
                tmp_fav = fav_path.with_suffix(fav_path.suffix + ".tmp")
                tmp_fav.write_bytes(data)
                os.replace(tmp_fav, fav_path)
                meta["favicon_name"] = name
                meta["favicon_type"] = ctype
        self._save_cover_meta(meta)
        return self._send_json(200, {"ok": True})

    def _api_cover_reset(self):
        store = self._cover_store_dir()
        if store.is_dir():
            for child in store.iterdir():
                try:
                    if child.is_file():
                        child.unlink()
                except OSError:
                    pass
        return self._send_json(200, {"ok": True})

    def _webui_iface_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "interfaces.json")

    def _webui_access_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "access.json")

    def _webui_iface_env(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "interfaces.env")

    def _webui_geo_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "georouting.json")

    def _webui_dns_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "dns.json")

    def _default_dns_cfg(self) -> dict:
        return {
            "upstream_servers": ["77.88.8.8", "77.88.8.1"],
            "dnscrypt_server_names": ["cloudflare", "google"],
            "domains_list_updated_at": None,
            "amnezia_dns_watch_enabled": True,
            "amnezia_dns_container": "amnezia-dns",
            "amnezia_dns_network": "amnezia-dns-net",
            "amnezia_dns_forward_ip": "",
            "dns_transport_lock_enabled": False,
        }

    def _read_amnezia_dns_watch_state(self) -> dict:
        p = Path("/var/lib/awg-uplink/amnezia-dns-watch.json")
        if not p.exists():
            return {}
        try:
            o = json.loads(p.read_text(encoding="utf-8"))
            return o if isinstance(o, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _coerce_dns_bool(val) -> bool:
        """Безопасное bool для dns.json / JSON API (избегаем bool('false') == True)."""
        if isinstance(val, bool):
            return val
        if val is None:
            return False
        if isinstance(val, (int, float)):
            return bool(int(val))
        if isinstance(val, str):
            s = val.strip().lower()
            if s in ("true", "1", "yes", "on"):
                return True
            if s in ("false", "0", "no", "off", ""):
                return False
        return False

    def _load_dns_config(self) -> dict:
        raw = _read_text(self._webui_dns_json(), "")
        if not raw.strip():
            return dict(self._default_dns_cfg())
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                return dict(self._default_dns_cfg())
            for key in ("amnezia_dns_watch_enabled", "dns_transport_lock_enabled"):
                if key in obj:
                    obj[key] = self._coerce_dns_bool(obj[key])
            return obj
        except Exception:
            return dict(self._default_dns_cfg())

    def _store_dns_config(self, cfg: dict):
        _mkdir(self._webui_cfg_dir())
        _write_text(self._webui_dns_json(), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")

    def _webui_notifications_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "notifications.json")

    def _default_notifications_cfg(self) -> dict:
        return {
            "enabled": False,
            "server_url": "",
            "topic": "",
            "publish_token": "",
            "publisher_user": "awg-publisher",
            "alerts": {
                "tunnels": True,
                "list_update_errors": True,
                "service_start_errors": True,
            },
            "notify_state": {
                "tunnel_down_active": False,
                "tunnel_unavailable_notified": {},
                "last_tunnel_failover_ts": 0,
                "last_tunnel_down_ts": 0,
            },
        }

    def _load_notifications_config(self) -> dict:
        raw = _read_text(self._webui_notifications_json(), "")
        base = self._default_notifications_cfg()
        if not raw.strip():
            return base
        try:
            obj = json.loads(raw)
        except Exception:
            return base
        if not isinstance(obj, dict):
            return base
        for key in ("enabled", "server_url", "topic", "publish_token", "publisher_user"):
            if key in obj:
                base[key] = obj[key]
        alerts = obj.get("alerts")
        if isinstance(alerts, dict):
            norm = dict(base["alerts"])
            if "tunnels" in alerts:
                norm["tunnels"] = bool(alerts["tunnels"])
            elif "tunnel_failover" in alerts or "tunnel_down" in alerts:
                norm["tunnels"] = bool(alerts.get("tunnel_failover", True)) or bool(
                    alerts.get("tunnel_down", True)
                )
            for k in ("list_update_errors", "service_start_errors"):
                if k in alerts:
                    norm[k] = bool(alerts[k])
            base["alerts"] = norm
        ns = obj.get("notify_state")
        if isinstance(ns, dict):
            for k in base["notify_state"]:
                if k in ns:
                    base["notify_state"][k] = ns[k]
        if "_publisher_pass" in obj:
            base["_publisher_pass"] = obj["_publisher_pass"]
        restore = obj.get("firewall_restore")
        if isinstance(restore, dict):
            base["firewall_restore"] = {
                "ingress": bool(restore.get("ingress", True)),
                "egress": bool(restore.get("egress", False)),
            }
        return base

    def _store_notifications_config(self, cfg: dict) -> None:
        _mkdir(self._webui_cfg_dir())
        _write_text(self._webui_notifications_json(), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        try:
            os.chmod(self._webui_notifications_json(), 0o600)
        except OSError:
            pass

    def _ntfy_public_host(self) -> str:
        iface = self._load_iface_config()
        if not isinstance(iface, dict):
            iface = {}
        host = _client_facing_host(iface)
        if host:
            return host
        ip = _mtproto_public_ip_from_iface(iface)
        if _ipv4_literal_ok(ip):
            return ip
        return ""

    def _ntfy_public_server_url(self) -> str:
        host = str(self._ntfy_public_host() or "").strip()
        if not host:
            return ""
        return f"https://{host}:{self._ntfy_port()}"

    def _patch_ntfy_server_yml_base_url(self, server_url: str) -> None:
        server_url = str(server_url or "").strip().rstrip("/")
        if not server_url:
            return
        path = Path("/etc/ntfy/server.yml")
        if not path.is_file():
            return
        try:
            text = path.read_text(encoding="utf-8")
            new_text, n = re.subn(
                r'^base-url:\s*".*"$',
                f'base-url: "{server_url}"',
                text,
                count=1,
                flags=re.M,
            )
            if n == 0:
                return
            # iOS не держит фон: без upstream сервер не будит APNS, пуш приходит через десятки минут.
            if not re.search(r"(?m)^upstream-base-url:", new_text):
                new_text = re.sub(
                    r'(?m)^(base-url:\s*".*"\s*)$',
                    '\\1\nupstream-base-url: "https://ntfy.sh"',
                    new_text,
                    count=1,
                )
            if new_text != text:
                path.write_text(new_text, encoding="utf-8")
                if bool(self._load_notifications_config().get("enabled")):
                    for unit in ("ntfy.service", "ntfy"):
                        rc, _, _ = _run(["systemctl", "restart", unit], timeout=15.0)
                        if rc == 0:
                            break
        except OSError:
            pass

    def _ensure_ntfy_public_url_synced(self) -> str:
        url = self._ntfy_public_server_url()
        if not url:
            return ""
        cfg = self._load_notifications_config()
        cur = str(cfg.get("server_url") or "").strip().rstrip("/")
        if cur != url:
            cfg["server_url"] = url
            self._store_notifications_config(cfg)
        self._patch_ntfy_server_yml_base_url(url)
        return url

    def _ntfy_subscribe_deeplink(self, server_url: str, topic: str) -> str:
        server_url = str(server_url or "").strip().rstrip("/")
        topic = str(topic or "").strip().strip("/")
        if not server_url or not topic:
            return ""
        try:
            u = urlparse(server_url)
            host = (u.hostname or "").strip()
            if not host:
                return ""
            if u.port:
                host = f"{host}:{u.port}"
            display = quote(_ntfy_subscription_display_name(self._load_iface_config()))
            return f"ntfy://{host}/{topic}?display={display}"
        except Exception:
            return ""

    def _notifications_public_payload(self) -> dict:
        cfg = self._load_notifications_config()
        server_url = self._ensure_ntfy_public_url_synced()
        topic = str(cfg.get("topic") or "").strip().strip("/")
        ntfy_active = self._service_is_active("ntfy.service") or self._service_is_active("ntfy")
        return {
            "enabled": bool(cfg.get("enabled")),
            "server_url": server_url,
            "topic": topic,
            "subscribe_deeplink": self._ntfy_subscribe_deeplink(server_url, topic),
            "has_publish_token": bool(str(cfg.get("publish_token") or "").strip()),
            "ntfy_service_active": ntfy_active,
            "websocket_supported": ntfy_active,
            "alerts": dict(cfg.get("alerts") or {}),
            "notify_state": dict(cfg.get("notify_state") or {}),
        }

    def _notify_script_path(self) -> Path:
        for p in (
            Path("/usr/local/sbin/awg-ntfy-notify.py"),
            Path(__file__).resolve().parent.parent / "lib" / "awg-ntfy-notify.py",
        ):
            if p.is_file():
                return p
        return Path("/usr/local/sbin/awg-ntfy-notify.py")

    def _notify_service_start_error(self, service: str, error: str) -> None:
        script = self._notify_script_path()
        if not script.is_file():
            return
        payload = json.dumps({"service": service, "detail": error}, ensure_ascii=False)
        env = os.environ.copy()
        env["AWG_WEBUI_CFG_DIR"] = self._webui_cfg_dir()
        try:
            subprocess.run(
                [sys.executable, str(script), "event", "--kind", "service_start_error", "--json", payload],
                env=env,
                capture_output=True,
                timeout=15,
                check=False,
            )
        except Exception:
            pass

    def _run_notify_test(self) -> tuple[bool, str]:
        script = self._notify_script_path()
        if not script.is_file():
            return False, "awg-ntfy-notify.py not installed"
        cfg = self._load_notifications_config()
        if not cfg.get("enabled"):
            return False, "Уведомления отключены"
        env = os.environ.copy()
        env["AWG_WEBUI_CFG_DIR"] = self._webui_cfg_dir()
        try:
            proc = subprocess.run(
                [sys.executable, str(script), "test"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except Exception as ex:
            return False, str(ex)
        if proc.returncode == 0:
            return True, ""
        msg = (proc.stderr or proc.stdout or "send failed").strip()
        return False, msg

    def _op_notifications_save(self, body: dict) -> dict:
        cur = self._load_notifications_config()
        if "enabled" in body:
            cur["enabled"] = bool(body.get("enabled"))
        alerts_in = body.get("alerts")
        if isinstance(alerts_in, dict):
            cur["alerts"] = {
                "tunnels": bool(alerts_in.get("tunnels", True)),
                "list_update_errors": bool(alerts_in.get("list_update_errors", True)),
                "service_start_errors": bool(alerts_in.get("service_start_errors", True)),
            }
        self._store_notifications_config(cur)
        self._sync_notifications_sending_runtime()
        return {"ok": True, "config": self._notifications_public_payload()}

    def _systemd_unit_known(self, unit: str) -> bool:
        try:
            rc, out, _ = _run(["systemctl", "show", "-p", "LoadState", "--value", unit], timeout=3.0)
        except Exception:
            return False
        state = (out or "").strip()
        return rc == 0 and bool(state) and state != "not-found"

    def _ntfy_units(self) -> list[str]:
        return [unit for unit in ("ntfy.service", "ntfy") if self._systemd_unit_known(unit)]

    def _set_ntfy_running(self, running: bool) -> None:
        units = self._ntfy_units()
        if not units:
            return
        action = ["enable", "--now"] if running else ["disable", "--now"]
        last_err = ""
        for unit in units:
            try:
                rc, out, err = _run(["systemctl", *action, unit], timeout=25.0)
            except Exception as ex:
                last_err = str(ex)
                continue
            if rc == 0:
                return
            last_err = (err or out or f"systemctl {action[0]} {unit} failed").strip()
        raise RuntimeError(last_err or ("не удалось запустить ntfy" if running else "не удалось остановить ntfy"))

    def _notifications_firewall_restore_row(self, cfg: dict, current: dict) -> dict:
        restore = cfg.get("firewall_restore")
        if isinstance(restore, dict):
            return {
                "ingress": bool(restore.get("ingress", True)),
                "egress": bool(restore.get("egress", False)),
            }
        if current.get("ingress") or current.get("egress"):
            return {
                "ingress": bool(current.get("ingress")),
                "egress": bool(current.get("egress")),
            }
        return {"ingress": True, "egress": False}

    def _write_notifications_firewall_row(self, row: dict) -> None:
        iface = self._load_iface_config()
        if not isinstance(iface, dict) or not iface:
            return
        fw = iface.get("firewall") if isinstance(iface.get("firewall"), dict) else {}
        composed = fwsvc.compose_firewall(fw)
        services = dict(composed.get("services") or {})
        services["notifications"] = {
            "ingress": bool(row.get("ingress")),
            "egress": bool(row.get("egress")),
        }
        next_fw = dict(composed)
        next_fw["services"] = services
        iface = dict(iface)
        iface["firewall"] = self._store_iface_firewall_effective(iface, next_fw)
        self._store_iface_config(iface)
        if self._systemd_unit_known("awg-uplink-firewall.service"):
            try:
                rc, out, err = _run(["systemctl", "restart", "awg-uplink-firewall.service"], timeout=30.0)
            except Exception as ex:
                raise RuntimeError(str(ex)) from ex
            if rc != 0:
                raise RuntimeError((err or out or "не удалось применить файрвол уведомлений").strip())

    def _sync_notifications_sending_runtime(self) -> None:
        path = Path(self._webui_notifications_json())
        if not path.is_file():
            return
        cfg = self._load_notifications_config()
        enabled = bool(cfg.get("enabled"))
        iface = self._load_iface_config()
        fw = iface.get("firewall") if isinstance(iface, dict) and isinstance(iface.get("firewall"), dict) else {}
        current = (fwsvc.compose_firewall(fw).get("services") or {}).get("notifications") or {}
        if not isinstance(current, dict):
            current = {}
        if enabled:
            self._set_ntfy_running(True)
            restore = cfg.get("firewall_restore")
            if isinstance(restore, dict):
                self._write_notifications_firewall_row(self._notifications_firewall_restore_row(cfg, current))
                cfg.pop("firewall_restore", None)
                self._store_notifications_config(cfg)
            return
        restore = self._notifications_firewall_restore_row(cfg, current)
        if cfg.get("firewall_restore") != restore:
            cfg["firewall_restore"] = restore
            self._store_notifications_config(cfg)
        self._write_notifications_firewall_row({"ingress": False, "egress": False})
        self._set_ntfy_running(False)

    def _service_is_active(self, unit: str) -> bool:
        rc, out, _ = _run(["systemctl", "is-active", unit], timeout=2.0)
        return rc == 0 and (out or "").strip() == "active"

    _MSG_AMNEZIA_DNS_MISSING = (
        "Отсутствует сервис AmneziaDNS — установите его на экране AmneziaVPN."
    )

    def _docker_container_running(self, name: str) -> bool:
        n = (name or "").strip()
        if not n:
            return False
        if not shutil.which("docker"):
            return False
        rc, out, _ = _run(["docker", "inspect", "-f", "{{.State.Running}}", n], timeout=6.0)
        return rc == 0 and (out or "").strip().lower() == "true"

    def _docker_daemon_ok(self) -> bool:
        if not shutil.which("docker"):
            return False
        rc, _, _ = _run(["docker", "info"], timeout=5.0)
        return rc == 0

    def _compute_amnezia_vpn_stack_present(self) -> bool:
        """Docker daemon up and host shows a typical Amnezia VPN Docker setup."""
        if not shutil.which("docker"):
            return False
        if not self._docker_daemon_ok():
            return False

        # Bridge can be amn0, amn1, ... depending on host/container lifecycle.
        try:
            for p in Path("/sys/class/net").glob("amn*"):
                if not p.name.startswith("amn"):
                    continue
                tail = p.name[3:]
                if tail and not tail.isdigit():
                    continue
                if (p / "bridge").is_dir():
                    return True
        except OSError:
            pass

        # Required container name rule: amnezia-awg[digits]
        rc, out, _ = _run(["docker", "ps", "--format", "{{.Names}}"], timeout=8.0)
        if rc != 0:
            return False
        for ln in (out or "").splitlines():
            name = ln.strip().lower()
            if not name:
                continue
            if re.fullmatch(r"amnezia-awg\d*", name):
                return True
        return False

    def _amnezia_vpn_stack_present(self) -> bool:
        return _amnezia_stack_probe_cached(self._compute_amnezia_vpn_stack_present)

    def _iface_with_geo(self, iface: dict | None) -> dict:
        merged = dict(iface or {})
        merged["geo"] = self._load_geo_config()
        return merged

    def _sync_dns_amnezia_if_domain_routing(self, iface: dict | None) -> None:
        if not self._is_geo_domain_enabled(self._iface_with_geo(iface)):
            return
        dns = self._load_dns_config()
        base = self._default_dns_cfg()
        for k, v in base.items():
            dns.setdefault(k, v)
        dns["amnezia_dns_watch_enabled"] = True
        self._store_dns_config(dns)

    def _parse_dns_tcp_ports(self, val) -> list[int] | None:
        if val is None:
            return None
        if isinstance(val, list):
            out = []
            for x in val:
                try:
                    n = int(x)
                except Exception:
                    continue
                if 1 <= n <= 65535:
                    out.append(n)
            return sorted(set(out)) if out else None
        if isinstance(val, str):
            parts = re.split(r"[\s,;]+", val.strip())
            out = []
            for p in parts:
                if not p:
                    continue
                try:
                    n = int(p)
                except Exception:
                    continue
                if 1 <= n <= 65535:
                    out.append(n)
            return sorted(set(out)) if out else None
        return None

    def _api_dns_config(self):
        payload = self._dns_config_payload()
        return self._send_json(200, payload)

    def _dns_config_payload(self) -> dict:
        cfg = dict(self._load_dns_config())
        cfg.pop("firewall", None)
        base = self._default_dns_cfg()
        for k, v in base.items():
            cfg.setdefault(k, v)
        ts = cfg.get("domains_list_updated_at")
        try:
            ts_int = int(ts) if ts is not None else None
        except Exception:
            ts_int = None
        st = self._read_amnezia_dns_watch_state()
        watch_svc = self._service_is_active("awg-uplink-amnezia-dns-watch.service")
        iface = self._load_iface_config()
        iwg = self._iface_with_geo(iface)
        domain_lock = self._is_geo_domain_enabled(iwg)
        container_name = str(cfg.get("amnezia_dns_container", "amnezia-dns") or "amnezia-dns").strip() or "amnezia-dns"
        container_present = self._docker_container_running(container_name)
        toggle_locked = (not container_present) or domain_lock
        if domain_lock:
            toggle_checked = True
        elif not container_present:
            toggle_checked = False
        else:
            toggle_checked = self._coerce_dns_bool(cfg.get("amnezia_dns_watch_enabled", True))
        detail_ui = str(st.get("detail", "") or "")
        if not container_present:
            detail_ui = self._MSG_AMNEZIA_DNS_MISSING
        tl_rc, _, _ = _run(["nft", "list", "table", "inet", "awg_uplink_dns_transport_lock"], timeout=2.0)
        return {
            "config": cfg,
            "dnsmasq_active": self._service_is_active("dnsmasq.service"),
            "dnscrypt_active": self._service_is_active("dnscrypt-proxy.service"),
            "domains_list_updated_at": ts_int,
            "config_dir": self._webui_cfg_dir(),
            "dns_transport_lock": {
                "enabled": self._coerce_dns_bool(cfg.get("dns_transport_lock_enabled")),
                "nft_active": tl_rc == 0,
            },
            "amnezia_dns_watch": {
                "enabled": self._coerce_dns_bool(cfg.get("amnezia_dns_watch_enabled")),
                "service_active": watch_svc,
                "status": str(st.get("status", "") or "unknown"),
                "detail": detail_ui,
                "forward_ip": str(st.get("forward_ip", "") or ""),
                "container": str(st.get("container", "") or ""),
                "last_run_unix": st.get("last_run_unix"),
                "last_patch_unix": st.get("last_patch_unix"),
                "container_present": container_present,
                "domain_routing_requires": domain_lock,
                "toggle_locked": toggle_locked,
                "toggle_checked": toggle_checked,
            },
        }

    def _api_dns_save(self, body: dict):
        cfg = self._load_dns_config()
        base = self._default_dns_cfg()
        for k, v in base.items():
            cfg.setdefault(k, v)

        up = body.get("upstream_servers")
        if isinstance(up, str):
            cfg["upstream_servers"] = [ln.strip() for ln in up.splitlines() if ln.strip()]
        elif isinstance(up, list):
            cfg["upstream_servers"] = [str(x).strip() for x in up if str(x).strip()]

        dc = body.get("dnscrypt_server_names")
        if isinstance(dc, str):
            cfg["dnscrypt_server_names"] = [ln.strip() for ln in dc.splitlines() if ln.strip()]
        elif isinstance(dc, list):
            cfg["dnscrypt_server_names"] = [str(x).strip() for x in dc if str(x).strip()]

        iface = self._load_iface_config()
        iwg = self._iface_with_geo(iface)
        domain_lock = self._is_geo_domain_enabled(iwg)
        container_name = str(cfg.get("amnezia_dns_container", "amnezia-dns") or "amnezia-dns").strip() or "amnezia-dns"
        container_present = self._docker_container_running(container_name)
        if domain_lock:
            cfg["amnezia_dns_watch_enabled"] = True
        elif not container_present:
            cfg["amnezia_dns_watch_enabled"] = False
        else:
            if "amnezia_dns_watch_enabled" in body:
                cfg["amnezia_dns_watch_enabled"] = self._coerce_dns_bool(body.get("amnezia_dns_watch_enabled"))

        if "dns_transport_lock_enabled" in body:
            cfg["dns_transport_lock_enabled"] = self._coerce_dns_bool(body.get("dns_transport_lock_enabled"))
            # Operator choice from the DNS panel. Later AmneziaDNS install must not override an off switch.
            cfg["dns_transport_lock_manual"] = True

        cfg.pop("firewall", None)
        self._store_dns_config(cfg)
        _run(["systemctl", "daemon-reload"], timeout=3.0)
        _run(["systemctl", "enable", "awg-uplink-dns-refresh.timer"], timeout=3.0)
        _run(["systemctl", "start", "awg-uplink-dns-refresh.timer"], timeout=3.0)
        rc, out, err = _run(["systemctl", "start", "awg-uplink-dns-refresh.service"], timeout=180.0)
        if rc != 0:
            msg = (err or out or "awg-uplink-dns-refresh.service failed").strip()
            self._notify_service_start_error("awg-uplink-dns-refresh.service", msg)
            raise RuntimeError(msg)
        self._restart_awg_uplink_firewall()
        _run(["systemctl", "enable", "awg-uplink-dns-transport-lock.service"], timeout=3.0)
        _run(["systemctl", "restart", "awg-uplink-dns-transport-lock.service"], timeout=45.0)
        _run(["systemctl", "enable", "awg-uplink-amnezia-dns-watch.service"], timeout=3.0)
        _run(["systemctl", "restart", "awg-uplink-amnezia-dns-watch.service"], timeout=20.0)
        _run(
            ["python3", "/usr/local/sbin/awg-uplink-amnezia-dns-watch.py", "--once"],
            timeout=45.0,
        )
        return self._dns_config_payload()

    def _normalize_geo_entry(self, item) -> dict:
        if isinstance(item, str):
            return {"url": item.strip(), "status": "ожидает проверки", "enabled": True, "protected": False}
        if not isinstance(item, dict):
            return {"url": "", "status": "ожидает проверки", "enabled": True, "protected": False}
        return {
            "url": str(item.get("url", "")).strip(),
            "status": str(item.get("status", "ожидает проверки") or "ожидает проверки"),
            "enabled": bool(item.get("enabled", True)),
            "protected": bool(item.get("protected", False)),
        }

    def _normalize_geo_cfg(self, raw) -> dict:
        geo = raw if isinstance(raw, dict) else {}
        ready = geo.get("readyLinks", {}) if isinstance(geo.get("readyLinks", {}), dict) else {}
        lists = geo.get("lists", {}) if isinstance(geo.get("lists", {}), dict) else {}
        target = str(geo.get("target", "tunnel") or "tunnel").strip().lower()
        if target not in ("tunnel", "egress"):
            target = "tunnel"
        return {
            "target": target,
            "ipMode": bool(geo.get("ipMode", False)),
            "domainMode": bool(geo.get("domainMode", False)),
            "readyLinks": {
                "ip": [self._normalize_geo_entry(x) for x in (ready.get("ip", []) if isinstance(ready.get("ip", []), list) else [])],
                "domain": [
                    self._normalize_geo_entry(x)
                    for x in (ready.get("domain", []) if isinstance(ready.get("domain", []), list) else [])
                ],
            },
            "lists": {
                "ipInclude": str(lists.get("ipInclude", "")),
                "ipExclude": str(lists.get("ipExclude", "")),
                "domainInclude": str(lists.get("domainInclude", "")),
                "domainExclude": str(lists.get("domainExclude", "")),
            },
        }

    def _netplan_path(self) -> str:
        explicit = os.environ.get("AWG_WEBUI_NETPLAN_PATH", "").strip()
        if explicit:
            return explicit
        d = Path("/etc/netplan")
        if not d.exists():
            return "/etc/netplan/50-cloud-init.yaml"
        candidates = sorted(list(d.glob("*.yaml")) + list(d.glob("*.yml")))
        if not candidates:
            return "/etc/netplan/50-cloud-init.yaml"
        for c in candidates:
            if c.name == "50-cloud-init.yaml":
                return str(c)
        return str(candidates[0])

    def _validate_netplan_text(self, pth: str, cfg_text: str) -> tuple[bool, str]:
        path_obj = Path(pth)
        old_exists = path_obj.exists()
        old_text = _read_text(pth, "") if old_exists else ""
        data = cfg_text if cfg_text.endswith("\n") else (cfg_text + "\n")
        try:
            _mkdir(str(path_obj.parent))
            _write_text(pth, data)
            rc, out, err = _run(["netplan", "generate"], timeout=20.0)
            if rc != 0:
                return False, (err or out or "netplan generate failed").strip()
            return True, ""
        finally:
            try:
                if old_exists:
                    _write_text(pth, old_text if old_text.endswith("\n") else (old_text + "\n"))
                else:
                    if path_obj.exists():
                        path_obj.unlink()
            except Exception:
                pass

    def _repo_root(self) -> Path:
        # webui/server.py lives under <repo>/webui/server.py
        return Path(__file__).resolve().parent.parent

    def _runtime_src_root(self) -> Path:
        """Каталог с lib/ и systemd/ (после bootstrap — /opt/awg-uplink).

        Если webui запущен из другого пути, но полное дерево лежит в /opt/awg-uplink,
        берём оттуда же, что и awg-webui-iface-routing-apply в bootstrap."""
        candidates = (
            self._repo_root(),
            Path("/opt/awg-uplink"),
            Path("/root/awg-uplink"),
        )
        for base in candidates:
            try:
                b = base.resolve()
            except OSError:
                continue
            if not (b / "lib" / "awg-uplink-dns-refresh.py").exists():
                continue
            if not (b / "systemd" / "awg-uplink-dns-refresh.service").exists():
                continue
            return b
        return self._repo_root().resolve()

    def _iface_service_state(self) -> dict:
        name = "awg-webui-ifaces.service"
        rc_a, out_a, _ = _run(["systemctl", "is-active", name], timeout=1.5)
        rc_e, out_e, _ = _run(["systemctl", "is-enabled", name], timeout=1.5)
        active = (out_a or "").strip() if rc_a == 0 else "inactive"
        enabled = (out_e or "").strip() if rc_e == 0 else "disabled"
        return {"name": name, "active": active, "enabled": enabled, "ok": active == "active"}

    def _tunnels_json_path(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "tunnels.json")

    def _tunnel_manage_script(self) -> str:
        return "/usr/local/sbin/awg-uplink-tunnel-manage.py"

    def _migrate_tunnels_config(self, cfg: dict, *, initial: bool = False) -> tuple[dict, bool]:
        """Дополнить tunnels.json после апгрейда (--update-files-only не создавал файл)."""
        changed = bool(initial)
        defaults = self._default_tunnels_config()
        if initial:
            for tid in ("tunnel1", "tunnel2"):
                ifname = self._tunnel_ifname_from_cfg(cfg, tid)
                conf_paths = (
                    Path(f"/etc/amnezia/amneziawg/{ifname}.conf"),
                    Path(f"/etc/wireguard/{ifname}.conf"),
                )
                has_conf = any(p.exists() for p in conf_paths)
                if has_conf and not cfg.get(tid, {}).get("enabled"):
                    cfg.setdefault(tid, {})["enabled"] = True
                    changed = True
            if Path("/etc/amnezia/amneziawg/awg-uplink.conf").exists() and str(cfg.get("active") or "") not in (
                "tunnel1",
                "tunnel2",
            ):
                cfg["active"] = "tunnel1"
                changed = True
        h = cfg.setdefault("health", {})
        dh = defaults.get("health") if isinstance(defaults.get("health"), dict) else {}
        if not h.get("targets"):
            h["targets"] = list(dh.get("targets") or ["1.1.1.1", "8.8.8.8"])
            changed = True
        for key in ("interval_sec", "fail_count", "recover_count", "ping_timeout_sec"):
            if key not in h or h.get(key) in (None, "", 0):
                if key in dh:
                    h[key] = dh[key]
                    changed = True
        if not isinstance(cfg.get("health_state"), dict):
            cfg["health_state"] = defaults.get("health_state", {})
            changed = True
        return self._normalize_tunnels_config(cfg), changed

    def _tunnel_ifname_from_cfg(self, cfg: dict, tid: str) -> str:
        t = cfg.get(tid) if isinstance(cfg.get(tid), dict) else {}
        return str(t.get("ifname") or ("awg-uplink" if tid == "tunnel1" else "awg-uplink-2")).strip()

    def _load_tunnels_config(self) -> dict:
        path = Path(self._tunnels_json_path())
        initial = not path.exists() or not _read_text(str(path), "").strip()
        if initial:
            cfg = self._default_tunnels_config()
            cfg, changed = self._migrate_tunnels_config(cfg, initial=True)
            if changed:
                self._store_tunnels_config(cfg)
            return cfg
        raw = _read_text(str(path), "")
        try:
            obj = json.loads(raw)
            cfg = self._normalize_tunnels_config(obj if isinstance(obj, dict) else {})
        except Exception:
            cfg = self._default_tunnels_config()
        cfg, changed = self._migrate_tunnels_config(cfg, initial=False)
        if changed:
            self._store_tunnels_config(cfg)
        return cfg

    def _default_tunnels_config(self) -> dict:
        return {
            "tunnel1": {
                "id": "tunnel1",
                "ifname": "awg-uplink",
                "label": "Туннель 1",
                "enabled": True,
            },
            "tunnel2": {
                "id": "tunnel2",
                "ifname": "awg-uplink-2",
                "label": "Туннель 2",
                "enabled": False,
            },
            "active": "tunnel1",
            "health": {
                "targets": ["1.1.1.1", "8.8.8.8"],
                "interval_sec": 30,
                "fail_count": 3,
                "recover_count": 2,
                "ping_timeout_sec": 3,
            },
            "health_state": {
                "tunnel1": {"fail_streak": 0, "ok_streak": 0, "last_ping_ok": None, "last_check_at": None},
                "tunnel2": {"fail_streak": 0, "ok_streak": 0, "last_ping_ok": None, "last_check_at": None},
            },
        }

    def _normalize_tunnels_config(self, raw: dict) -> dict:
        base = self._default_tunnels_config()
        for tid in ("tunnel1", "tunnel2"):
            t = raw.get(tid) if isinstance(raw.get(tid), dict) else {}
            base[tid].update(
                {
                    "id": tid,
                    "ifname": str(t.get("ifname") or base[tid]["ifname"]).strip() or base[tid]["ifname"],
                    "label": str(t.get("label") or base[tid]["label"]).strip() or base[tid]["label"],
                    "enabled": bool(t.get("enabled", base[tid]["enabled"])),
                }
            )
        act = str(raw.get("active", "tunnel1") or "tunnel1").strip()
        if act not in ("tunnel1", "tunnel2"):
            act = "tunnel1"
        base["active"] = act
        h = raw.get("health") if isinstance(raw.get("health"), dict) else {}
        bh = base["health"]
        targets = h.get("targets")
        if isinstance(targets, list):
            parsed = [str(x).strip() for x in targets if str(x).strip()]
            if parsed:
                bh["targets"] = parsed
        elif isinstance(targets, str):
            parsed = [x.strip() for x in re.split(r"[\s,;]+", targets) if x.strip()]
            if parsed:
                bh["targets"] = parsed
        for key in ("interval_sec", "fail_count", "recover_count", "ping_timeout_sec"):
            if key in h:
                try:
                    bh[key] = max(1, int(h[key]))
                except (TypeError, ValueError):
                    pass
        hs = raw.get("health_state") if isinstance(raw.get("health_state"), dict) else {}
        for tid in ("tunnel1", "tunnel2"):
            st = hs.get(tid) if isinstance(hs.get(tid), dict) else {}
            base["health_state"][tid] = {
                "fail_streak": int(st.get("fail_streak", 0) or 0),
                "ok_streak": int(st.get("ok_streak", 0) or 0),
                "last_ping_ok": st.get("last_ping_ok"),
                "last_check_at": st.get("last_check_at"),
            }
        return base

    def _store_tunnels_config(self, cfg: dict) -> None:
        _mkdir(self._webui_cfg_dir())
        _write_text(self._tunnels_json_path(), json.dumps(self._normalize_tunnels_config(cfg), ensure_ascii=False, indent=2) + "\n")
        os.chmod(self._tunnels_json_path(), 0o600)

    def _tunnel_ifname(self, tunnel_id: str) -> str:
        cfg = self._load_tunnels_config()
        t = cfg.get(tunnel_id, {}) if isinstance(cfg.get(tunnel_id), dict) else {}
        defaults = {"tunnel1": "awg-uplink", "tunnel2": "awg-uplink-2"}
        return str(t.get("ifname") or defaults.get(tunnel_id, "awg-uplink")).strip()

    def _tunnel_conf_paths(self, ifname: str) -> list[Path]:
        return [
            Path(f"/etc/amnezia/amneziawg/{ifname}.conf"),
            Path(f"/etc/wireguard/{ifname}.conf"),
        ]

    def _tunnel_conf_exists(self, ifname: str) -> bool:
        return any(p.exists() for p in self._tunnel_conf_paths(ifname))

    def _active_tunnel_id(self) -> str:
        env = self._load_iface_env_values()
        act = str(env.get("TUNNEL_ACTIVE") or "").strip()
        if act in ("tunnel1", "tunnel2"):
            return act
        cfg = self._load_tunnels_config()
        return str(cfg.get("active") or "tunnel1")

    def _active_tunnel_ifname(self) -> str:
        env = self._load_iface_env_values()
        iface = str(env.get("TUNNEL_IFACE") or "").strip()
        if iface:
            return iface
        return self._tunnel_ifname(self._active_tunnel_id())

    def _tunnel_link_up(self, ifname: str) -> bool:
        rc, out, _ = _run(["ip", "-j", "link", "show", "dev", ifname], timeout=2.0)
        if rc != 0:
            return False
        try:
            items = json.loads(out)
            if not items:
                return False
            flags = items[0].get("flags", []) or []
            return "UP" in flags
        except Exception:
            return False

    def _tunnel_iface_up(self) -> bool:
        """True if active tunnel device exists and is UP."""
        return self._tunnel_link_up(self._active_tunnel_ifname())

    def _apply_tunnels_runtime(self, *, restart_routing: bool = False) -> None:
        script = self._tunnel_manage_script()
        if not Path(script).is_file():
            return
        env = os.environ.copy()
        env["AWG_WEBUI_CFG_DIR"] = self._webui_cfg_dir()
        env["AWG_TUNNEL_RESTART_ROUTING"] = "1" if restart_routing else "0"
        proc = subprocess.run(
            ["python3", script, "apply"],
            capture_output=True,
            text=True,
            timeout=90.0,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "tunnel apply failed").strip()
            raise RuntimeError(err)
        cfg = self._load_tunnels_config()
        en = [tid for tid in ("tunnel1", "tunnel2") if cfg.get(tid, {}).get("enabled")]
        unit = "awg-uplink-tunnel-failover.service"
        if len(en) >= 1:
            _run(["systemctl", "enable", unit], timeout=5.0)
            _run(["systemctl", "restart", unit], timeout=15.0)
        else:
            _run(["systemctl", "stop", unit], timeout=15.0)
            _run(["systemctl", "disable", unit], timeout=5.0)

    def _tunnel_ping_meta(self, cfg: dict, tid: str) -> dict:
        if not cfg.get(tid, {}).get("enabled"):
            return {"ping_ok": None, "ping_checked": False, "ping_status": "выключен"}
        hs = cfg.get("health_state", {}).get(tid, {})
        if not isinstance(hs, dict):
            hs = {}
        last_at = hs.get("last_check_at")
        if last_at is None:
            return {"ping_ok": None, "ping_checked": False, "ping_status": "ожидает проверки"}
        ok = bool(hs.get("last_ping_ok"))
        if ok:
            return {"ping_ok": True, "ping_checked": True, "ping_status": "связь OK (ping)"}
        return {"ping_ok": False, "ping_checked": True, "ping_status": "нет связи (ping)"}

    def _tunnel_traffic_required(self) -> tuple[bool, str]:
        """Нужен ли хотя бы один включённый туннель для текущей маршрутизации/MTProto."""
        reasons: list[str] = []
        iface = self._load_iface_config()
        route_mode = str(iface.get("route_mode", "egress") or "egress").strip().lower()
        if route_mode == "tunnel":
            reasons.append("маршрут в туннель")
        elif route_mode == "georouting":
            geo = iface.get("geo") if isinstance(iface.get("geo"), dict) else self._load_geo_config()
            target = str(geo.get("target", "tunnel") or "tunnel").strip().lower()
            if target == "tunnel":
                reasons.append("georouting → туннель")
        prefs = self._load_mtproto_prefs()
        cfg_text = _read_text(self._mtproto_config_path(), "")
        mtp = _effective_mtproto_outbound_mode(prefs, cfg_text, iface)
        if mtp == "tunnel":
            reasons.append("MTProto → туннель")
        return bool(reasons), "; ".join(reasons)

    def _tunnel_is_viable_for_traffic(self, tcfg: dict, tid: str) -> bool:
        """Включён, есть конфиг, link UP, ping не подтверждён как провал."""
        ifname = self._tunnel_ifname(tid)
        if not self._tunnel_conf_exists(ifname):
            return False
        if not bool(tcfg.get(tid, {}).get("enabled")):
            return False
        if not self._tunnel_link_up(ifname):
            return False
        ping = self._tunnel_ping_meta(tcfg, tid)
        if ping.get("ping_checked") and ping.get("ping_ok") is False:
            return False
        return True

    def _tunnel_ui_policy(self, tcfg: dict) -> dict[str, dict]:
        """enabled/toggle_locked/delete_locked для UI и сохранения."""
        traffic_req, traffic_reason = self._tunnel_traffic_required()
        staged: dict[str, dict] = {}
        for tid in ("tunnel1", "tunnel2"):
            ifname = self._tunnel_ifname(tid)
            configured = self._tunnel_conf_exists(ifname)
            enabled = bool(tcfg.get(tid, {}).get("enabled"))
            if not configured:
                enabled = False
            staged[tid] = {"configured": configured, "enabled": enabled}
        enabled_ids = [tid for tid in ("tunnel1", "tunnel2") if staged[tid]["enabled"]]
        viable_ids = [tid for tid in enabled_ids if self._tunnel_is_viable_for_traffic(tcfg, tid)]
        lock_msg = f"Туннель используется ({traffic_reason}) — отключить нельзя"
        delete_msg = f"Туннель используется ({traffic_reason}) — удалить нельзя"
        out: dict[str, dict] = {}
        for tid in ("tunnel1", "tunnel2"):
            configured = staged[tid]["configured"]
            enabled = staged[tid]["enabled"]
            toggle_locked = False
            toggle_lock_reason = ""
            delete_locked = False
            delete_lock_reason = ""
            if not configured:
                toggle_locked = True
                enabled = False
                toggle_lock_reason = "Сначала импортируйте конфиг (.conf)"
                delete_locked = True
                delete_lock_reason = "Конфиг не задан"
            elif traffic_req and tid in enabled_ids:
                only_enabled_in_cfg = len(enabled_ids) == 1
                only_viable = tid in viable_ids and len(viable_ids) == 1
                if only_enabled_in_cfg or only_viable:
                    toggle_locked = True
                    enabled = True
                    toggle_lock_reason = lock_msg
                    delete_locked = True
                    delete_lock_reason = delete_msg
            out[tid] = {
                "enabled": enabled,
                "configured": configured,
                "toggle_locked": toggle_locked,
                "toggle_lock_reason": toggle_lock_reason,
                "delete_locked": delete_locked,
                "delete_lock_reason": delete_lock_reason,
            }
        return out

    def _tunnel_status_payload(self, tunnel_id: str | None = None) -> dict:
        cfg = self._load_tunnels_config()
        policy = self._tunnel_ui_policy(cfg)
        traffic_req, traffic_reason = self._tunnel_traffic_required()
        active = self._active_tunnel_id()
        out = {
            "active": active,
            "failover_enabled": False,
            "health_watch_enabled": False,
            "tunnel_traffic_required": traffic_req,
            "tunnel_traffic_reason": traffic_reason,
            "tunnels": {},
        }
        ids = [tunnel_id] if tunnel_id in ("tunnel1", "tunnel2") else ("tunnel1", "tunnel2")
        enabled_n = 0
        for tid in ids:
            ifname = self._tunnel_ifname(tid)
            conf_ok = self._tunnel_conf_exists(ifname)
            pol = policy.get(tid, {})
            en = bool(pol.get("enabled"))
            if en:
                enabled_n += 1
            ping_cfg = dict(cfg)
            ping_cfg[tid] = dict(cfg.get(tid, {}))
            ping_cfg[tid]["enabled"] = en
            conf_text = ""
            if conf_ok:
                for pth in self._tunnel_conf_paths(ifname):
                    if pth.exists():
                        conf_text = _read_text(str(pth), "")
                        break
            out["tunnels"][tid] = {
                "id": tid,
                "ifname": ifname,
                "label": cfg.get(tid, {}).get("label") or tid,
                "enabled": en,
                "configured": conf_ok,
                "protocol": _classify_awg_protocol(conf_text) if conf_ok else "unknown",
                "link_up": self._tunnel_link_up(ifname),
                "is_active": tid == active,
                "toggle_locked": bool(pol.get("toggle_locked")),
                "toggle_lock_reason": str(pol.get("toggle_lock_reason") or ""),
                "delete_locked": bool(pol.get("delete_locked")),
                "delete_lock_reason": str(pol.get("delete_lock_reason") or ""),
                **self._tunnel_ping_meta(ping_cfg, tid),
            }
        out["failover_enabled"] = enabled_n >= 2
        out["health_watch_enabled"] = enabled_n >= 1
        out["stack"] = _awg_stack_payload()
        h = cfg.get("health") if isinstance(cfg.get("health"), dict) else {}
        dh = self._default_tunnels_config().get("health", {})
        if not h.get("targets"):
            h = dict(dh)
            h["targets"] = list(dh.get("targets") or ["1.1.1.1", "8.8.8.8"])
        out["health"] = h
        out["health_state"] = cfg.get("health_state")
        return out

    def _load_iface_config(self) -> dict:
        raw = _read_text(self._webui_iface_json(), "")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                return {}
            return obj
        except Exception:
            return {}

    def _load_geo_config(self) -> dict:
        raw = _read_text(self._webui_geo_json(), "")
        if not raw.strip():
            return self._normalize_geo_cfg({})
        try:
            obj = json.loads(raw)
            return self._normalize_geo_cfg(obj)
        except Exception:
            return self._normalize_geo_cfg({})

    def _store_iface_config(self, cfg: dict):
        c = dict(cfg)
        c.pop("geo", None)
        c.pop("public_ingress_ip", None)
        c.pop("amnezia_ssh_host", None)
        _mkdir(self._webui_cfg_dir())
        _write_text(self._webui_iface_json(), json.dumps(c, ensure_ascii=False, indent=2) + "\n")

    def _set_webui_env_key(self, key: str, value: str) -> None:
        path = Path(self._webui_cfg_dir()) / "webui.env"
        lines: list[str] = []
        if path.is_file():
            lines = path.read_text(encoding="utf-8").splitlines()
        found = False
        out: list[str] = []
        prefix = f"{key}="
        for line in lines:
            if line.strip().startswith(prefix):
                if not found:
                    out.append(f"{key}={value}")
                    found = True
                continue
            out.append(line)
        if not found:
            out.append(f"{key}={value}")
        _mkdir(self._webui_cfg_dir())
        _write_text(str(path), "\n".join(out) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _store_access_config(self, cfg: dict) -> None:
        _mkdir(self._webui_cfg_dir())
        path = Path(self._webui_access_json())
        _write_text(str(path), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _access_payload(self) -> dict:
        iface = self._load_iface_config()
        access = _load_access_config()
        domain = str(access.get("domain") or "").strip()
        if not domain:
            domain = _access_domain_value(access)
        public_ip = str(access.get("public_ip") or "").strip()
        default_ip = _default_access_public_ip(iface if isinstance(iface, dict) else {})
        if not public_ip:
            public_ip = _access_public_ip_value(iface if isinstance(iface, dict) else {}, access)
        tls_mode = str(access.get("tls_mode") or "").strip() or (
            "letsencrypt" if domain and not _webui_tls_self_signed() else "self-signed"
        )
        live = _cert_live_status(domain, tls_mode)
        saved_at = 0
        try:
            saved_at = int(access.get("saved_at") or 0)
        except Exception:
            saved_at = 0
        return {
            "public_ip": public_ip,
            "public_ip_default": default_ip,
            "domain": domain if _access_domain_ok(domain) else "",
            "client_host": _client_facing_host(iface if isinstance(iface, dict) else {}),
            "saved_at": saved_at,
            "save_status": str(access.get("save_status") or ""),
            "save_error": str(access.get("save_error") or ""),
            "tls_mode": live.get("tls_mode") or tls_mode,
            "cert_status": str(live.get("cert_status") or access.get("cert_status") or ""),
            "cert_state": str(live.get("cert_state") or ""),
            "cert_state_label": str(live.get("cert_state_label") or live.get("cert_status") or ""),
            "cert_not_after": str(live.get("cert_not_after") or access.get("cert_not_after") or ""),
            "cert_not_after_unix": int(live.get("cert_not_after_unix") or 0),
            "cert_days_left": live.get("cert_days_left"),
            "cert_days_left_label": str(live.get("cert_days_left_label") or ""),
            "cert_kind": live.get("cert_kind") or "",
        }

    def _apply_access_tls(self, domain: str) -> dict:
        script = "/usr/local/sbin/awg-webui-tls-apply.sh"
        if not Path(script).is_file():
            alt = Path(__file__).resolve().parent.parent / "lib" / "awg-webui-tls-apply.sh"
            script = str(alt) if alt.is_file() else script
        if not Path(script).is_file():
            raise RuntimeError("скрипт выпуска сертификата не найден")
        if domain:
            mode = "letsencrypt"
            tls_domain = domain
        else:
            mode = "self-signed"
            tls_domain = "wb.ru"
        cmd = [
            "bash",
            script,
            "--domain",
            tls_domain,
            "--mode",
            mode,
            "--mask-port",
            str(self._panel_port()),
            "--ntfy-port",
            str(self._ntfy_port()),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180.0)
        except subprocess.TimeoutExpired as ex:
            raise RuntimeError("выпуск сертификата превысил время ожидания") from ex
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "ошибка выпуска сертификата").strip()
            raise RuntimeError(err.splitlines()[-1] if err else "ошибка выпуска сертификата")
        self._set_webui_env_key("AWG_UI_DOMAIN", tls_domain)
        self._set_webui_env_key("AWG_UI_TLS_MODE", mode)
        return _cert_live_status(domain, mode)

    def _op_access_save(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise RuntimeError("invalid body")
        public_ip = str(body.get("public_ip", "")).strip()
        domain = str(body.get("domain", "")).strip()
        iface = self._load_iface_config()
        if not public_ip:
            public_ip = _default_access_public_ip(iface if isinstance(iface, dict) else {})
        if not public_ip or not _ipv4_literal_ok(public_ip):
            raise RuntimeError("укажите публичный IPv4")
        if domain and not _access_domain_ok(domain):
            raise RuntimeError("некорректный домен")
        prev = _load_access_config()
        now = int(time.time())
        draft = {
            "public_ip": public_ip,
            "domain": domain,
            "saved_at": now,
            "save_status": "saving",
            "save_error": "",
            "tls_mode": str(prev.get("tls_mode") or "self-signed"),
            "cert_status": str(prev.get("cert_status") or ""),
            "cert_not_after": str(prev.get("cert_not_after") or ""),
        }
        self._store_access_config(draft)
        try:
            if _access_tls_needs_apply(domain):
                live = self._apply_access_tls(domain)
            else:
                mode = "letsencrypt" if domain else "self-signed"
                tls_domain = domain or "wb.ru"
                self._set_webui_env_key("AWG_UI_DOMAIN", tls_domain)
                self._set_webui_env_key("AWG_UI_TLS_MODE", mode)
                live = _cert_live_status(domain, mode)
            self._refresh_access_dependents()
        except Exception as ex:
            draft["save_status"] = "error"
            draft["save_error"] = str(ex)
            if _access_tls_needs_apply(domain):
                draft["cert_status"] = "ошибка"
            self._store_access_config(draft)
            raise
        draft.update(
            {
                "save_status": "ok",
                "save_error": "",
                "tls_mode": live.get("tls_mode") or ("letsencrypt" if domain else "self-signed"),
                "cert_status": live.get("cert_status") or "",
                "cert_not_after": live.get("cert_not_after") or "",
            }
        )
        self._store_access_config(draft)
        payload = self._access_payload()
        payload["ok"] = True
        payload["refreshed"] = list(_access_save_dependent_settings())
        reopen_host = domain or public_ip
        payload["panel_url"] = self._panel_https_url(reopen_host)
        payload["reopen_required"] = True
        payload["reopen_message"] = (
            "Сертификат и адрес панели обновлены. Откройте панель снова: " + payload["panel_url"]
            if payload["panel_url"]
            else "Сертификат обновлён. Откройте панель снова по новому адресу."
        )
        return payload

    def _refresh_mtproto_masking_vhost(self) -> None:
        mask_path = Path("/etc/nginx/sites-available/mtproto-masking")
        if not mask_path.is_file():
            return
        domain = _mtproto_web_host(_mtproto_web_panel_domain())
        original = mask_path.read_text(encoding="utf-8")
        patched = _patch_mtproto_masking_vhost_text(
            original, panel_port=_webui_panel_port(), domain=domain
        )
        if patched == original:
            return
        mask_path.write_text(patched, encoding="utf-8")
        rc, out, err = _run(["nginx", "-t"], timeout=20.0)
        if rc != 0:
            mask_path.write_text(original, encoding="utf-8")
            raise RuntimeError((err or out or "nginx -t failed").strip())
        rc, out, err = _run(["systemctl", "reload", "nginx"], timeout=20.0)
        if rc != 0:
            mask_path.write_text(original, encoding="utf-8")
            _run(["nginx", "-t"], timeout=20.0)
            _run(["systemctl", "reload", "nginx"], timeout=20.0)
            raise RuntimeError((err or out or "nginx reload failed").strip())

    def _refresh_access_dependents(self) -> None:
        """Rebuild host settings that read the saved public address or domain."""
        self._ensure_ntfy_public_url_synced()
        sync = self._sync_mtproto_derived_config(apply_routing=False)
        if not sync.get("skipped") and not sync.get("ok"):
            raise RuntimeError(str(sync.get("error") or "mtproto sync failed"))
        self._refresh_mtproto_masking_vhost()
        # Restarts iface routing, which reapplies Amnezia client routes and the
        # local DNAT for the public address just written to access.json.
        self._apply_iface_routing()

    def _store_geo_config(self, geo: dict):
        g = self._normalize_geo_cfg(geo)
        _mkdir(self._webui_cfg_dir())
        _write_text(self._webui_geo_json(), json.dumps(g, ensure_ascii=False, indent=2) + "\n")

    _PRESERVE_IFACE_ENV_KEYS = frozenset(
        {
            "TUNNEL_IFACE",
            "TUNNEL_ACTIVE",
            "TUNNEL1_IFACE",
            "TUNNEL2_IFACE",
            "TUNNEL_FAILOVER_ENABLED",
            "AWG_GEO_IP_AWG_IFACE",
            "AWG_GEO_DOMAIN_AWG_IFACE",
            "AWG_FW_AWG_IFACE",
        }
    )

    def _read_preserved_iface_env(self) -> dict[str, str]:
        path = Path(self._webui_iface_env())
        if not path.exists():
            return {}
        out: dict[str, str] = {}
        for line in _read_text(str(path), "").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key in self._PRESERVE_IFACE_ENV_KEYS:
                out[key] = val.strip().strip("'\"")
        return out

    def _write_iface_env(self, cfg: dict, mtproto_outbound_mode: str | None = None):
        egress_dev = str(cfg.get("egress_dev", "")).strip()
        egress_ip = str(cfg.get("egress_ip", "")).strip()
        egress_gw = str(cfg.get("egress_gw", "")).strip()
        ingress_dev = str(cfg.get("ingress_dev", "")).strip()
        ingress_ip = str(cfg.get("ingress_ip", "")).strip()
        ingress_gw = str(cfg.get("ingress_gw", "")).strip()
        route_mode = str(cfg.get("route_mode", "egress") or "egress").strip().lower()
        if route_mode not in ("egress", "tunnel", "georouting"):
            route_mode = "egress"
        if route_mode == "georouting":
            geo = cfg.get("geo", {}) if isinstance(cfg.get("geo", {}), dict) else self._load_geo_config()
            target = str(geo.get("target", "tunnel") or "tunnel").strip().lower()
            # If geo routes "listed resources" to tunnel => base default must be egress.
            # If geo routes "listed resources" to egress => base default must be tunnel.
            apply_mode = "tunnel" if target == "egress" else "egress"
        else:
            apply_mode = route_mode
        mtp_mode = str(mtproto_outbound_mode or "").strip().lower()
        if mtp_mode not in ("direct", "egress", "tunnel"):
            mtp_mode = ""

        ingress_enabled = bool(
            ingress_ip and ingress_dev and (ingress_ip != egress_ip or ingress_dev != egress_dev)
        )
        fw_en = True
        fw = cfg.get("firewall") if isinstance(cfg.get("firewall"), dict) else {}
        if isinstance(fw, dict) and "enabled" in fw:
            fw_en = self._coerce_firewall_enabled(fw.get("enabled"))
        env = [
            "ENABLE=1",
            f"AWG_FW_ENABLED={'1' if fw_en else '0'}",
            f"EGRESS_DEV={shlex.quote(egress_dev)}",
            f"EGRESS_IP={shlex.quote(egress_ip)}",
            f"EGRESS_GW={shlex.quote(egress_gw)}",
            "EGRESS_METRIC=100",
            f"INGRESS_ENABLED={'1' if ingress_enabled else '0'}",
            f"INGRESS_DEV={shlex.quote(ingress_dev)}",
            f"INGRESS_IP={shlex.quote(ingress_ip)}",
            f"INGRESS_GW={shlex.quote(ingress_gw)}",
            "INGRESS_TABLE=201",
            "INGRESS_RULE_PRIO=81",
            "EGRESS_TABLE=202",
            "EGRESS_RULE_PRIO=80",
            f"ROUTE_MODE={shlex.quote(apply_mode)}",
            f"MTPROTO_OUTBOUND_MODE={shlex.quote(mtp_mode)}",
            "# Tunnel + Docker-VPN: optional knobs for awg-webui-iface-routing-apply.sh",
            "# DOCKER_FORCE_PORT=39983",
            "# DOCKER_MARK_IN=amn0",
        ]
        preserved = self._read_preserved_iface_env()
        tunnel_if = str(preserved.get("TUNNEL_IFACE", "") or "").strip()
        written = {line.split("=", 1)[0] for line in env if "=" in line and not line.startswith("#")}
        for key, val in preserved.items():
            if key in ("AWG_GEO_IP_AWG_IFACE", "AWG_GEO_DOMAIN_AWG_IFACE", "AWG_FW_AWG_IFACE") and tunnel_if:
                val = tunnel_if
            if key not in written and val:
                env.append(f"{key}={shlex.quote(val)}")
        env.append("")
        _mkdir(self._webui_cfg_dir())
        _write_text(self._webui_iface_env(), "\n".join(env))

    def _effective_base_route_mode(self, cfg: dict) -> str:
        route_mode = str(cfg.get("route_mode", "egress") or "egress").strip().lower()
        if route_mode not in ("egress", "tunnel", "georouting"):
            route_mode = "egress"
        if route_mode != "georouting":
            return route_mode
        geo = cfg.get("geo", {}) if isinstance(cfg.get("geo", {}), dict) else self._load_geo_config()
        target = str(geo.get("target", "tunnel") or "tunnel").strip().lower()
        # See _write_iface_env mapping.
        return "tunnel" if target == "egress" else "egress"

    def _is_geo_ip_enabled(self, cfg: dict) -> bool:
        if str(cfg.get("route_mode", "egress")).strip().lower() != "georouting":
            return False
        geo = cfg.get("geo", {}) if isinstance(cfg.get("geo", {}), dict) else self._load_geo_config()
        return bool(geo.get("ipMode", False))

    def _is_geo_domain_enabled(self, cfg: dict) -> bool:
        if str(cfg.get("route_mode", "egress")).strip().lower() != "georouting":
            return False
        geo = cfg.get("geo", {}) if isinstance(cfg.get("geo", {}), dict) else self._load_geo_config()
        return bool(geo.get("domainMode", False))

    def _install_iface_runtime(self):
        root = self._runtime_src_root()
        script_src = root / "lib" / "awg-webui-iface-routing-apply.sh"
        unit_src = root / "systemd" / "awg-webui-ifaces.service"
        script_dst = "/usr/local/sbin/awg-webui-iface-routing-apply.sh"
        unit_dst = "/etc/systemd/system/awg-webui-ifaces.service"
        if not script_src.exists() or not unit_src.exists():
            raise RuntimeError("webui routing runtime files are missing (lib/systemd)")
        shutil.copyfile(str(script_src), script_dst)
        os.chmod(script_dst, 0o755)
        shutil.copyfile(str(unit_src), unit_dst)
        hook_src = root / "lib" / "awg-webui-ifaces-networkd.sh"
        if hook_src.exists():
            hook_dir = Path("/etc/networkd-dispatcher/routable.d")
            hook_dir.mkdir(parents=True, exist_ok=True)
            hook_dst = str(hook_dir / "50-awg-webui-ifaces")
            shutil.copyfile(str(hook_src), hook_dst)
            os.chmod(hook_dst, 0o755)
            _run(["systemctl", "daemon-reload"], timeout=3.0)
            _run(["systemctl", "enable", "--now", "networkd-dispatcher.service"], timeout=10.0)
        geo_ip_script_src = str(root / "lib" / "awg-uplink-geo-ip-refresh.py")
        geo_ip_script_dst = "/usr/local/sbin/awg-uplink-geo-ip-refresh.py"
        geo_ip_service_src = str(root / "systemd" / "awg-uplink-geo-ip-refresh.service")
        geo_ip_timer_src = str(root / "systemd" / "awg-uplink-geo-ip-refresh.timer")
        if not Path(geo_ip_script_src).exists() or not Path(geo_ip_service_src).exists() or not Path(geo_ip_timer_src).exists():
            raise RuntimeError("geo-ip runtime files are missing (lib/systemd)")
        shutil.copyfile(geo_ip_script_src, geo_ip_script_dst)
        os.chmod(geo_ip_script_dst, 0o755)
        shutil.copyfile(geo_ip_service_src, "/etc/systemd/system/awg-uplink-geo-ip-refresh.service")
        shutil.copyfile(geo_ip_timer_src, "/etc/systemd/system/awg-uplink-geo-ip-refresh.timer")
        geo_domain_script_src = str(root / "lib" / "awg-uplink-geo-domain-refresh.py")
        geo_domain_script_dst = "/usr/local/sbin/awg-uplink-geo-domain-refresh.py"
        geo_domain_service_src = str(root / "systemd" / "awg-uplink-geo-domain-refresh.service")
        geo_domain_timer_src = str(root / "systemd" / "awg-uplink-geo-domain-refresh.timer")
        geo_domain_rotate_svc = str(root / "systemd" / "awg-uplink-geo-domain-nft-rotate.service")
        geo_domain_rotate_tmr = str(root / "systemd" / "awg-uplink-geo-domain-nft-rotate.timer")
        if (
            not Path(geo_domain_script_src).exists()
            or not Path(geo_domain_service_src).exists()
            or not Path(geo_domain_timer_src).exists()
            or not Path(geo_domain_rotate_svc).exists()
            or not Path(geo_domain_rotate_tmr).exists()
        ):
            raise RuntimeError("geo-domain runtime files are missing (lib/systemd)")
        shutil.copyfile(geo_domain_script_src, geo_domain_script_dst)
        os.chmod(geo_domain_script_dst, 0o755)
        shutil.copyfile(geo_domain_service_src, "/etc/systemd/system/awg-uplink-geo-domain-refresh.service")
        shutil.copyfile(geo_domain_timer_src, "/etc/systemd/system/awg-uplink-geo-domain-refresh.timer")
        shutil.copyfile(geo_domain_rotate_svc, "/etc/systemd/system/awg-uplink-geo-domain-nft-rotate.service")
        shutil.copyfile(geo_domain_rotate_tmr, "/etc/systemd/system/awg-uplink-geo-domain-nft-rotate.timer")
        mihomo_apply_src = str(root / "lib" / "awg-uplink-mihomo-apply.py")
        mihomo_install_src = str(root / "lib" / "awg-uplink-mihomo-install.sh")
        mihomo_unit_src = str(root / "systemd" / "awg-uplink-mihomo.service")
        if not Path(mihomo_apply_src).exists() or not Path(mihomo_install_src).exists() or not Path(mihomo_unit_src).exists():
            raise RuntimeError("mihomo runtime files are missing (lib/systemd)")
        shutil.copyfile(mihomo_apply_src, "/usr/local/sbin/awg-uplink-mihomo-apply.py")
        os.chmod("/usr/local/sbin/awg-uplink-mihomo-apply.py", 0o755)
        client_routes_src = str(root / "lib" / "awg-uplink-amnezia-client-routes.py")
        if Path(client_routes_src).is_file():
            shutil.copyfile(client_routes_src, "/usr/local/sbin/awg-uplink-amnezia-client-routes.py")
            os.chmod("/usr/local/sbin/awg-uplink-amnezia-client-routes.py", 0o755)
        shutil.copyfile(mihomo_install_src, "/usr/local/sbin/awg-uplink-mihomo-install.sh")
        os.chmod("/usr/local/sbin/awg-uplink-mihomo-install.sh", 0o755)
        shutil.copyfile(mihomo_unit_src, "/etc/systemd/system/awg-uplink-mihomo.service")
        if not Path("/usr/local/bin/mihomo").is_file():
            rc, out, err = _run(["bash", "/usr/local/sbin/awg-uplink-mihomo-install.sh"], timeout=180.0)
            if rc != 0:
                raise RuntimeError((err or out or "mihomo install failed").strip())
        dns_refresh_py = str(root / "lib" / "awg-uplink-dns-refresh.py")
        fw_py = str(root / "lib" / "awg-uplink-firewall-apply.py")
        dns_svc = str(root / "systemd" / "awg-uplink-dns-refresh.service")
        dns_tmr = str(root / "systemd" / "awg-uplink-dns-refresh.timer")
        fw_svc = str(root / "systemd" / "awg-uplink-firewall.service")
        tl_py = str(root / "lib" / "awg-uplink-dns-transport-lock.py")
        tl_svc = str(root / "systemd" / "awg-uplink-dns-transport-lock.service")
        amn_watch_py = str(root / "lib" / "awg-uplink-amnezia-dns-watch.py")
        amn_watch_unit = str(root / "systemd" / "awg-uplink-amnezia-dns-watch.service")
        if (
            not Path(dns_refresh_py).exists()
            or not Path(fw_py).exists()
            or not Path(dns_svc).exists()
            or not Path(dns_tmr).exists()
            or not Path(fw_svc).exists()
            or not Path(tl_py).exists()
            or not Path(tl_svc).exists()
            or not Path(amn_watch_py).exists()
            or not Path(amn_watch_unit).exists()
        ):
            raise RuntimeError("dns/firewall runtime files are missing (lib/systemd)")
        shutil.copyfile(dns_refresh_py, "/usr/local/sbin/awg-uplink-dns-refresh.py")
        os.chmod("/usr/local/sbin/awg-uplink-dns-refresh.py", 0o755)
        shutil.copyfile(fw_py, "/usr/local/sbin/awg-uplink-firewall-apply.py")
        os.chmod("/usr/local/sbin/awg-uplink-firewall-apply.py", 0o755)
        fw_svc_py = str(root / "lib" / "awg_uplink_fw_services.py")
        if Path(fw_svc_py).is_file():
            shutil.copyfile(fw_svc_py, "/usr/local/sbin/awg_uplink_fw_services.py")
            os.chmod("/usr/local/sbin/awg_uplink_fw_services.py", 0o644)
        shutil.copyfile(amn_watch_py, "/usr/local/sbin/awg-uplink-amnezia-dns-watch.py")
        os.chmod("/usr/local/sbin/awg-uplink-amnezia-dns-watch.py", 0o755)
        shutil.copyfile(amn_watch_unit, "/etc/systemd/system/awg-uplink-amnezia-dns-watch.service")
        shutil.copyfile(dns_svc, "/etc/systemd/system/awg-uplink-dns-refresh.service")
        shutil.copyfile(dns_tmr, "/etc/systemd/system/awg-uplink-dns-refresh.timer")
        shutil.copyfile(fw_svc, "/etc/systemd/system/awg-uplink-firewall.service")
        shutil.copyfile(tl_py, "/usr/local/sbin/awg-uplink-dns-transport-lock.py")
        os.chmod("/usr/local/sbin/awg-uplink-dns-transport-lock.py", 0o755)
        shutil.copyfile(tl_svc, "/etc/systemd/system/awg-uplink-dns-transport-lock.service")
        tun_py = str(root / "lib" / "awg-uplink-tunnel-manage.py")
        tun_svc = str(root / "systemd" / "awg-uplink-tunnel-failover.service")
        if Path(tun_py).exists():
            shutil.copyfile(tun_py, "/usr/local/sbin/awg-uplink-tunnel-manage.py")
            os.chmod("/usr/local/sbin/awg-uplink-tunnel-manage.py", 0o755)
        if Path(tun_svc).exists():
            shutil.copyfile(tun_svc, "/etc/systemd/system/awg-uplink-tunnel-failover.service")
        dc_unit = root / "systemd" / "dnscrypt-proxy.service"
        if not dc_unit.exists():
            raise RuntimeError("dnscrypt-proxy.service missing (systemd/)")
        shutil.copyfile(str(dc_unit), "/etc/systemd/system/dnscrypt-proxy.service")
        try:
            Path("/etc/systemd/system/dnscrypt-proxy.socket.d/awg-uplink.conf").unlink(missing_ok=True)
        except OSError:
            pass
        _run(["systemctl", "disable", "dnscrypt-proxy.socket"], timeout=5.0)
        _run(["systemctl", "stop", "dnscrypt-proxy.socket"], timeout=5.0)

    def _restart_awg_uplink_firewall(self) -> None:
        """Одноразовый unit с RemainAfterExit=yes: повторный `start` не запускает apply — нужен `restart`."""
        _run(["systemctl", "enable", "awg-uplink-firewall.service"], timeout=3.0)
        _run(["systemctl", "restart", "awg-uplink-firewall.service"], timeout=30.0)

    def _run_mihomo_apply(self) -> None:
        script = Path("/usr/local/sbin/awg-uplink-mihomo-apply.py")
        if not script.is_file():
            script = self._runtime_src_root() / "lib" / "awg-uplink-mihomo-apply.py"
        if script.is_file():
            _run(["python3", str(script)], timeout=120.0)

    def _apply_iface_routing(self, cfg: dict | None = None):
        """Apply interface routing; optional cfg to refresh geo policy tables after restart."""
        if cfg is None:
            cfg = self._load_iface_config()
        self._install_iface_runtime()
        self._apply_tunnels_runtime()
        _run(["systemctl", "daemon-reload"], timeout=3.0)
        _run(["systemctl", "enable", "awg-webui-ifaces.service"], timeout=3.0)
        rc, out, err = _run(["systemctl", "restart", "awg-webui-ifaces.service"], timeout=30.0)
        if rc != 0:
            msg = (err or out or "failed to restart awg-webui-ifaces.service").strip()
            self._notify_service_start_error("awg-webui-ifaces.service", msg)
            raise RuntimeError(msg)
        self._restart_awg_uplink_firewall()
        _run(["systemctl", "enable", "awg-uplink-dns-transport-lock.service"], timeout=3.0)
        _run(["systemctl", "restart", "awg-uplink-dns-transport-lock.service"], timeout=45.0)
        if str(cfg.get("route_mode", "")).strip().lower() == "georouting":
            self._apply_geo_ip_runtime(cfg, run_refresh_now=True)
            self._apply_geo_domain_runtime(cfg, run_refresh_now=True)
        else:
            self._run_mihomo_apply()

    def _apply_geo_ip_runtime(self, cfg: dict, *, run_refresh_now: bool = True):
        """run_refresh_now: однократный запуск awg-uplink-geo-ip-refresh.service (подтянуть списки в nft).
        False — при сохранении interfaces без кнопки «Применить» в карточке georouting; таймер при enabled оставляем."""
        enabled = self._is_geo_ip_enabled(cfg)
        _run(["systemctl", "daemon-reload"], timeout=3.0)
        if enabled:
            _run(["systemctl", "enable", "awg-uplink-geo-ip-refresh.timer"], timeout=3.0)
            if run_refresh_now:
                _run(["systemctl", "start", "awg-uplink-geo-ip-refresh.service"], timeout=180.0)
            _run(["systemctl", "start", "awg-uplink-geo-ip-refresh.timer"], timeout=3.0)
        else:
            _run(["systemctl", "stop", "awg-uplink-geo-ip-refresh.timer"], timeout=3.0)
            _run(["systemctl", "disable", "awg-uplink-geo-ip-refresh.timer"], timeout=3.0)
            _run(["systemctl", "start", "awg-uplink-geo-ip-refresh.service"], timeout=180.0)

    def _apply_geo_domain_runtime(self, cfg: dict, *, run_refresh_now: bool = True):
        enabled = self._is_geo_domain_enabled(cfg)
        _run(["systemctl", "daemon-reload"], timeout=3.0)
        _run(["systemctl", "enable", "awg-uplink-geo-domain-nft-rotate.timer"], timeout=3.0)
        _run(["systemctl", "start", "awg-uplink-geo-domain-nft-rotate.timer"], timeout=3.0)
        if enabled:
            _run(["systemctl", "enable", "awg-uplink-geo-domain-refresh.timer"], timeout=3.0)
            if run_refresh_now:
                _run(["systemctl", "start", "awg-uplink-geo-domain-refresh.service"], timeout=180.0)
            _run(["systemctl", "start", "awg-uplink-geo-domain-refresh.timer"], timeout=3.0)
        else:
            _run(["systemctl", "stop", "awg-uplink-geo-domain-refresh.timer"], timeout=3.0)
            _run(["systemctl", "disable", "awg-uplink-geo-domain-refresh.timer"], timeout=3.0)
            _run(["systemctl", "start", "awg-uplink-geo-domain-refresh.service"], timeout=180.0)

    def _routing_runtime_status(self, cfg: dict) -> dict:
        egress_dev = str(cfg.get("egress_dev", "")).strip()
        egress_ip = str(cfg.get("egress_ip", "")).strip()
        ingress_dev = str(cfg.get("ingress_dev", "")).strip()
        ingress_ip = str(cfg.get("ingress_ip", "")).strip()
        ingress_enabled = bool(
            ingress_ip and ingress_dev and (ingress_ip != egress_ip or ingress_dev != egress_dev)
        )
        route_mode = str(cfg.get("route_mode", "egress") or "egress").strip().lower()
        if route_mode not in ("egress", "tunnel", "georouting"):
            route_mode = "egress"
        effective = self._effective_base_route_mode(cfg)

        egress_gw = str(cfg.get("egress_gw", "")).strip()
        e_rc, e_out, _ = _run(["ip", "-4", "route", "show", "default"], timeout=2.0)
        default_lines = [ln.strip() for ln in (e_out or "").splitlines() if ln.strip()] if e_rc == 0 else []
        default_line = default_lines[0] if default_lines else ""
        egress_ok = False
        if effective == "tunnel":
            tun_dev = self._active_tunnel_ifname()
            egress_ok = any(f"dev {tun_dev}" in ln for ln in default_lines)
        else:
            for ln in default_lines:
                if f"dev {egress_dev}" not in ln:
                    continue
                if egress_gw and f"via {egress_gw}" not in ln:
                    continue
                egress_ok = True
                break
            # Some kernels/routes do not show explicit "src" in default route output,
            # so "dev + (optional via)" is treated as applied state.

        i_rc, i_out, _ = _run(["ip", "-4", "rule", "show"], timeout=2.0)
        ingress_rule_ok = bool(i_rc == 0 and ingress_enabled and ingress_ip and ingress_ip in i_out and "lookup 201" in i_out)
        if not ingress_enabled:
            ingress_rule_ok = True

        tunnel_rule_ok = True
        if effective == "tunnel":
            t_rc, t_out, _ = _run(["ip", "-4", "rule", "show", "priority", "90"], timeout=2.0)
            tunnel_rule_ok = bool(t_rc == 0 and "lookup 203" in (t_out or ""))

        svc = self._iface_service_state()
        applied = bool(svc.get("ok") and egress_ok and ingress_rule_ok and tunnel_rule_ok)
        return {
            "applied": applied,
            "egress_ok": egress_ok,
            "ingress_enabled": ingress_enabled,
            "ingress_ok": ingress_rule_ok,
            "route_mode": route_mode,
            "effective_route_mode": effective,
            "tunnel_rule_ok": tunnel_rule_ok,
            "service": svc,
            "default_route": default_line,
            "geo_ip_enabled": self._is_geo_ip_enabled(cfg),
            "geo_domain_enabled": self._is_geo_domain_enabled(cfg),
        }

    def _validate_iface_cfg(self, cfg: dict) -> tuple[bool, str]:
        ip_re = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
        for key in ("egress_dev", "egress_ip"):
            if not str(cfg.get(key, "")).strip():
                return False, f"{key} is required"
        for key in ("egress_ip", "egress_gw", "ingress_ip", "ingress_gw"):
            val = str(cfg.get(key, "")).strip()
            if val and not ip_re.match(val):
                return False, f"invalid {key}"
        return True, ""

    def _dev_default_gateway(self, dev: str) -> str:
        names = set(_iface_lookup_names(dev))
        if not names:
            return ""
        rc, out, _ = _run(["ip", "-4", "route", "show", "table", "all", "default"], timeout=2.0)
        if rc != 0:
            return ""
        for line in out.splitlines():
            dev_m = re.search(r"\bdev\s+(\S+)", line)
            via_m = re.search(r"\bvia\s+([0-9.]+)\b", line)
            if not via_m or not _valid_ipv4(via_m.group(1)):
                continue
            if dev_m and dev_m.group(1) in names:
                return via_m.group(1)
        return ""

    def _dev_cidrs(self, dev: str) -> list[str]:
        rc, out, _ = _run(["ip", "-4", "-o", "addr", "show", "dev", dev], timeout=2.0)
        if rc != 0:
            return []
        out_cidrs: list[str] = []
        for line in out.splitlines():
            parts = line.split()
            if "inet" not in parts:
                continue
            i = parts.index("inet")
            if i + 1 >= len(parts):
                continue
            cidr = parts[i + 1].strip()
            if "/" in cidr:
                out_cidrs.append(cidr)
        return out_cidrs

    def _recommended_gateway(self, dev: str, ip_addr: str, prefixlen: int | None) -> str:
        cidr = f"{ip_addr}/{prefixlen}" if prefixlen is not None else ""
        # Шлюз вне префикса адреса (/32 и чужая сеть, например 100.64.0.1) тоже подходит:
        # он доступен on-link на том же интерфейсе.
        by_default = self._dev_default_gateway(dev)
        if by_default and by_default != ip_addr:
            return by_default
        configured = _configured_gateway(dev)
        if configured and configured != ip_addr:
            return configured
        if cidr:
            guessed = _guess_gateway_from_cidr(cidr)
            if guessed and guessed != ip_addr:
                return guessed
        for c in self._dev_cidrs(dev):
            guessed = _guess_gateway_from_cidr(c)
            if guessed and guessed != ip_addr:
                return guessed
        return ""

    def _normalize_gateway(self, dev: str, ip_addr: str, gw: str) -> str:
        if not ip_addr:
            return ""
        gw = (gw or "").strip()
        # Явно заданный шлюз сохраняем даже вне подсети адреса. Иначе /32 + шлюз
        # из другой сети (типично 100.64.0.1) стирается и default уходит без via.
        if gw and _valid_ipv4(gw) and gw != ip_addr:
            return gw
        prefixlen = None
        for cidr in self._dev_cidrs(dev):
            try:
                net = ipaddress.ip_network(cidr, strict=False)
                if ipaddress.ip_address(ip_addr) in net:
                    prefixlen = net.prefixlen
                    break
            except Exception:
                continue
        return self._recommended_gateway(dev, ip_addr, prefixlen)

    def _api_net_ifaces(self):
        rc, out, _ = _run(["ip", "-j", "-4", "addr", "show"], timeout=2.5)
        if rc != 0:
            return self._send_json(200, {"ifaces": []})
        try:
            items = json.loads(out)
        except Exception:
            return self._send_json(200, {"ifaces": []})

        ifaces = []
        for it in items:
            name = it.get("ifname")
            if not name:
                continue
            # Exclude non-selectable interfaces for ingress/egress UI.
            # - docker*, amnN: docker bridge / amnezia interfaces
            # - lo: loopback
            # - awg-uplink: tunnel itself
            if (
                name == "lo"
                or name in (self._tunnel_ifname("tunnel1"), self._tunnel_ifname("tunnel2"))
                or name.startswith("docker")
                or (name.startswith("amn") and name[3:].isdigit())
            ):
                continue
            addrs = []
            addrs_info = []
            for a in it.get("addr_info", []) or []:
                if a.get("family") == "inet" and a.get("local"):
                    addrs.append(a["local"])
                    pfx = a.get("prefixlen")
                    try:
                        pfx_int = int(pfx) if pfx is not None else None
                    except Exception:
                        pfx_int = None
                    addrs_info.append(
                        {
                            "ip": a["local"],
                            "prefixlen": pfx_int,
                            "cidr": f'{a["local"]}/{pfx_int}' if pfx_int is not None else "",
                            "suggested_gw": self._recommended_gateway(name, a["local"], pfx_int),
                        }
                    )
            ifaces.append({"name": name, "ipv4": addrs, "ipv4_info": addrs_info})
        return self._send_json(200, {"ifaces": ifaces})

    def _api_status_awg(self, tunnel_id: str = "tunnel1"):
        if tunnel_id not in ("tunnel1", "tunnel2"):
            tunnel_id = "tunnel1"
        ifname = self._tunnel_ifname(tunnel_id)
        conf_path = Path(f"/etc/amnezia/amneziawg/{ifname}.conf")
        rc, out, _ = _run(["ip", "-j", "link", "show", "dev", ifname], timeout=2.0)
        cfg = self._load_tunnels_config()
        active = self._active_tunnel_id()
        base = {
            "tunnel_id": tunnel_id,
            "ifname": ifname,
            "active": active,
            "is_active": tunnel_id == active,
            "enabled": bool(cfg.get(tunnel_id, {}).get("enabled")),
        }
        if rc != 0:
            return self._send_json(200, {**base, "exists": False, "configured": conf_path.exists()})
        try:
            items = json.loads(out)
        except Exception:
            items = []
        if not items:
            return self._send_json(200, {**base, "exists": False, "configured": conf_path.exists()})
        it = items[0]
        flags = it.get("flags", []) or []
        state = "UP" if "UP" in flags else "DOWN"
        return self._send_json(
            200,
            {
                **base,
                "exists": True,
                "configured": conf_path.exists(),
                "state": state,
                "operstate": it.get("operstate"),
                "flags": flags,
            },
        )

    def _api_tunnels_config(self):
        return self._send_json(200, self._tunnel_status_payload())

    def _op_tunnels_save(self, body: dict) -> dict:
        cfg = self._load_tunnels_config()
        policy_before = self._tunnel_ui_policy(cfg)
        enabled_before = {tid: bool(cfg.get(tid, {}).get("enabled")) for tid in ("tunnel1", "tunnel2")}
        for tid in ("tunnel1", "tunnel2"):
            b = body.get(tid) if isinstance(body.get(tid), dict) else {}
            pol = policy_before.get(tid, {})
            if pol.get("toggle_locked"):
                cfg[tid]["enabled"] = bool(pol.get("enabled"))
            elif "enabled" in b:
                cfg[tid]["enabled"] = bool(b.get("enabled"))
            if "label" in b:
                cfg[tid]["label"] = str(b.get("label") or cfg[tid]["label"]).strip()
        h = body.get("health") if isinstance(body.get("health"), dict) else {}
        if h:
            ch = cfg.setdefault("health", {})
            targets = h.get("targets")
            if targets is not None:
                if isinstance(targets, list):
                    ch["targets"] = [str(x).strip() for x in targets if str(x).strip()]
                else:
                    ch["targets"] = [x.strip() for x in re.split(r"[\s,;]+", str(targets)) if x.strip()]
            for key in ("interval_sec", "fail_count", "recover_count", "ping_timeout_sec"):
                if key not in h:
                    continue
                try:
                    if key == "interval_sec":
                        ch[key] = max(5, int(h[key]))
                    else:
                        ch[key] = max(1, int(h[key]))
                except (TypeError, ValueError):
                    pass
        enabled_after = {tid: bool(cfg.get(tid, {}).get("enabled")) for tid in ("tunnel1", "tunnel2")}
        enabled_changed = enabled_before != enabled_after
        self._store_tunnels_config(cfg)
        iface = self._load_iface_config()
        route_mode = str(iface.get("route_mode", "")).strip().lower()
        need_iface_restart = False
        if enabled_changed:
            if route_mode == "tunnel":
                need_iface_restart = True
            elif route_mode == "georouting":
                geo = iface.get("geo") if isinstance(iface.get("geo"), dict) else self._load_geo_config()
                # target=egress: базовый default в туннель — нужен apply ifaces
                need_iface_restart = str(geo.get("target", "tunnel") or "tunnel").strip().lower() == "egress"
            else:
                need_iface_restart = True
        self._apply_tunnels_runtime(restart_routing=need_iface_restart)
        if route_mode == "georouting" and (enabled_changed or h):
            try:
                self._apply_geo_ip_runtime(iface, run_refresh_now=True)
                self._apply_geo_domain_runtime(iface, run_refresh_now=True)
            except Exception:
                pass
        return {"ok": True, "config": self._tunnel_status_payload()}

    def _op_tunnel_delete(self, body: dict) -> dict:
        tunnel_id = self._tunnel_id_from_body(body)
        cfg = self._load_tunnels_config()
        policy = self._tunnel_ui_policy(cfg)
        pol = policy.get(tunnel_id, {})
        if pol.get("delete_locked"):
            raise RuntimeError(pol.get("delete_lock_reason") or "cannot delete tunnel config")

        ifname = self._tunnel_ifname(tunnel_id)
        conf_path = Path(f"/etc/amnezia/amneziawg/{ifname}.conf")
        was_enabled = bool(cfg.get(tunnel_id, {}).get("enabled"))

        unit = f"awg-quick@{ifname}.service"
        _run(["systemctl", "stop", unit], timeout=12.0)
        _run(["systemctl", "disable", unit], timeout=5.0)
        if conf_path.exists():
            conf_path.unlink()

        cfg[tunnel_id]["enabled"] = False
        if str(cfg.get("active") or "tunnel1") == tunnel_id:
            other = "tunnel2" if tunnel_id == "tunnel1" else "tunnel1"
            if cfg.get(other, {}).get("enabled"):
                cfg["active"] = other
        self._store_tunnels_config(cfg)

        iface = self._load_iface_config()
        route_mode = str(iface.get("route_mode", "")).strip().lower()
        need_iface_restart = False
        if was_enabled:
            if route_mode == "tunnel":
                need_iface_restart = True
            elif route_mode == "georouting":
                geo = iface.get("geo") if isinstance(iface.get("geo"), dict) else self._load_geo_config()
                need_iface_restart = str(geo.get("target", "tunnel") or "tunnel").strip().lower() == "egress"
            else:
                need_iface_restart = True
        self._apply_tunnels_runtime(restart_routing=need_iface_restart)
        if route_mode == "georouting":
            try:
                self._apply_geo_ip_runtime(iface, run_refresh_now=True)
                self._apply_geo_domain_runtime(iface, run_refresh_now=True)
            except Exception:
                pass
        return {"ok": True, "tunnel_id": tunnel_id, "config": self._tunnel_status_payload()}

    def _tunnel_id_from_body(self, body: dict) -> str:
        tid = str(body.get("tunnel_id", "tunnel1") or "tunnel1").strip()
        return tid if tid in ("tunnel1", "tunnel2") else "tunnel1"

    def _app_root_dir(self) -> Path:
        return Path(__file__).resolve().parent.parent

    def _webui_update_json(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "update.json")

    def _load_update_settings(self) -> dict:
        raw = _read_text(self._webui_update_json(), "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _save_update_settings(self, data: dict) -> None:
        _mkdir(self._webui_cfg_dir())
        payload = dict(data) if isinstance(data, dict) else {}
        _write_text(self._webui_update_json(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def _update_channel_from_env(self) -> str:
        br = (os.environ.get("AWG_UI_UPDATE_BRANCH") or "main").strip().lower() or "main"
        if br in ("dev", "develop"):
            return "dev"
        return "main"

    def _saved_update_channel(self) -> str:
        data = self._load_update_settings()
        ch = str(data.get("channel") or "").strip().lower()
        if ch in _UPDATE_CHANNEL_CHOICES:
            return ch
        return self._update_channel_from_env()

    def _resolve_update_git_branch(self, channel: str) -> str:
        return "dev" if channel == "dev" else "main"

    def _update_repo_and_branch(self) -> tuple[str, str]:
        repo = (os.environ.get("AWG_UI_UPDATE_REPO") or "antspopov/awg-uplink").strip()
        if "/" not in repo:
            repo = "antspopov/awg-uplink"
        channel = self._saved_update_channel()
        return repo, self._resolve_update_git_branch(channel)

    def _update_last_error(self) -> str:
        data = self._load_update_settings()
        return str(data.get("last_error") or "").strip()

    def _set_update_last_error(self, error: str) -> None:
        with _UPDATE_SETTINGS_LOCK:
            data = self._load_update_settings()
            data["channel"] = self._saved_update_channel()
            err = str(error or "").strip()
            if err:
                data["last_error"] = err[-8000:]
                data["last_error_at"] = int(time.time())
            else:
                data.pop("last_error", None)
                data.pop("last_error_at", None)
            self._save_update_settings(data)

    def _api_update_save_branch(self, body: dict):
        channel = str((body or {}).get("branch") or "").strip().lower()
        if channel not in _UPDATE_CHANNEL_CHOICES:
            return self._send_text(400, "branch must be main or dev")
        with _UPDATE_SETTINGS_LOCK:
            data = self._load_update_settings()
            data["channel"] = channel
            self._save_update_settings(data)
        with _UPDATE_CHECK_LOCK:
            _UPDATE_CHECK_CACHE.clear()
        repo, git_branch = self._update_repo_and_branch()
        return self._send_json(
            200,
            {
                "ok": True,
                "update_channel": channel,
                "update_branch": git_branch,
                "update_repo": repo,
            },
        )

    def _update_checks_enabled(self) -> bool:
        return _env_bool("AWG_UI_UPDATE_CHECK", True)

    def _read_local_version(self) -> str:
        return _read_installed_app_version()

    def _fetch_update_release_notes(self, repo: str, branch: str, current: str, latest: str) -> dict:
        """CHANGELOG.md + коммиты GitHub (compare по тегу или последние на ветке)."""
        out: dict = {"update_changelog": "", "update_commits": []}
        if not latest:
            return out
        cl_url = f"https://raw.githubusercontent.com/{repo}/{branch}/CHANGELOG.md"
        try:
            cl_text = _http_get_text(cl_url, timeout=12.0)
            out["update_changelog"] = _parse_changelog_range(cl_text, current, latest)
        except Exception:
            pass
        commits: list[dict] = []
        br_q = urllib.parse.quote(branch, safe="")
        for tag_from in (f"v{current}", current):
            if not tag_from or not current:
                break
            cmp_url = f"https://api.github.com/repos/{repo}/compare/{urllib.parse.quote(tag_from, safe='')}...{br_q}"
            try:
                data = _http_get_json(cmp_url, timeout=15.0)
                if isinstance(data, dict) and data.get("status") not in ("diverged", "identical"):
                    for item in (data.get("commits") or [])[:80]:
                        if not isinstance(item, dict):
                            continue
                        c = item.get("commit") if isinstance(item.get("commit"), dict) else {}
                        msg = str(c.get("message", "") or "").strip()
                        sha = str(item.get("sha", "") or "")[:7]
                        if msg and sha:
                            commits.append({"sha": sha, "message": msg.split("\n", 1)[0].strip()})
                    if commits:
                        break
            except Exception:
                continue
        if not commits:
            list_url = f"https://api.github.com/repos/{repo}/commits?sha={br_q}&per_page=20"
            try:
                data = _http_get_json(list_url, timeout=15.0)
                if isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        c = item.get("commit") if isinstance(item.get("commit"), dict) else {}
                        msg = str(c.get("message", "") or "").strip()
                        sha = str(item.get("sha", "") or "")[:7]
                        if msg and sha:
                            commits.append({"sha": sha, "message": msg.split("\n", 1)[0].strip()})
            except Exception:
                pass
        out["update_commits"] = commits
        return out

    def _compute_update_info_uncached(self) -> dict:
        repo, branch = self._update_repo_and_branch()
        channel = self._saved_update_channel()
        out: dict = {
            "update_check_enabled": self._update_checks_enabled(),
            "update_repo": repo,
            "update_channel": channel,
            "update_branch": branch,
            "update_branch_choices": list(_UPDATE_CHANNEL_CHOICES),
            "update_current_version": self._read_local_version(),
            "update_latest_version": "",
            "update_available": False,
            "update_check_error": "",
            "update_last_error": self._update_last_error(),
            "update_can_apply": os.geteuid() == 0 and Path("/usr/local/sbin/awg-webui-self-update.sh").is_file(),
            "update_apply_blocked_reason": "",
        }
        if not out["update_check_enabled"]:
            out["update_apply_blocked_reason"] = "Проверка обновлений отключена (AWG_UI_UPDATE_CHECK)."
            return out
        if os.geteuid() != 0:
            out["update_apply_blocked_reason"] = "Сервис не запущен от root — обновление из панели недоступно."
        elif not Path("/usr/local/sbin/awg-webui-self-update.sh").is_file():
            out["update_apply_blocked_reason"] = "Не установлен awg-webui-self-update.sh (нужен bootstrap)."
        try:
            remote = _fetch_remote_version(repo, branch)
            out["update_latest_version"] = remote
            cur = out["update_current_version"]
            if not remote:
                out["update_check_error"] = f"Не удалось прочитать VERSION ветки {branch}."
            elif _semver_gt(remote, cur):
                out["update_available"] = True
                try:
                    notes = self._fetch_update_release_notes(repo, branch, cur, remote)
                    out.update(notes)
                except Exception as ex:
                    out["update_notes_error"] = str(ex)[:300]
        except Exception as ex:
            out["update_check_error"] = str(ex)[:500]
        return out

    def _compute_update_info(self, use_cache: bool = True) -> dict:
        repo, branch = self._update_repo_and_branch()
        key = f"{repo.strip().lower()}:{branch.strip().lower()}"
        now = time.monotonic()
        with _UPDATE_CHECK_LOCK:
            if use_cache:
                ent = _UPDATE_CHECK_CACHE.get(key)
                if isinstance(ent, tuple) and len(ent) == 2:
                    ts, data = ent
                    if now - ts < _UPDATE_CHECK_TTL_SEC and isinstance(data, dict):
                        return dict(data)
        data = self._compute_update_info_uncached()
        with _UPDATE_CHECK_LOCK:
            _UPDATE_CHECK_CACHE[key] = (now, dict(data))
        return data

    def _async_op_name_running(self, name: str) -> bool:
        with _ASYNC_OPS_LOCK:
            for st in _ASYNC_OPS.values():
                if st.get("name") == name and st.get("running") is True:
                    return True
        return False

    def _op_webui_self_update(self, body: dict) -> dict:
        if os.geteuid() != 0:
            raise RuntimeError("Требуется запуск webui от root.")
        script = "/usr/local/sbin/awg-webui-self-update.sh"
        if not Path(script).is_file():
            raise RuntimeError("Отсутствует /usr/local/sbin/awg-webui-self-update.sh")
        info = self._compute_update_info(use_cache=False)
        if not info.get("update_check_enabled", True):
            raise RuntimeError("Проверка обновлений отключена.")
        if not info.get("update_available"):
            raise RuntimeError("Нет доступной новой версии.")
        repo = str(info.get("update_repo") or "antspopov/awg-uplink")
        branch = str(info.get("update_branch") or "main")
        env = os.environ.copy()
        env.setdefault("DEBIAN_FRONTEND", "noninteractive")
        env["AWG_UPLINK_REPO"] = repo
        env["AWG_UPLINK_UPDATE_BRANCH"] = branch
        latest_parsed = _parse_dev_version(str(info.get("update_latest_version") or ""))
        if latest_parsed and latest_parsed[1]:
            env["AWG_UPLINK_COMMIT"] = latest_parsed[1]
        p = subprocess.run(
            ["/bin/bash", script, repo, branch],
            capture_output=True,
            text=True,
            timeout=3600,
            env=env,
        )
        if p.returncode != 0:
            captured = ((p.stderr or "") + "\n" + (p.stdout or "")).strip()
            log_path = os.environ.get("AWG_WEBUI_UPDATE_LOG") or "/var/lib/awg-uplink-webui/self-update.log"
            log_tail = _read_text(log_path, "").strip()[-8000:]
            tail = captured or log_tail
            err = (tail or f"self-update exit {p.returncode}")[-8000:]
            self._set_update_last_error(err)
            raise RuntimeError(err)
        self._set_update_last_error("")
        with _UPDATE_CHECK_LOCK:
            _UPDATE_CHECK_CACHE.clear()
        latest = str(info.get("update_latest_version") or "").strip()
        stamped = self._read_local_version()
        latest_dev = _parse_dev_version(latest)
        stamped_dev = _parse_dev_version(stamped)
        if latest_dev and not latest_dev[1]:
            if stamped_dev and stamped_dev[1]:
                latest = stamped
            else:
                commit = _commit_sha(_read_text(str(_dev_commit_sidecar_path()), ""))
                if not commit:
                    commit = _fetch_branch_commit(repo, branch)
                if commit:
                    latest = _format_dev_version(latest, commit)
        if latest:
            try:
                ver_path = Path(__file__).resolve().parent.parent / "VERSION"
                _write_text(str(ver_path), latest + "\n")
            except Exception:
                pass
        _restore_dev_version_commit()
        nv = self._read_local_version()
        return {"ok": True, "repo": repo, "branch": branch, "installed_version": nv}

    def _api_metrics_system(self):
        # CPU snapshot from /proc/stat
        stat = _read_text("/proc/stat", "")
        cpu_total = 0
        cpu_idle = 0
        if stat:
            for line in stat.splitlines():
                if line.startswith("cpu "):
                    parts = line.split()
                    nums = [int(x) for x in parts[1:]]
                    cpu_total = sum(nums)
                    idle = nums[3] if len(nums) > 3 else 0
                    iowait = nums[4] if len(nums) > 4 else 0
                    cpu_idle = idle + iowait
                    break

        # Memory from /proc/meminfo
        mem = _read_text("/proc/meminfo", "")
        mem_total_kb = 0
        mem_avail_kb = 0
        if mem:
            for line in mem.splitlines():
                if line.startswith("MemTotal:"):
                    mem_total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_avail_kb = int(line.split()[1])

        # Net bytes from /proc/net/dev
        net = _read_text("/proc/net/dev", "")
        rx_total = 0
        tx_total = 0
        if net:
            for line in net.splitlines()[2:]:
                if ":" not in line:
                    continue
                iface, data = line.split(":", 1)
                iface = iface.strip()
                # Skip loopback and docker-like virtual links in monitoring totals
                if iface == "lo" or iface.startswith("docker") or iface.startswith("veth"):
                    continue
                vals = data.split()
                if len(vals) >= 16:
                    rx_total += int(vals[0])
                    tx_total += int(vals[8])

        # Load avg and uptime
        load_raw = _read_text("/proc/loadavg", "").strip().split()
        load1 = float(load_raw[0]) if len(load_raw) > 0 else 0.0
        load5 = float(load_raw[1]) if len(load_raw) > 1 else 0.0
        load15 = float(load_raw[2]) if len(load_raw) > 2 else 0.0

        uptime_raw = _read_text("/proc/uptime", "").strip().split()
        uptime_sec = int(float(uptime_raw[0])) if len(uptime_raw) > 0 else 0

        stack = self._amnezia_vpn_stack_present()
        upd = self._compute_update_info()
        payload = {
            "ts": int(time.time()),
            "cpu_total": cpu_total,
            "cpu_idle": cpu_idle,
            "cpu_count": os.cpu_count() or 0,
            "mem_total_kb": mem_total_kb,
            "mem_avail_kb": mem_avail_kb,
            "net_rx_bytes": rx_total,
            "net_tx_bytes": tx_total,
            "load1": load1,
            "load5": load5,
            "load15": load15,
            "uptime_sec": uptime_sec,
            # Web UI: баннер установки Amnezia, если нет Docker/демона или нет типичного стека контейнеров Amnezia
            "amnezia_setup_banner": not stack,
            # Синхронизация тоггла файрвола между вкладками / устройствами (poll /api/metrics/system).
            "iface_firewall_enabled": self._runtime_iface_firewall_enabled(),
        }
        for k, v in upd.items():
            payload[k] = v
        return self._send_json(200, payload)

    def _mtproto_config_path(self) -> str:
        return os.environ.get("AWG_MTPROTO_CONFIG", "/opt/mtproto-proxy/config.toml")

    def _mtproto_service_name(self) -> str:
        return os.environ.get("AWG_MTPROTO_SERVICE", "mtproto-proxy")

    def _mtproto_prefs_path(self) -> str:
        return str(Path(self._webui_cfg_dir()) / "mtproto.json")

    def _load_mtproto_prefs(self) -> dict:
        raw = _read_text(self._mtproto_prefs_path(), "")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _store_mtproto_prefs(self, prefs: dict):
        cur = self._load_mtproto_prefs()
        if isinstance(prefs, dict):
            cur.update(prefs)
        om = str(cur.get("outbound_mode", "")).strip().lower()
        if om not in ("direct", "egress", "tunnel"):
            cur.pop("outbound_mode", None)
        else:
            cur["outbound_mode"] = om
        cur.pop("upstream_target", None)
        _mkdir(self._webui_cfg_dir())
        _write_text(self._mtproto_prefs_path(), json.dumps(cur, ensure_ascii=False, indent=2) + "\n")

    def _tunnel_iface_for_mtproto(self) -> str:
        return self._active_tunnel_ifname()

    def _load_iface_env_values(self) -> dict[str, str]:
        out: dict[str, str] = {}
        raw = _read_text(self._webui_iface_env(), "")
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
        return out

    def _runtime_iface_firewall_enabled(self) -> bool:
        """AWG_FW_ENABLED из interfaces.env — совпадает с тем, что применяет awg-uplink-firewall."""
        raw = (self._load_iface_env_values().get("AWG_FW_ENABLED") or "1").strip().lower()
        return raw not in ("0", "false", "no", "off", "")

    def _detect_tunnel_middle_nat_ip(self) -> str:
        if not self._tunnel_iface_up():
            return ""
        if not shutil.which("curl"):
            return ""
        probes = [
            "https://api.ipify.org",
            "https://ifconfig.me/ip",
        ]
        for url in probes:
            rc, out, _ = _run(
                [
                    "curl",
                    "-4",
                    "--interface",
                    self._active_tunnel_ifname(),
                    "--connect-timeout",
                    "2",
                    "--max-time",
                    "5",
                    "-fsSL",
                    url,
                ],
                timeout=6.0,
            )
            if rc != 0:
                continue
            ip = (out or "").strip()
            if _ipv4_literal_ok(ip):
                return ip
        return ""

    def _derive_middle_proxy_nat_ip(self, iface: dict, mode: str) -> str:
        mode_norm = str(mode or "").strip().lower()
        egress_ip = str(iface.get("egress_ip", "")).strip()
        if mode_norm == "egress":
            return egress_ip
        if mode_norm == "tunnel":
            return self._detect_tunnel_middle_nat_ip()
        # direct: follow current default-route mode from interfaces.env (ROUTE_MODE).
        env_map = self._load_iface_env_values()
        route_mode = str(env_map.get("ROUTE_MODE", "")).strip().lower()
        if route_mode == "tunnel":
            return self._detect_tunnel_middle_nat_ip()
        return egress_ip

    def _amnezia_install_status(self) -> dict:
        with _AMNEZIA_INSTALL_LOCK:
            return dict(_AMNEZIA_INSTALL_STATE)

    def _set_amnezia_install_status(self, **updates):
        with _AMNEZIA_INSTALL_LOCK:
            _AMNEZIA_INSTALL_STATE.update(updates)

    def _enrich_amnezia_client_routes(self, payload: dict) -> dict:
        mod = _load_client_routes_module()
        if mod and isinstance(payload, dict):
            try:
                mod.sync_addresses_from_status(payload)
                mod.enrich_users_with_routes(payload)
            except Exception:
                pass
        return payload

    def _apply_amnezia_user_route_runtime(self) -> None:
        cfg = self._load_iface_config()
        if isinstance(cfg, dict):
            self._apply_iface_routing(cfg)

    def _api_amnezia_state(self):
        rc, payload = _run_amnezia_clients(["status"], timeout=40.0)
        payload["install"] = self._amnezia_install_status()
        if rc != 0 and not payload.get("error"):
            payload["ok"] = False
            payload["error"] = "Не удалось прочитать пользователей AmneziaVPN."
        self._enrich_amnezia_client_routes(payload)
        return self._send_json(200 if rc == 0 else 500, payload)

    def _run_amnezia_install_worker(self):
        script = _amnezia_install_script()
        self._set_amnezia_install_status(running=True, started_at=int(time.time()), finished_at=0, ok=None, error="", log="")
        try:
            if not Path(script).is_file():
                raise RuntimeError("Скрипт установки AmneziaVPN не найден.")
            rc, out, err = _run(["bash", script], timeout=900.0)
            log_text = ((out or "") + ("\n" + err if err else "")).strip()
            # Install logs must not include private keys; the script never prints them.
            if rc == 0:
                try:
                    # Fresh containers do not masquerade 10.8.1.0/24. The host path
                    # has to be applied as soon as the VPN container exists.
                    self._apply_iface_routing()
                except Exception as ex:
                    rc = 1
                    err = f"AmneziaVPN установлен, но маршрут клиентов не применился: {ex}"
            self._set_amnezia_install_status(
                running=False,
                finished_at=int(time.time()),
                ok=(rc == 0),
                error="" if rc == 0 else (err or out or "установка AmneziaVPN не удалась").strip()[:500],
                log=log_text[-4000:],
            )
        except Exception as ex:
            self._set_amnezia_install_status(
                running=False,
                finished_at=int(time.time()),
                ok=False,
                error=str(ex)[:500],
            )

    def _mtproto_install_status(self) -> dict:
        with _MTPROTO_INSTALL_LOCK:
            st = dict(_MTPROTO_INSTALL_STATE)
            st["warnings"] = list(st.get("warnings") or [])
            return st

    def _set_mtproto_install_status(self, **updates):
        with _MTPROTO_INSTALL_LOCK:
            _MTPROTO_INSTALL_STATE.update(updates)
            snapshot = dict(_MTPROTO_INSTALL_STATE)
            snapshot["warnings"] = list(snapshot.get("warnings") or [])
        _persist_mtproto_install_status(snapshot)

    def _start_async_op(self, name: str, worker):
        task_id = secrets.token_hex(12)
        with _ASYNC_OPS_LOCK:
            _ASYNC_OPS[task_id] = {
                "task_id": task_id,
                "name": name,
                "running": True,
                "ok": None,
                "error": "",
                "result": None,
                "started_at": int(time.time()),
                "finished_at": 0,
            }

        def _runner():
            try:
                result = worker()
                with _ASYNC_OPS_LOCK:
                    st = _ASYNC_OPS.get(task_id, {})
                    st.update(
                        {
                            "running": False,
                            "ok": True,
                            "result": result,
                            "finished_at": int(time.time()),
                        }
                    )
                    _ASYNC_OPS[task_id] = st
            except Exception as ex:
                with _ASYNC_OPS_LOCK:
                    st = _ASYNC_OPS.get(task_id, {})
                    st.update(
                        {
                            "running": False,
                            "ok": False,
                            "error": str(ex),
                            "finished_at": int(time.time()),
                        }
                    )
                    _ASYNC_OPS[task_id] = st

        threading.Thread(target=_runner, daemon=True).start()
        return task_id

    def _get_async_op(self, task_id: str) -> dict | None:
        with _ASYNC_OPS_LOCK:
            st = _ASYNC_OPS.get(task_id)
            return dict(st) if isinstance(st, dict) else None

    def _tcp_port_listening(self, port: int) -> bool:
        return int(port) in fwsvc.listening_tcp_ports()

    def _wait_tcp_port(self, port: int, timeout: float = 12.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._tcp_port_listening(port):
                return True
            time.sleep(0.3)
        return self._tcp_port_listening(port)

    def _apply_panel_listen(self, port: int, keep_port: int | None = None) -> None:
        access = _load_access_config()
        domain = _access_domain_value(access)
        self._apply_access_tls_on_port(domain, port, keep_port)
        if not self._wait_tcp_port(port):
            raise RuntimeError(f"панель не начала слушать порт {port}")

    def _apply_access_tls_on_port(self, domain: str, port: int, keep_port: int | None = None) -> dict:
        script = "/usr/local/sbin/awg-webui-tls-apply.sh"
        if not Path(script).is_file():
            alt = Path(__file__).resolve().parent.parent / "lib" / "awg-webui-tls-apply.sh"
            script = str(alt) if alt.is_file() else script
        if not Path(script).is_file():
            raise RuntimeError("скрипт выпуска сертификата не найден")
        if domain:
            mode = "letsencrypt"
            tls_domain = domain
        else:
            mode = "self-signed"
            tls_domain = "wb.ru"
        cmd = [
            "bash",
            script,
            "--domain",
            tls_domain,
            "--mode",
            mode,
            "--mask-port",
            str(int(port)),
            "--ntfy-port",
            str(self._ntfy_port()),
        ]
        if keep_port and int(keep_port) != int(port):
            cmd.extend(["--keep-port", str(int(keep_port))])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180.0)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "не удалось применить порт панели").strip())
        return {"ok": True}

    def _write_ssh_port(self, ports: list[int]) -> None:
        uniq = []
        for port in ports:
            n = int(port)
            if n not in uniq:
                uniq.append(n)
        if not uniq:
            raise RuntimeError("порт SSH не задан")
        sshd_dir = Path("/etc/ssh/sshd_config.d")
        sshd_dir.mkdir(parents=True, exist_ok=True)
        sshd_path = sshd_dir / "99-awg-uplink-ssh-port.conf"
        sshd_path.write_text("".join(f"Port {n}\n" for n in uniq), encoding="utf-8")
        sock_dir = Path("/etc/systemd/system/ssh.socket.d")
        sock_dir.mkdir(parents=True, exist_ok=True)
        lines = ["[Socket]\n", "ListenStream=\n"]
        for n in uniq:
            lines.append(f"ListenStream=0.0.0.0:{n}\n")
            lines.append(f"ListenStream=[::]:{n}\n")
        (sock_dir / "awg-uplink-ssh-port.conf").write_text("".join(lines), encoding="utf-8")
        _run(["systemctl", "daemon-reload"], timeout=10.0)
        rc, out, err = _run(["systemctl", "restart", "ssh.socket"], timeout=20.0)
        if rc != 0:
            _run(["systemctl", "restart", "ssh"], timeout=20.0)
            _run(["systemctl", "restart", "sshd"], timeout=20.0)

    def _apply_ssh_port(self, new_port: int) -> None:
        old_port = fwsvc.ssh_port()
        new_port = int(new_port)
        if new_port == old_port:
            return
        if new_port in {80, 443, self._panel_port(), self._ntfy_port(), self._mask_port()}:
            raise RuntimeError("порт SSH совпадает с другой службой")
        self._write_ssh_port([old_port, new_port])
        if not self._wait_tcp_port(new_port):
            self._write_ssh_port([old_port])
            raise RuntimeError(f"SSH не начал слушать порт {new_port}")
        self._write_ssh_port([new_port])
        if not self._wait_tcp_port(new_port):
            raise RuntimeError(f"SSH не остался на порту {new_port}")

    def _apply_ntfy_port(self, new_port: int) -> None:
        old = self._ntfy_port()
        if int(new_port) == old:
            return
        self._set_webui_env_key("AWG_UI_NTFY_PORT", str(int(new_port)))
        os.environ["AWG_UI_NTFY_PORT"] = str(int(new_port))
        access = _load_access_config()
        self._apply_access_tls(_access_domain_value(access))
        if not self._wait_tcp_port(int(new_port)):
            self._set_webui_env_key("AWG_UI_NTFY_PORT", str(old))
            raise RuntimeError(f"уведомления не начали слушать порт {new_port}")
        self._ensure_ntfy_public_url_synced()

    def _apply_panel_port_change(self, new_port: int) -> tuple[int, int]:
        old = self._panel_port()
        new_port = int(new_port)
        if new_port == old:
            return old, new_port
        if not fwsvc.mtproto_installed():
            raise RuntimeError("пока MTProto не установлен, панель остаётся на порту 443")
        self._apply_panel_listen(new_port, keep_port=old)
        self._set_webui_env_key("AWG_UI_MASK_PORT", str(new_port))
        self._set_webui_env_key("AWG_UI_PANEL_PORT", str(new_port))
        os.environ["AWG_UI_MASK_PORT"] = str(new_port)
        os.environ["AWG_UI_PANEL_PORT"] = str(new_port)
        self._apply_panel_listen(new_port)
        cfg_path = self._mtproto_config_path()
        if Path(cfg_path).is_file() and not _mtproto_web_is_on(_read_text(cfg_path, "")):
            text = _upsert_mtproto_censorship_cfg(_read_text(cfg_path, ""), "", new_port)
            self._write_mtproto_cfg(cfg_path, text)
            _run(["systemctl", "restart", self._mtproto_service_name()], timeout=30.0)
        return old, new_port

    def _apply_mtproto_port_change(self, new_port: int) -> None:
        if not fwsvc.mtproto_installed():
            return
        old = fwsvc.mtproto_public_port()
        new_port = int(new_port)
        if new_port == old:
            return
        cfg_path = self._mtproto_config_path()
        text = _read_text(cfg_path, "")
        text = _toml_merge_keys_in_section(text, "server", {"port": str(new_port), "public_port": str(new_port)})
        self._write_mtproto_cfg(cfg_path, text)
        rc, out, err, _action = _reload_or_restart_service(
            self._mtproto_service_name(),
            reload_timeout=8.0,
            restart_timeout=20.0,
            force_restart=True,
        )
        if rc != 0 or not self._wait_tcp_port(new_port):
            raise RuntimeError((err or out or f"MTProto не начал слушать порт {new_port}").strip())

    def _requested_service_port(self, fw_body, service_id: str, current: int) -> int:
        if not isinstance(fw_body, dict):
            return current
        ports = fw_body.get("ports") if isinstance(fw_body.get("ports"), dict) else {}
        raw = ports.get(service_id, current)
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise RuntimeError(f"некорректный порт службы {service_id}")
        if not (1 <= n <= 65535):
            raise RuntimeError(f"некорректный порт службы {service_id}")
        return n

    def _apply_firewall_service_ports(self, fw_body) -> dict:
        old_panel = self._panel_port()
        panel_port = self._requested_service_port(fw_body, "panel", old_panel)
        ntfy_port = self._requested_service_port(fw_body, "notifications", self._ntfy_port())
        ssh_port = self._requested_service_port(fw_body, "ssh", fwsvc.ssh_port())
        mt_port = self._requested_service_port(fw_body, "mtproto", fwsvc.mtproto_public_port())
        chosen = [80, panel_port, ntfy_port, ssh_port]
        if fwsvc.mtproto_installed():
            chosen.append(mt_port)
        if len(chosen) != len(set(chosen)):
            raise RuntimeError("две службы не могут получить один порт")
        customs = []
        if isinstance(fw_body, dict) and isinstance(fw_body.get("custom_services"), list):
            try:
                customs = fwsvc.validate_custom_services(fw_body.get("custom_services"))
            except ValueError as ex:
                raise RuntimeError(str(ex)) from ex
        reserved_now = set(chosen)
        if not fwsvc.mtproto_installed():
            reserved_now.add(fwsvc.panel_https_port())
            reserved_now.add(fwsvc.DEFAULT_PANEL_BEFORE_MTPROTO)
        for custom in customs:
            if custom.get("proto") == "tcp" and int(custom["port"]) in reserved_now:
                raise RuntimeError(
                    f"порт {custom['port']}/TCP уже занят встроенной службой"
                )
        self._apply_ssh_port(ssh_port)
        self._apply_ntfy_port(ntfy_port)
        if fwsvc.mtproto_installed():
            self._apply_mtproto_port_change(mt_port)
            self._apply_panel_port_change(panel_port)
        new_panel = self._panel_port()
        return {"old_panel_port": old_panel, "new_panel_port": new_panel}

    def _move_panel_for_mtproto_install(self) -> dict:
        old_port = self._panel_port()
        new_port = self._mask_port()
        if old_port == new_port and fwsvc.mtproto_installed():
            return {"old_panel_port": old_port, "new_panel_port": new_port}
        self._set_mtproto_install_status(
            old_panel_port=old_port,
            new_panel_port=new_port,
            panel_reconnect=old_port != new_port,
        )
        self._set_webui_env_key("AWG_UI_PANEL_PORT", str(new_port))
        os.environ["AWG_UI_PANEL_PORT"] = str(new_port)
        self._apply_panel_listen(new_port, keep_port=old_port)
        self._restart_awg_uplink_firewall()
        self._apply_panel_listen(new_port)
        return {"old_panel_port": old_port, "new_panel_port": new_port}

    def _restore_panel_before_mtproto(self) -> None:
        self._set_webui_env_key("AWG_UI_PANEL_PORT", "")
        os.environ.pop("AWG_UI_PANEL_PORT", None)
        self._apply_panel_listen(fwsvc.DEFAULT_PANEL_BEFORE_MTPROTO)
        self._restart_awg_uplink_firewall()

    def _op_net_routing_save(self, body: dict) -> dict:
        prev = self._load_iface_config()
        cfg = {
            "egress_dev": str(body.get("egress_dev", "")).strip(),
            "egress_ip": str(body.get("egress_ip", "")).strip(),
            "egress_gw": str(body.get("egress_gw", "")).strip(),
            "ingress_dev": str(body.get("ingress_dev", "")).strip(),
            "ingress_ip": str(body.get("ingress_ip", "")).strip(),
            "ingress_gw": str(body.get("ingress_gw", "")).strip(),
            "route_mode": str(body.get("route_mode", "") or "egress").strip().lower(),
            "geo": self._normalize_geo_cfg(body.get("geo", {})),
            "updated_at": int(time.time()),
        }
        seed = dict(cfg)
        if isinstance(prev, dict) and isinstance(prev.get("firewall"), dict):
            seed["firewall"] = prev.get("firewall")
        cfg["firewall"] = self._merge_iface_firewall_save(seed, body.get("firewall"))
        if cfg["route_mode"] not in ("egress", "tunnel", "georouting"):
            cfg["route_mode"] = "egress"
        route_mode_warning = ""
        if cfg.get("route_mode") == "tunnel" and not self._tunnel_iface_up():
            cfg["route_mode"] = "egress"
            route_mode_warning = "awg-uplink is not UP; сохранено и применено в режиме egress (split egress/ingress)."
        ok, err = self._validate_iface_cfg(cfg)
        if not ok:
            raise RuntimeError(err)
        port_change = self._apply_firewall_service_ports(body.get("firewall"))
        cfg["egress_gw"] = self._normalize_gateway(cfg["egress_dev"], cfg["egress_ip"], cfg["egress_gw"])
        cfg["ingress_gw"] = self._normalize_gateway(
            cfg["ingress_dev"] or cfg["egress_dev"], cfg["ingress_ip"], cfg["ingress_gw"]
        )
        self._store_geo_config(cfg.get("geo", {}))
        self._store_iface_config(cfg)
        access = _load_access_config()
        if not str(access.get("public_ip") or "").strip():
            default_ip = _default_access_public_ip(cfg)
            if default_ip:
                access = dict(access)
                access["public_ip"] = default_ip
                access.setdefault("domain", str(access.get("domain") or ""))
                self._store_access_config(access)
        self._write_iface_env(cfg)
        self._apply_iface_routing(cfg)
        self._apply_geo_ip_runtime(cfg, run_refresh_now=bool(body.get("apply_geo_ip_refresh")))
        self._apply_geo_domain_runtime(cfg, run_refresh_now=bool(body.get("apply_geo_ip_refresh")))
        try:
            self._sync_dns_amnezia_if_domain_routing(self._load_iface_config())
        except Exception:
            pass
        runtime = self._routing_runtime_status(cfg)
        if not runtime.get("applied"):
            raise RuntimeError("routing not applied")
        loaded = self._load_iface_config()
        if isinstance(loaded, dict):
            loaded = dict(loaded)
            loaded["geo"] = self._load_geo_config()
            loaded["firewall"] = self._iface_firewall_for_response(loaded)
        else:
            loaded = {}
        resp = {
            "ok": True,
            "config": loaded,
            "runtime": runtime,
            "config_dir": self._webui_cfg_dir(),
        }
        if route_mode_warning:
            resp["warning"] = route_mode_warning
        if _iface_roles_swapped(prev, cfg) and _iface_split_active(cfg):
            reopen_host = self._ingress_reopen_host(cfg)
            reopen_url = self._panel_https_url(reopen_host)
            resp["reopen_required"] = True
            resp["reopen_url"] = reopen_url
            resp["reopen_message"] = (
                "Роли ingress и egress изменены. Эта вкладка больше не является входом. "
                "Откройте панель снова по адресу ingress: " + reopen_url
            )
        if port_change.get("old_panel_port") != port_change.get("new_panel_port"):
            resp["panel_reconnect"] = True
            resp["old_panel_port"] = port_change.get("old_panel_port")
            resp["new_panel_port"] = port_change.get("new_panel_port")
        mt_extra = self._maybe_sync_mtproto_after_iface_change()
        if mt_extra:
            resp["mtproto_sync_warning"] = mt_extra
        try:
            self._ensure_ntfy_public_url_synced()
        except Exception:
            pass
        return resp

    def _op_net_routing_mode(self, body: dict) -> dict:
        mode = str(body.get("route_mode", "")).strip().lower()
        if mode not in ("egress", "tunnel", "georouting"):
            raise RuntimeError("route_mode must be egress|tunnel|georouting")
        if mode == "tunnel" and not self._tunnel_iface_up():
            raise RuntimeError("awg-uplink tunnel is not UP")
        cfg = self._load_iface_config()
        if not cfg:
            raise RuntimeError("interface config is empty")
        cfg["route_mode"] = mode
        cfg["updated_at"] = int(time.time())
        cfg["geo"] = self._load_geo_config()
        self._store_iface_config(cfg)
        self._write_iface_env(cfg)
        self._apply_iface_routing(cfg)
        self._apply_geo_ip_runtime(cfg)
        self._apply_geo_domain_runtime(cfg)
        try:
            self._sync_dns_amnezia_if_domain_routing(self._load_iface_config())
        except Exception:
            pass
        runtime = self._routing_runtime_status(cfg)
        if not runtime.get("applied"):
            raise RuntimeError("routing not applied")
        mt_extra = self._maybe_sync_mtproto_after_iface_change()
        try:
            self._ensure_ntfy_public_url_synced()
        except Exception:
            pass
        out = {"ok": True, "config": cfg, "runtime": runtime}
        if mt_extra:
            out["mtproto_sync_warning"] = mt_extra
        return out

    def _op_dns_save(self, body: dict) -> dict:
        self._install_iface_runtime()
        return self._api_dns_save(body)

    def _refresh_dns_domain_lists(self) -> dict:
        _run(["systemctl", "daemon-reload"], timeout=3.0)
        _run(["systemctl", "enable", "awg-uplink-dns-refresh.timer"], timeout=3.0)
        _run(["systemctl", "start", "awg-uplink-dns-refresh.timer"], timeout=3.0)
        rc, out, err = _run(["systemctl", "start", "awg-uplink-dns-refresh.service"], timeout=180.0)
        if rc != 0:
            msg = (err or out or "awg-uplink-dns-refresh.service failed").strip()
            self._notify_service_start_error("awg-uplink-dns-refresh.service", msg)
            raise RuntimeError(msg)
        return self._dns_config_payload()

    def _op_dns_lists_refresh(self, body: dict) -> dict:
        return self._refresh_dns_domain_lists()

    def _op_geo_lists_refresh(self, body: dict) -> dict:
        cfg = self._load_iface_config()
        if not isinstance(cfg, dict):
            cfg = {}
        else:
            cfg = dict(cfg)
        cfg["geo"] = self._load_geo_config()
        self._apply_geo_ip_runtime(cfg, run_refresh_now=True)
        self._apply_geo_domain_runtime(cfg, run_refresh_now=True)
        loaded = self._load_iface_config()
        if isinstance(loaded, dict):
            loaded = dict(loaded)
            loaded["geo"] = self._load_geo_config()
        else:
            loaded = {"geo": self._load_geo_config()}
        return {"ok": True, "config": loaded}

    def _op_netplan_save(self, body: dict) -> dict:
        cfg_text = str(body.get("config_text", ""))
        if not cfg_text.strip():
            raise RuntimeError("config_text is empty")
        pth = self._netplan_path()
        ok, err = self._validate_netplan_text(pth, cfg_text)
        if not ok:
            raise RuntimeError(f"netplan syntax error:\n{err}")
        _mkdir(str(Path(pth).parent))
        _write_text(pth, cfg_text if cfg_text.endswith("\n") else (cfg_text + "\n"))
        rc, out, err = _run(["netplan", "apply"], timeout=20.0)
        if rc != 0:
            raise RuntimeError((err or out or "netplan apply failed").strip())
        cfg = self._load_iface_config()
        if isinstance(cfg, dict) and cfg:
            cfg["geo"] = self._load_geo_config()
            self._write_iface_env(cfg)
            self._apply_iface_routing(cfg)
            self._apply_geo_ip_runtime(cfg, run_refresh_now=False)
            self._apply_geo_domain_runtime(cfg, run_refresh_now=False)
            try:
                self._sync_dns_amnezia_if_domain_routing(self._load_iface_config())
            except Exception:
                pass
            try:
                self._maybe_sync_mtproto_after_iface_change()
            except Exception:
                pass
        return {"ok": True, "path": pth}

    def _run_mtproto_install_worker(self, action: str):
        installer = "/usr/local/sbin/awg-mtproto-install.sh"
        self._set_mtproto_install_status(phase="install", error="", warnings=[], ok=None)
        moved = None
        try:
            moved = self._move_panel_for_mtproto_install()
            if isinstance(moved, dict):
                self._set_mtproto_install_status(
                    old_panel_port=moved.get("old_panel_port"),
                    new_panel_port=moved.get("new_panel_port"),
                    panel_reconnect=moved.get("old_panel_port") != moved.get("new_panel_port"),
                )
            rc, out, err = _run([installer], timeout=1800.0)
            if rc != 0:
                msg = (err or out or "mtproto install failed").strip()
                try:
                    self._restore_panel_before_mtproto()
                except Exception:
                    pass
                self._set_mtproto_install_status(
                    running=False,
                    finished_at=int(time.time()),
                    ok=False,
                    error=msg,
                    phase="failed",
                    new_panel_port=self._panel_port(),
                    panel_reconnect=True,
                )
                return

            warnings: list[str] = []
            self._set_mtproto_install_status(phase="drs")
            drs_rc, drs_out, drs_err = _run(["mtbuddy", "setup", "drs"], timeout=120.0)
            if drs_rc != 0:
                warnings.append((drs_err or drs_out or "mtbuddy setup drs failed").strip())

            self._set_mtproto_install_status(phase="sync")
            sync = self._sync_mtproto_derived_config(apply_upstream=True)
            if not sync.get("ok"):
                msg = str(sync.get("error", "")).strip() or "mtproto sync failed"
                if not fwsvc.mtproto_installed():
                    try:
                        self._restore_panel_before_mtproto()
                    except Exception:
                        pass
                self._set_mtproto_install_status(
                    running=False,
                    finished_at=int(time.time()),
                    ok=False,
                    error=msg,
                    warnings=warnings,
                    phase="failed",
                    new_panel_port=self._panel_port(),
                    panel_reconnect=True,
                )
                return
            for w in sync.get("warnings") or []:
                if w:
                    warnings.append(str(w))

            cfg_after = _read_text(self._mtproto_config_path(), "")
            if _mtproto_web_is_on(cfg_after):
                try:
                    _patch_mtproto_web_vhost_for_panel(cfg_after)
                except Exception as ex:
                    warnings.append(str(ex).strip() or "не удалось оставить обложку на домене WEB-прокси")

            done = {
                "running": False,
                "finished_at": int(time.time()),
                "ok": True,
                "error": "",
                "warnings": warnings,
                "phase": "done",
            }
            if isinstance(moved, dict):
                done["old_panel_port"] = moved.get("old_panel_port")
                done["new_panel_port"] = moved.get("new_panel_port")
                done["panel_reconnect"] = moved.get("old_panel_port") != moved.get("new_panel_port")
            self._set_mtproto_install_status(**done)
        except Exception as ex:
            try:
                if not fwsvc.mtproto_installed():
                    self._restore_panel_before_mtproto()
            except Exception:
                pass
            self._set_mtproto_install_status(
                running=False,
                finished_at=int(time.time()),
                ok=False,
                error=str(ex),
                phase="failed",
                new_panel_port=self._panel_port(),
                panel_reconnect=True,
            )

    def _sync_mtproto_derived_config(
        self,
        *,
        persist_outbound_mode: str | None = None,
        apply_upstream: bool = True,
        restart_mtproto: bool = True,
        apply_routing: bool = True,
    ) -> dict:
        with _MTPROTO_WEB_LOCK:
            return self._sync_mtproto_derived_config_impl(
                persist_outbound_mode=persist_outbound_mode,
                apply_upstream=apply_upstream,
                restart_mtproto=restart_mtproto,
                apply_routing=apply_routing,
            )

    def _sync_mtproto_derived_config_impl(
        self,
        *,
        persist_outbound_mode: str | None = None,
        apply_upstream: bool = True,
        restart_mtproto: bool = True,
        apply_routing: bool = True,
    ) -> dict:
        cfg_path = self._mtproto_config_path()
        cfg_text = _read_text(cfg_path, "")
        if not cfg_text.strip():
            return {"ok": True, "skipped": True, "reason": "no mtproto config"}
        iface = self._load_iface_config()
        if persist_outbound_mode is not None:
            pm = str(persist_outbound_mode).strip().lower()
            if pm in ("direct", "egress", "tunnel"):
                self._store_mtproto_prefs({"outbound_mode": pm})
        prefs = self._load_mtproto_prefs()
        mode = _effective_mtproto_outbound_mode(prefs, cfg_text, iface)
        try:
            self._write_iface_env(iface, mtproto_outbound_mode=mode)
        except Exception:
            pass
        warnings: list[str] = []
        egress_dev = str(iface.get("egress_dev", "")).strip()
        tunnel_if = self._tunnel_iface_for_mtproto()
        new_text = cfg_text
        if apply_upstream:
            if mode == "egress" and not egress_dev:
                warnings.append(
                    "Через egress: не задан egress_dev в настройках интерфейсов — секция [upstream] не менялась."
                )
            else:
                new_text = _patch_mtproto_upstream_cfg(new_text, mode, egress_dev, tunnel_if)
        parsed_now = _parse_simple_toml(new_text) if new_text.strip() else {}
        censor_now = parsed_now.get("censorship", {}) if isinstance(parsed_now.get("censorship", {}), dict) else {}
        env_domain = _access_domain_value() or _read_webui_env_value("AWG_UI_DOMAIN", "").strip()
        domain_for_mask = env_domain or str(censor_now.get("tls_domain", "") or "").strip()
        # WEB-режим mtbuddy принимает только локальный masking на 8443. Пока он включён,
        # панель на своём порту остаётся сайтом управления и не перехватывает mask_port.
        if _mtproto_web_is_on(new_text):
            mask_port_for_mask = _MTPROTO_WEB_MASK_PORT
        else:
            mask_port_for_mask = self._mask_port()
        new_text = _upsert_mtproto_censorship_cfg(new_text, domain_for_mask, mask_port_for_mask)
        pub = _access_public_ip_value(iface) or _mtproto_public_ip_from_iface(iface)
        mid = self._derive_middle_proxy_nat_ip(iface, mode)
        server_updates: dict[str, str] = {}
        if pub:
            server_updates["public_ip"] = pub
        if mid and _ipv4_literal_ok(mid):
            server_updates["middle_proxy_nat_ip"] = mid
        if server_updates:
            new_text = _toml_merge_keys_in_section(new_text, "server", server_updates)
        try:
            _write_text(cfg_path, new_text)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        _run(["chown", "mtproto:mtproto", cfg_path], timeout=2.0)
        if _mtproto_web_is_on(new_text) and Path("/etc/nginx/sites-available/mtproto-web").is_file():
            try:
                _patch_mtproto_web_vhost_for_panel(new_text)
            except Exception as ex:
                warnings.append(str(ex).strip() or "не удалось оставить обложку на домене WEB-прокси")
        # MTProto policy routing lives in awg-webui-ifaces runtime script/unit.
        # Reinstall+restart the routing runtime to ensure latest project changes are applied.
        if apply_routing:
            try:
                self._apply_iface_routing()
            except Exception as ex:
                return {
                    "ok": False,
                    "mode": mode,
                    "warnings": warnings,
                    "error": str(ex),
                }
        if not restart_mtproto:
            resp: dict = {
                "ok": True,
                "mode": mode,
                "warnings": warnings,
                "service_action": "none",
                "public_ip": pub,
                "middle_proxy_nat_ip": server_updates.get("middle_proxy_nat_ip", ""),
            }
            if mode == "tunnel" and not self._tunnel_iface_up():
                warnings.append("Интерфейс awg-uplink не UP — проверьте VPN.")
            resp["warnings"] = warnings
            return resp
        svc = self._mtproto_service_name()
        force_restart = _mtproto_cfg_requires_full_restart(cfg_text, new_text)
        rc, out, err, action = _reload_or_restart_service(
            svc,
            reload_timeout=8.0,
            restart_timeout=20.0,
            force_restart=force_restart,
        )
        resp = {
            "ok": rc == 0,
            "mode": mode,
            "warnings": warnings,
            "service_action": action,
            "public_ip": pub,
            "middle_proxy_nat_ip": server_updates.get("middle_proxy_nat_ip", ""),
        }
        if rc != 0:
            resp["error"] = (err or out or "restart failed").strip()
        if mode == "tunnel" and not self._tunnel_iface_up():
            warnings.append("Интерфейс awg-uplink не UP — проверьте VPN.")
        resp["warnings"] = warnings
        return resp

    def _maybe_sync_mtproto_after_iface_change(self) -> str:
        """Возвращает предупреждение или пусто."""
        try:
            r = self._sync_mtproto_derived_config()
            if r.get("skipped"):
                return ""
            if not r.get("ok"):
                return str(r.get("error", "")).strip() or "mtproto sync failed"
            ws = r.get("warnings") or []
            return " ".join(str(x) for x in ws if x).strip()
        except Exception as ex:
            return str(ex)

    def _run_mtbuddy(self, args: list[str], timeout: float, *, full: bool = False) -> tuple[int, str]:
        if not shutil.which("mtbuddy"):
            return 127, "mtbuddy не установлен. Сначала установите MTProto."
        env = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "LANG": "C.UTF-8",
            "TERM": "xterm",
        }
        try:
            proc = subprocess.run(
                ["mtbuddy", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return 124, "mtbuddy не ответил вовремя"
        text = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip())
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if full:
            return proc.returncode, "\n".join(lines)
        return proc.returncode, "\n".join(lines[-12:])

    def _mtbuddy_version(self) -> str:
        _rc, ver_text = self._run_mtbuddy(["--version"], 20, full=True)
        match = re.search(r"(\d+\.\d+\.\d+)", ver_text or "")
        return match.group(1) if match else ""

    def _mtbuddy_web_ready(self) -> bool:
        version = self._mtbuddy_version()
        if version and not _semver_gt(_MTPROTO_WEB_MIN_VERSION, version):
            return True
        _rc, text = self._run_mtbuddy(["--help"], 20, full=True)
        return "setup web" in (text or "").lower()

    def _ensure_mtbuddy_web_support(self) -> None:
        _mtproto_web_status_update(phase="check", message="Проверяем версию mtbuddy…")
        if self._mtbuddy_web_ready():
            return
        _mtproto_web_status_update(
            phase="update",
            message="Обновляем mtbuddy. Это может занять несколько минут…",
        )
        rc, out = self._run_mtbuddy(["update"], 150)
        if rc != 0:
            raise RuntimeError(out or "не удалось обновить mtbuddy до версии с WEB-прокси")
        _mtproto_web_status_update(phase="check", message="Обновление mtbuddy готово, продолжаем…")
        if not self._mtbuddy_web_ready():
            raise RuntimeError("после обновления mtbuddy команда setup web недоступна")

    def _write_mtproto_cfg(self, cfg_path: str, text: str) -> None:
        _write_text(cfg_path, text if text.endswith("\n") else text + "\n")
        _run(["chown", "mtproto:mtproto", cfg_path], timeout=2.0)

    def _restore_mtproto_mask_port(self, cfg_path: str) -> None:
        text = _read_text(cfg_path, "")
        if not text.strip():
            return
        port = self._mask_port()
        text = _upsert_toml_section_values(text, "web", {"enabled": "false", "only": "false"})
        text = _upsert_mtproto_censorship_cfg(text, "", port)
        self._write_mtproto_cfg(cfg_path, text)
        _run(["systemctl", "restart", self._mtproto_service_name()], timeout=30.0)

    def _op_mtproto_web_set(self, enabled: bool) -> dict:
        cfg_path = self._mtproto_config_path()
        cfg_text = _read_text(cfg_path, "")
        if not cfg_text.strip():
            raise RuntimeError("MTProto не установлен")
        _mtproto_web_status_update(
            running=True,
            target_enabled=bool(enabled),
            phase="stop" if not enabled else "check",
            message="Выключаем WEB-прокси…" if not enabled else "Включаем WEB-прокси…",
            ok=None,
            error="",
            started_at=int(time.time()),
            finished_at=0,
        )
        try:
            with _MTPROTO_WEB_LOCK:
                result = self._op_mtproto_web_set_locked(enabled, cfg_path, cfg_text)
        except Exception as ex:
            _mtproto_web_status_fail(str(ex))
            raise
        _mtproto_web_status_update(
            running=False,
            phase="",
            message="",
            ok=True,
            error="",
            finished_at=int(time.time()),
        )
        return result

    def _mtproto_web_relay_active(self) -> bool:
        return self._service_is_active("mtproto-web-relay.service") or self._service_is_active(
            "mtproto-web-relay"
        )

    def _op_mtproto_web_set_locked(self, enabled: bool, cfg_path: str, cfg_text: str) -> dict:
        site_enabled = Path("/etc/nginx/sites-enabled/mtproto-web").exists()
        if _mtproto_web_save_is_noop(
            enabled,
            config_on=_mtproto_web_is_on(cfg_text),
            relay_active=self._mtproto_web_relay_active(),
            site_enabled=site_enabled,
        ):
            if enabled:
                _mtproto_web_status_update(phase="panel", message="Проверяем обложку сайта…")
                _patch_mtproto_web_vhost_for_panel(cfg_text)
                domain = _mtproto_web_host(str(_mtproto_web_section(cfg_text).get("domain") or ""))
                return {"ok": True, "enabled": True, "domain": domain, "unchanged": True}
            return {"ok": True, "enabled": False, "unchanged": True}
        if not enabled:
            _mtproto_web_status_update(phase="stop", message="Останавливаем WEB-прокси…")
            rc, out = self._run_mtbuddy(["setup", "web", "--remove"], 120)
            _mtproto_web_status_update(phase="restore", message="Возвращаем обычный порт маскировки…")
            self._restore_mtproto_mask_port(cfg_path)
            if rc != 0 and _mtproto_web_is_on(_read_text(cfg_path, "")):
                raise RuntimeError(out or "не удалось выключить WEB-прокси")
            return {"ok": True, "enabled": False}

        _mtproto_web_status_update(phase="check", message="Проверяем сертификат и домен…")
        available, reason, host = _mtproto_web_availability()
        if not available or not host:
            raise RuntimeError(reason or "WEB-прокси недоступен")
        raw_domain = _mtproto_web_panel_domain()
        cert, key = _mtproto_letsencrypt_pair(raw_domain)
        if not cert or not key:
            raise RuntimeError("Сертификат Let's Encrypt для домена панели не найден.")
        current = str(_mtproto_web_section(cfg_text).get("domain") or "").strip().strip('"')
        current_host = _mtproto_web_host(current)
        if current_host and current_host != host:
            raise RuntimeError(
                f"WEB-прокси уже привязан к {current}. Смена домена обнуляет выданные ссылки. "
                "Сначала выключите WEB-прокси."
            )
        domain = current if current_host == host and current else host
        self._ensure_mtbuddy_web_support()
        _mtproto_web_status_update(phase="prepare", message="Записываем настройки WEB-прокси…")
        staged = _upsert_toml_section_values(
            _read_text(cfg_path, ""),
            "web",
            {
                "enabled": "true",
                "only": "false",
                "domain": f'"{domain}"',
                "mode": '"mask"',
            },
        )
        staged = _upsert_mtproto_censorship_cfg(staged, "", _MTPROTO_WEB_MASK_PORT)
        self._write_mtproto_cfg(cfg_path, staged)
        _mtproto_web_status_update(phase="masking", message="Настраиваем маскировку nginx…")
        rc, out = self._run_mtbuddy(["setup", "masking"], 150)
        masking_site = Path("/etc/nginx/sites-enabled/mtproto-masking")
        if rc != 0 or not masking_site.exists():
            _mtproto_web_status_update(phase="rollback", message="Не получилось. Откатываем изменения…")
            self._run_mtbuddy(["setup", "web", "--remove"], 60)
            try:
                self._restore_mtproto_mask_port(cfg_path)
            except Exception:
                pass
            raise RuntimeError(out or "mtbuddy setup masking не выполнен")
        _mtproto_web_status_update(phase="relay", message="Поднимаем реле WEB-прокси…")
        rc, out = self._run_mtbuddy(
            [
                "setup",
                "web",
                "--domain",
                domain,
                "--mode",
                "mask",
                "--no-only",
                "--cert",
                cert,
                "--key",
                key,
            ],
            180,
        )
        relay_unit = Path("/etc/systemd/system/mtproto-web-relay.service")
        web_site = Path("/etc/nginx/sites-enabled/mtproto-web")
        if (
            rc != 0
            or not relay_unit.is_file()
            or not web_site.exists()
            or not _mtproto_web_is_on(_read_text(cfg_path, ""))
        ):
            _mtproto_web_status_update(phase="rollback", message="Не получилось. Откатываем изменения…")
            self._run_mtbuddy(["setup", "web", "--remove"], 60)
            try:
                self._restore_mtproto_mask_port(cfg_path)
            except Exception:
                pass
            raise RuntimeError(out or "mtbuddy setup web не выполнен")
        if not (
            self._service_is_active("mtproto-web-relay.service")
            or self._service_is_active("mtproto-web-relay")
        ):
            _mtproto_web_status_update(phase="start", message="Запускаем сервис релея…")
            _run(["systemctl", "enable", "--now", "mtproto-web-relay.service"], timeout=30.0)
        _mtproto_web_status_update(phase="panel", message="Оставляем обложку сайта на этом домене…")
        try:
            _patch_mtproto_web_vhost_for_panel(_read_text(cfg_path, ""))
        except Exception:
            _mtproto_web_status_update(phase="rollback", message="Не получилось. Откатываем изменения…")
            self._run_mtbuddy(["setup", "web", "--remove"], 60)
            try:
                self._restore_mtproto_mask_port(cfg_path)
            except Exception:
                pass
            raise
        return {"ok": True, "enabled": True, "domain": domain}

    def _unit_state(self, unit_name: str) -> dict:
        name = str(unit_name or "").strip()
        if not name:
            return {"name": "", "active": "unknown", "enabled": "unknown", "ok": False}
        a_rc, a_out, _ = _run(["systemctl", "is-active", name], timeout=1.5)
        e_rc, e_out, _ = _run(["systemctl", "is-enabled", name], timeout=1.5)
        active = (a_out or "").strip() if a_rc == 0 else "inactive"
        enabled = (e_out or "").strip() if e_rc == 0 else "disabled"
        return {
            "name": name,
            "active": active,
            "enabled": enabled,
            "ok": active == "active" and enabled == "enabled",
        }

    def _api_mtproto_state(self):
        cfg_path = self._mtproto_config_path()
        cfg_text = _read_text(cfg_path, "")
        parsed = _parse_simple_toml(cfg_text) if cfg_text else {}
        users = _extract_access_users(cfg_text) if cfg_text else {}
        disabled_users = _extract_disabled_users(cfg_text) if cfg_text else {}

        server_sec = parsed.get("server", {}) if isinstance(parsed.get("server", {}), dict) else {}
        censor_sec = (
            parsed.get("censorship", {}) if isinstance(parsed.get("censorship", {}), dict) else {}
        )
        monitor_sec = parsed.get("monitor", {}) if isinstance(parsed.get("monitor", {}), dict) else {}

        iface_for_links = self._load_iface_config()
        if not isinstance(iface_for_links, dict):
            iface_for_links = {}
        link_host = _mtproto_link_server_host(iface_for_links)
        try:
            link_port = int(server_sec.get("public_port") or server_sec.get("port", 443) or 443)
        except Exception:
            link_port = 443
        web_sec = _mtproto_web_section(cfg_text)
        web_on = bool(web_sec.get("enabled"))
        web_host = _mtproto_web_host(str(web_sec.get("domain") or ""))
        web_available, web_reason, web_panel_host = _mtproto_web_availability()
        links_by_user: dict[str, str] = {}
        links_tme_by_user: dict[str, str] = {}
        links_web_by_user: dict[str, str] = {}
        links_web_tme_by_user: dict[str, str] = {}
        links_raw: list[str] = []
        if cfg_text and link_host:
            for u, sec in users.items():
                tg, tme = _build_mtproto_proxy_links(link_host, link_port, sec, censor_sec)
                if tg:
                    links_by_user[u] = tg
                    links_tme_by_user[u] = tme
                    links_raw.append(f"{u}:")
                    links_raw.append(f"  tg: {tg}")
                    links_raw.append(f"  t.me: {tme}")
                if web_on and web_host:
                    web_tg, web_tme = _build_mtproto_web_links(web_host, sec)
                    if web_tg:
                        links_web_by_user[u] = web_tg
                        links_web_tme_by_user[u] = web_tme
                        links_raw.append(f"  web: {web_tg}")

        # Parse latest session counters from mtproto-proxy logs:
        # users_total=3 unassigned=2 users{alice=1,bob=0}
        users_total = len(users) + len(disabled_users)
        sessions_total = 0
        sessions_cap = users_total * 9
        unassigned = 0
        sessions_by_user: dict[str, int] = {}
        rc, j_out, _ = _run(
            ["journalctl", "-u", "mtproto-proxy", "-n", "120", "--no-pager", "--output=cat"],
            timeout=2.0,
        )
        if rc == 0:
            lines = j_out.splitlines()
            for line in reversed(lines):
                if "conn stats:" not in line:
                    continue
                m_total = re.search(r"users_total=(\d+)", line)
                m_unassigned = re.search(r"unassigned=(\d+)", line)
                m_active = re.search(r"active=(\d+)/(\d+)", line)
                m_users = re.search(r"users\{([^}]*)\}", line)
                if m_total:
                    users_total = int(m_total.group(1))
                if m_unassigned:
                    unassigned = int(m_unassigned.group(1))
                if m_active:
                    sessions_total = int(m_active.group(1))
                    sessions_cap = int(m_active.group(2))
                if m_users:
                    chunk = m_users.group(1).strip()
                    if chunk:
                        for pair in chunk.split(","):
                            if "=" not in pair:
                                continue
                            k, v = pair.split("=", 1)
                            try:
                                sessions_by_user[k.strip()] = int(v.strip())
                            except Exception:
                                pass
                break

        mask_port = int(censor_sec.get("mask_port", 8443) or 8443)
        masking_ok = False
        try:
            with socket.create_connection(("127.0.0.1", mask_port), timeout=1.0):
                masking_ok = True
        except Exception:
            masking_ok = False

        users_out = []
        for u, sec in users.items():
            users_out.append(
                {
                    "username": u,
                    "secret": sec,
                    "link": links_by_user.get(u, ""),
                    "link_tme": links_tme_by_user.get(u, ""),
                    "link_web": links_web_by_user.get(u, ""),
                    "link_web_tme": links_web_tme_by_user.get(u, ""),
                    "enabled": True,
                    "sessions": int(sessions_by_user.get(u, 0)),
                }
            )
        for u, sec in disabled_users.items():
            if u in users:
                continue
            users_out.append(
                {
                    "username": u,
                    "secret": sec,
                    "link": "",
                    "link_tme": "",
                    "link_web": "",
                    "link_web_tme": "",
                    "enabled": False,
                    "sessions": int(sessions_by_user.get(u, 0)),
                }
            )

        # Prefer embedded dashboard API stats when available (same source as mtproto dashboard UI).
        monitor_host = str(monitor_sec.get("host", "127.0.0.1") or "127.0.0.1")
        monitor_port = int(monitor_sec.get("port", 61208) or 61208)
        stats_json = None
        try:
            with urllib.request.urlopen(
                f"http://{monitor_host}:{monitor_port}/api/stats", timeout=1.5
            ) as r:
                stats_json = json.loads(r.read().decode("utf-8"))
        except Exception:
            stats_json = None

        stats_masking = None
        if isinstance(stats_json, dict):
            proxy = stats_json.get("proxy", {}) if isinstance(stats_json.get("proxy", {}), dict) else {}
            users_api = stats_json.get("users", {}) if isinstance(stats_json.get("users", {}), dict) else {}
            stats_masking = (
                stats_json.get("masking", {})
                if isinstance(stats_json.get("masking", {}), dict)
                else None
            )
            per_user = (
                proxy.get("per_user_active", {})
                if isinstance(proxy.get("per_user_active", {}), dict)
                else {}
            )
            # Keep config/mtbuddy as source-of-truth for user list (immediate after edits),
            # and enrich with live session counters from dashboard stats.
            users_api_map: dict[str, dict] = {}
            for it in users_api.get("items", []) or []:
                if isinstance(it, dict):
                    n = str(it.get("name", "")).strip()
                    if n:
                        users_api_map[n] = it

            for u in users_out:
                uname = str(u.get("username", ""))
                u["sessions"] = int(per_user.get(uname, 0) or 0)
                it = users_api_map.get(uname, {})
                if isinstance(it, dict) and "enabled" in it:
                    u["enabled"] = bool(it.get("enabled"))

            users_total = len(users_out)
            sessions_total = int(proxy.get("users_active_total", 0) or 0)
            sessions_cap = int(proxy.get("active", 0) or 0)
            unassigned = int(proxy.get("unassigned_active", 0) or 0)
        else:
            if users_total <= 0:
                users_total = len(users_out)
            active_users = [x for x in users_out if x.get("enabled")]
            if active_users and all(int(x.get("sessions", 0)) == 0 for x in active_users) and len(active_users) == 1:
                active_users[0]["sessions"] = int(sessions_total)

        service_name = self._mtproto_service_name()
        svc_rc, svc_out, _ = _run(["systemctl", "is-active", service_name], timeout=1.5)
        service_state = (svc_out or "").strip() if svc_rc == 0 else "inactive"
        service_ok = service_state == "active"

        # Match the original dashboard data source: /api/stats -> masking.*
        # Fallback to local probes only when stats API is unavailable.
        if isinstance(stats_masking, dict):
            m_enabled = bool(stats_masking.get("enabled", False))
            m_mode = str(stats_masking.get("mode", "local") or "local")
            m_target = str(stats_masking.get("target", f"127.0.0.1:{mask_port}") or f"127.0.0.1:{mask_port}")
            m_endpoint_ok = bool(stats_masking.get("endpoint_ok", False))
            nginx_active = bool(stats_masking.get("nginx_active", False))
            nginx_enabled = bool(stats_masking.get("nginx_enabled", False))
            timer_active = bool(stats_masking.get("health_timer_active", False))
            timer_enabled = bool(stats_masking.get("health_timer_enabled", False))
            masking_overall_ok = bool(stats_masking.get("healthy", False))
            nginx_state = {
                "name": "nginx.service",
                "active": "active" if nginx_active else "down",
                "enabled": "enabled" if nginx_enabled else "disabled",
                "ok": nginx_active and nginx_enabled,
            }
            timer_state = {
                "name": "health.timer",
                "active": "active" if timer_active else "down",
                "enabled": "enabled" if timer_enabled else "disabled",
                "ok": timer_active and timer_enabled,
            }
            endpoint_status = "OK" if m_endpoint_ok else "DOWN"
            masking_mode = m_mode
            endpoint_target = m_target
        else:
            nginx_unit = os.environ.get("AWG_MTPROTO_NGINX_SERVICE", "nginx.service")
            timer_unit = os.environ.get("AWG_MTPROTO_HEALTH_TIMER", "mtproto-mask-health.timer")
            nginx_state = self._unit_state(nginx_unit)
            timer_state = self._unit_state(timer_unit)
            endpoint_host = "127.0.0.1"
            endpoint_status = "OK" if masking_ok else "DOWN"
            masking_mode = "local" if endpoint_host in ("127.0.0.1", "localhost") else "remote"
            endpoint_target = f"{endpoint_host}:{mask_port}"
            m_enabled = True
            m_endpoint_ok = masking_ok
            masking_overall_ok = bool(masking_ok and nginx_state["ok"] and timer_state["ok"])

        iface_rt = self._load_iface_config()
        prefs = self._load_mtproto_prefs()
        inferred_mode = _infer_mtproto_outbound_mode(parsed, iface_rt)
        ui_mode = _effective_mtproto_outbound_mode(prefs, cfg_text, iface_rt)
        persisted_om = str(prefs.get("outbound_mode", "")).strip().lower()
        persisted_display = persisted_om if persisted_om in ("direct", "egress", "tunnel") else ""
        up_sec_p = parsed.get("upstream", {})
        cfg_upstream_type = ""
        if isinstance(up_sec_p, dict):
            cfg_upstream_type = str(up_sec_p.get("type", "") or "").strip().lower()
        tunnel_sec_p = parsed.get("upstream.tunnel", {})
        tunnel_if_cfg = ""
        if isinstance(tunnel_sec_p, dict):
            tunnel_if_cfg = str(tunnel_sec_p.get("interface", "") or "").strip()
        effective_tunnel_iface = self._tunnel_iface_for_mtproto()
        pub_derived = _access_public_ip_value(iface_rt) or _mtproto_public_ip_from_iface(iface_rt)
        mid_raw = self._derive_middle_proxy_nat_ip(iface_rt, ui_mode)
        mid_derived = mid_raw if _ipv4_literal_ok(mid_raw) else ""
        web_op = _mtproto_web_status_snapshot()

        return self._send_json(
            200,
            {
                "config_path": cfg_path,
                "config_exists": bool(cfg_text),
                "config_text": cfg_text,
                "users": users_out,
                "users_total": users_total,
                "sessions_total": sessions_total,
                "sessions_cap": sessions_cap,
                "unassigned": unassigned,
                "links_raw": links_raw,
                "server": {
                    "public_ip": server_sec.get("public_ip", ""),
                    "middle_proxy_nat_ip": str(server_sec.get("middle_proxy_nat_ip", "") or ""),
                    "port": int(server_sec.get("port", 443) or 443),
                },
                "censorship": {
                    "tls_domain": censor_sec.get("tls_domain", ""),
                    "mask": bool(censor_sec.get("mask", True)),
                    "mask_port": mask_port,
                },
                "monitor": {
                    "host": monitor_host,
                    "port": monitor_port,
                },
                "upstream": {
                    "mode": ui_mode,
                    "persisted_mode": persisted_display,
                    "inferred_mode": inferred_mode,
                    "config_type": cfg_upstream_type,
                    "tunnel_interface_config": tunnel_if_cfg,
                    "tunnel_interface_effective": effective_tunnel_iface,
                    "egress_dev": str(iface_rt.get("egress_dev", "") or ""),
                    "ingress_dev": str(iface_rt.get("ingress_dev", "") or ""),
                    "public_ip_derived": pub_derived,
                    "middle_proxy_nat_ip_derived": mid_derived,
                    "tunnel_iface_up": self._tunnel_iface_up(),
                },
                "service": {
                    "name": service_name,
                    "state": service_state,
                    "ok": service_ok,
                },
                "masking_health": {
                    "ok": masking_overall_ok,
                    "enabled": m_enabled,
                    "mode": masking_mode,
                    "endpoint": endpoint_target,
                    "endpoint_ok": m_endpoint_ok,
                    "endpoint_status": endpoint_status,
                    "nginx": nginx_state,
                    "health_timer": timer_state,
                    "mask_port_open_local": masking_ok,
                },
                "web": {
                    "available": web_available,
                    "unavailable_reason": web_reason,
                    "enabled": web_on,
                    "domain": web_host or web_panel_host,
                    "only": bool(web_sec.get("only")),
                    "relay_active": self._service_is_active("mtproto-web-relay.service")
                    or self._service_is_active("mtproto-web-relay"),
                    "busy": bool(web_op.get("running")),
                    "phase": str(web_op.get("phase") or ""),
                    "phase_message": str(web_op.get("message") or ""),
                    "target_enabled": bool(web_op.get("target_enabled")),
                },
            },
        )

    def do_GET(self):
        p = self.path.split("?", 1)[0]
        sp = self._strip_base(p)
        if sp is None:
            self.send_response(404)
            self.end_headers()
            return

        if self._auth_enabled and not self._require_session():
            # API clients use fetch() + JSON: 302 to login returns HTML and breaks res.json().
            # Return 401 for /api/* (except /api/auth/*). Page requests go to the cover site.
            if not (sp.startswith("/api/") and not sp.startswith("/api/auth/")):
                self.send_response(302)
                self.send_header("Location", self._base_path)
                self.end_headers()
                return

        if sp == "/config.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.end_headers()
            app_ver = _read_installed_app_version()
            self.wfile.write(
                (
                    f'window.__AWG_BASE_PATH__ = {json.dumps(self._base_path)};\n'
                    f'window.__AWG_AUTH_ENABLED__ = {json.dumps(bool(self._auth_enabled))};\n'
                    f'window.__AWG_APP_VERSION__ = {json.dumps(app_ver)};\n'
                ).encode("utf-8")
            )
            return

        if sp == "/api/auth/challenge":
            if not self._auth_enabled:
                return self._send_json(200, {"disabled": True})
            nonce = self._new_nonce()
            return self._send_json(
                200,
                {
                    "realm": self._realm,
                    "nonce": nonce,
                    "qop": "auth",
                    "algorithm": "SHA-256",
                },
            )

        if sp == "/api/auth/me":
            u = self._session_user()
            if self._auth_enabled and not u:
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, {"user": u or "debug"})

        if sp == "/api/net/ifaces":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_net_ifaces()

        if sp == "/api/access/config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, self._access_payload())

        if sp == "/api/net/routing-config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            cfg = self._load_iface_config()
            if isinstance(cfg, dict):
                cfg = dict(cfg)
                cfg["geo"] = self._load_geo_config()
                cfg["firewall"] = self._iface_firewall_for_response(cfg)
            return self._send_json(
                200,
                {
                    "config": cfg,
                    "runtime": self._routing_runtime_status(cfg) if cfg else {},
                    "config_dir": self._webui_cfg_dir(),
                },
            )

        if sp == "/api/dns/config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_dns_config()

        if sp == "/api/netplan/config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            pth = self._netplan_path()
            return self._send_json(
                200,
                {
                    "path": pth,
                    "exists": Path(pth).exists(),
                    "config_text": _read_text(pth, ""),
                },
            )

        if sp == "/api/status/awg-uplink":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            q = parse_qs(urlparse(self.path).query)
            tid = (q.get("tunnel_id") or ["tunnel1"])[0]
            return self._api_status_awg(str(tid))

        if sp == "/api/tunnels/config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_tunnels_config()

        if sp == "/api/metrics/system":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_metrics_system()

        if sp == "/api/mtproto/state":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_mtproto_state()

        if sp == "/api/mtproto/web/status":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, _mtproto_web_status_snapshot())

        if sp == "/api/amnezia/state":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_amnezia_state()

        if sp == "/api/amnezia/admins":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            rc, payload = _run_amnezia_admins(["list"], timeout=20.0)
            if rc != 0 and not payload.get("error"):
                payload["ok"] = False
                payload["error"] = "Не удалось прочитать администраторов AmneziaVPN."
            return self._send_json(200 if rc == 0 else 500, payload)

        if sp == "/api/mtproto/install/status":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, self._mtproto_install_status())

        if sp == "/api/amnezia/install/status":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, self._amnezia_install_status())

        if sp == "/api/notifications/config":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._send_json(200, {"config": self._notifications_public_payload()})

        if sp == "/api/cover":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_cover_get()

        if sp == "/api/admins":
            if not self._auth_enabled:
                return self._send_json(200, {"ok": True, "admins": [], "current": "debug"})
            if not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_admins_list()

        if sp == "/api/op/status":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            q = parse_qs(urlparse(self.path).query)
            task_id = str((q.get("task_id") or [""])[0]).strip()
            if not task_id:
                return self._send_text(400, "task_id is required")
            st = self._get_async_op(task_id)
            if not st:
                return self._send_text(404, "task not found")
            return self._send_json(200, st)

        if sp in ("/favicon.ico",):
            return self._serve_root_favicon()
        if sp in ("/cover-favicon", "/cover-favicon.svg"):
            return self._serve_cover_favicon()
        if sp in ("/admin-favicon.svg",):
            return self._serve_admin_favicon()
        if sp == "/login.html":
            return self._serve_login_page()

        # Public cover: always at /index.html so the admin can preview it.
        # Site root is the cover until login; after login it is the admin.
        logged_in = (not self._auth_enabled) or bool(self._session_user())
        if sp == "/index.html" or (sp == "/" and not logged_in):
            return self._serve_cover_page()
        if sp == "/" or sp == "/app" or sp == "/app/" or sp == "/admin.html":
            return self._serve_admin_page()

        if sp.endswith(".py") or sp.endswith(".pyc") or "/__pycache__/" in sp:
            self.send_response(404)
            self.end_headers()
            return

        self.path = sp
        return super().do_GET()

    def do_HEAD(self):
        # Same routing as GET, but without body.
        p = self.path.split("?", 1)[0]
        sp = self._strip_base(p)
        if sp is None:
            self.send_response(404)
            self.end_headers()
            return

        if self._auth_enabled and not self._require_session():
            if not (sp.startswith("/api/") and not sp.startswith("/api/auth/")):
                self.send_response(302)
                self.send_header("Location", self._base_path)
                self.end_headers()
                return

        if sp == "/config.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.end_headers()
            return

        if sp == "/api/auth/me":
            u = self._session_user()
            if not u:
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            return

        if sp == "/api/auth/challenge":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            return

        if sp.startswith("/api/"):
            # Other API endpoints are POST-only; keep behavior simple.
            self.send_response(404)
            self.end_headers()
            return

        self._head_only = True
        try:
            if sp in ("/favicon.ico",):
                return self._serve_root_favicon()
            if sp in ("/cover-favicon", "/cover-favicon.svg"):
                return self._serve_cover_favicon()
            if sp in ("/admin-favicon.svg",):
                return self._serve_admin_favicon()
            if sp == "/login.html":
                return self._serve_login_page()

            logged_in = (not self._auth_enabled) or bool(self._session_user())
            if sp == "/index.html" or (sp == "/" and not logged_in):
                return self._serve_cover_page()
            if sp == "/" or sp == "/app" or sp == "/app/" or sp == "/admin.html":
                return self._serve_admin_page()

            if sp.endswith(".py") or sp.endswith(".pyc") or "/__pycache__/" in sp:
                self.send_response(404)
                self.end_headers()
                return

            self.path = sp
            return super().do_HEAD()
        finally:
            self._head_only = False

    def do_POST(self):
        p = self.path.split("?", 1)[0]
        sp = self._strip_base(p)
        if sp is None:
            self.send_response(404)
            self.end_headers()
            return

        if sp == "/api/auth/challenge":
            if not self._auth_enabled:
                return self._send_json(200, {"disabled": True})
            nonce = self._new_nonce()
            return self._send_json(
                200,
                {
                    "realm": self._realm,
                    "nonce": nonce,
                    "qop": "auth",
                    "algorithm": "SHA-256",
                },
            )

        if sp == "/api/auth/login":
            if not self._auth_enabled:
                return self._send_json(200, {"ok": True, "disabled": True})
            body = self._read_json_body()
            username = self._verify_digest_login(body)
            if not username:
                return self._send_text(401, "Unauthorized")
            token = secrets.token_hex(24)
            with self._sessions_lock:
                self._sessions[token] = {"u": username, "exp": time.time() + 12 * 3600}
                self._persist_sessions()
            self.send_response(200)
            self._set_cookie(token)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(_json_bytes({"ok": True}))
            return

        if sp == "/api/admins/create":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_admins_mutate("create", self._read_json_body())

        if sp == "/api/admins/rename":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_admins_mutate("rename", self._read_json_body())

        if sp == "/api/admins/password":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_admins_mutate("password", self._read_json_body())

        if sp == "/api/admins/delete":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_admins_mutate("delete", self._read_json_body())

        if sp == "/api/cover/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_cover_save(self._read_json_body())

        if sp == "/api/cover/reset":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_cover_reset()

        if sp == "/api/auth/logout":
            if not self._auth_enabled:
                return self._send_json(200, {"ok": True, "disabled": True})
            tok = self._read_cookie("AWGSESS")
            with self._sessions_lock:
                if tok:
                    self._sessions.pop(tok, None)
                self._persist_sessions()
            self.send_response(200)
            self._clear_cookie()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(_json_bytes({"ok": True}))
            return

        if sp == "/api/access/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("access-save", lambda: self._op_access_save(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/net/routing/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("net-routing-save", lambda: self._op_net_routing_save(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/net/routing/mode":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("net-routing-mode", lambda: self._op_net_routing_mode(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/dns/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("dns-save", lambda: self._op_dns_save(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/dns/lists/refresh":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("dns-lists-refresh", lambda: self._op_dns_lists_refresh(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/geo/lists/refresh":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("geo-lists-refresh", lambda: self._op_geo_lists_refresh(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/notifications/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            if not isinstance(body, dict):
                body = {}
            try:
                result = self._op_notifications_save(body)
                return self._send_json(200, result)
            except Exception as ex:
                return self._send_text(500, str(ex))

        if sp == "/api/notifications/test":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            ok, err = self._run_notify_test()
            return self._send_json(200, {"ok": bool(ok), "error": err or ""})

        if sp == "/api/netplan/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            task_id = self._start_async_op("netplan-save", lambda: self._op_netplan_save(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        if sp == "/api/netplan/validate":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            cfg_text = str(body.get("config_text", ""))
            if not cfg_text.strip():
                return self._send_text(400, "config_text is empty")
            pth = self._netplan_path()
            ok, err = self._validate_netplan_text(pth, cfg_text)
            if not ok:
                return self._send_text(400, f"netplan syntax error:\n{err}")
            return self._send_json(200, {"ok": True, "path": pth})

        if sp == "/api/tunnel/import":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            cfg_text = str(body.get("config_text", ""))
            if not cfg_text.strip():
                return self._send_text(400, "Конфиг не задан.")
            tunnel_id = self._tunnel_id_from_body(body)
            ifname = self._tunnel_ifname(tunnel_id)
            try:
                try:
                    cfg_text = _prepare_tunnel_config_text(cfg_text)
                except ValueError as ex:
                    return self._send_text(400, str(ex))
                ok, verr = _validate_tunnel_config(cfg_text)
                if not ok:
                    return self._send_text(
                        400,
                        f"Конфиг туннеля некорректен: {_tunnel_config_error_ru(verr)}",
                    )
                sanitized = _sanitize_tunnel_config(cfg_text)
                conf_path = Path(f"/etc/amnezia/amneziawg/{ifname}.conf")
                _mkdir(str(conf_path.parent))
                _write_text(str(conf_path), sanitized)
                os.chmod(str(conf_path), 0o600)
                tcfg = self._load_tunnels_config()
                tcfg[tunnel_id]["enabled"] = True
                act = str(tcfg.get("active") or "tunnel1")
                if act not in ("tunnel1", "tunnel2") or not tcfg.get(act, {}).get("enabled"):
                    tcfg["active"] = tunnel_id
                self._store_tunnels_config(tcfg)
                routing_err = ""
                try:
                    self._apply_iface_routing()
                except Exception as ex:
                    routing_err = str(ex)
                payload = {
                    "ok": True,
                    "tunnel_id": tunnel_id,
                    "ifname": ifname,
                    "path": str(conf_path),
                }
                if routing_err:
                    payload["routing_apply_error"] = routing_err
            except Exception as e:
                return self._send_text(500, f"tunnel import failed: {e}")
            else:
                return self._send_json(200, payload)

        if sp == "/api/tunnel/validate":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            cfg_text = str(body.get("config_text", ""))
            if not cfg_text.strip():
                return self._send_text(400, "Конфиг не задан.")
            try:
                cfg_text = _prepare_tunnel_config_text(cfg_text)
            except ValueError as ex:
                return self._send_text(400, str(ex))
            ok, verr = _validate_tunnel_config(cfg_text)
            if not ok:
                return self._send_text(
                    400,
                    f"Конфиг туннеля некорректен: {_tunnel_config_error_ru(verr)}",
                )
            return self._send_json(200, {"ok": True})

        if sp == "/api/tunnel/restart":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            tunnel_id = self._tunnel_id_from_body(body if isinstance(body, dict) else {})
            ifname = self._tunnel_ifname(tunnel_id)
            tcfg = self._load_tunnels_config()
            if not tcfg.get(tunnel_id, {}).get("enabled"):
                return self._send_text(400, f"{tunnel_id} disabled — enable tunnel in panel first")
            unit = f"awg-quick@{ifname}.service"
            rc, out, err = _run(["systemctl", "restart", unit], timeout=12.0)
            if rc != 0:
                msg = (err or out or f"failed to restart {unit}").strip()
                self._notify_service_start_error(unit, msg)
                return self._send_text(500, msg)
            routing_err = ""
            try:
                self._apply_iface_routing()
            except Exception as ex:
                routing_err = str(ex)
            resp = {"ok": True, "tunnel_id": tunnel_id, "ifname": ifname}
            if routing_err:
                resp["routing_apply_error"] = routing_err
            return self._send_json(200, resp)

        if sp == "/api/amnezia/install":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            st = self._amnezia_install_status()
            if st.get("running"):
                return self._send_json(200, {"ok": True, "started": False, "running": True, "status": st})
            t = threading.Thread(target=self._run_amnezia_install_worker, daemon=True)
            t.start()
            return self._send_json(202, {"ok": True, "started": True, "running": True, "status": self._amnezia_install_status()})

        if sp == "/api/amnezia/users/create":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            container = str(body.get("container") or "").strip()
            name = str(body.get("name") or "").strip()
            if container not in ("amnezia-awg", "amnezia-awg2") or not name:
                return self._send_text(400, "Нужны контейнер и имя пользователя.")
            rc, payload = _run_amnezia_clients(["create", "--container", container, "--name", name], timeout=40.0)
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось создать пользователя."))
            try:
                self._apply_amnezia_user_route_runtime()
            except Exception as ex:
                payload["routing_apply_error"] = str(ex)
            return self._send_json(200, payload)

        if sp == "/api/amnezia/users/rename":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            container = str(body.get("container") or "").strip()
            client_id = str(body.get("id") or "").strip()
            name = str(body.get("name") or "").strip()
            if container not in ("amnezia-awg", "amnezia-awg2") or not client_id or not name:
                return self._send_text(400, "Нужны контейнер, пользователь и новое имя.")
            rc, payload = _run_amnezia_clients(
                ["rename", "--container", container, "--id", client_id, "--name", name],
                timeout=40.0,
            )
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось переименовать пользователя."))
            return self._send_json(200, payload)

        if sp == "/api/amnezia/admins/create":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            name = str(body.get("name") or "").strip()
            if not name:
                return self._send_text(400, "Нужно имя администратора.")
            rc, payload = _run_amnezia_admins(["create", "--name", name], timeout=40.0)
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось создать администратора."))
            return self._send_json(200, payload)

        if sp == "/api/amnezia/admins/share":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            admin_id = str(body.get("id") or "").strip()
            if not admin_id:
                return self._send_text(400, "Нужен администратор.")
            rc, payload = _run_amnezia_admins(["share", "--id", admin_id], timeout=40.0)
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось показать доступ."))
            return self._send_json(200, payload)

        if sp == "/api/amnezia/admins/revoke":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            admin_id = str(body.get("id") or "").strip()
            if not admin_id:
                return self._send_text(400, "Нужен администратор.")
            rc, payload = _run_amnezia_admins(["revoke", "--id", admin_id], timeout=40.0)
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось отозвать администратора."))
            return self._send_json(200, payload)

        if sp == "/api/amnezia/users/revoke":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            container = str(body.get("container") or "").strip()
            client_id = str(body.get("id") or "").strip()
            if container not in ("amnezia-awg", "amnezia-awg2") or not client_id:
                return self._send_text(400, "Нужны контейнер и пользователь.")
            rc, payload = _run_amnezia_clients(
                ["revoke", "--container", container, "--id", client_id],
                timeout=40.0,
            )
            if rc != 0 or not payload.get("ok"):
                return self._send_text(400, str(payload.get("error") or "Не удалось отозвать пользователя."))
            try:
                self._apply_amnezia_user_route_runtime()
            except Exception as ex:
                payload["routing_apply_error"] = str(ex)
            return self._send_json(200, payload)

        if sp == "/api/amnezia/users/route":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            container = str(body.get("container") or "").strip()
            client_id = str(body.get("id") or "").strip()
            route = str(body.get("route") or "common").strip().lower()
            if route == "georouting":
                route = "geo"
            if container not in ("amnezia-awg", "amnezia-awg2") or not client_id:
                return self._send_text(400, "Нужны контейнер и пользователь.")
            if route not in AMNEZIA_USER_ROUTES:
                return self._send_text(400, "route must be common|egress|tunnel|geo")
            mod = _load_client_routes_module()
            if mod is None:
                return self._send_text(500, "Модуль маршрутизации пользователей AmneziaVPN не установлен.")
            address = str(body.get("address") or "").strip()
            try:
                saved = mod.set_user_route(container, client_id, route, address)
            except Exception as ex:
                return self._send_text(500, str(ex))
            try:
                self._apply_amnezia_user_route_runtime()
            except Exception as ex:
                saved["routing_apply_error"] = str(ex)
            mod2 = _load_client_routes_module()
            if mod2:
                saved["route_label"] = mod2.ROUTE_UI_LABELS.get(saved.get("route", ""), saved.get("route", ""))
            return self._send_json(200, saved)

        if sp == "/api/tunnel/delete":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            try:
                return self._send_json(200, self._op_tunnel_delete(body))
            except Exception as ex:
                return self._send_text(500, str(ex))

        if sp == "/api/tunnels/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            try:
                return self._send_json(200, self._op_tunnels_save(body))
            except Exception as ex:
                return self._send_text(500, str(ex))

        if sp == "/api/mtproto/outbound/set":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            mode = str(body.get("mode", "")).strip().lower()
            if mode not in ("direct", "egress", "tunnel"):
                return self._send_text(400, "mode must be direct|egress|tunnel")
            cfg_path = self._mtproto_config_path()
            if not _read_text(cfg_path, "").strip():
                return self._send_text(400, "mtproto config missing")
            res = self._sync_mtproto_derived_config(persist_outbound_mode=mode, apply_upstream=True)
            return self._send_json(200, res)

        if sp == "/api/mtproto/web":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            if "enabled" not in body:
                return self._send_text(400, "enabled required")
            try:
                return self._send_json(200, self._op_mtproto_web_set(bool(body.get("enabled"))))
            except Exception as ex:
                return self._send_text(500, str(ex))

        if sp == "/api/mtproto/install":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            action = str(body.get("action", "auto") or "auto").strip().lower()
            if action not in ("auto", "install", "update"):
                return self._send_text(400, "action must be auto|install|update")
            installer = "/usr/local/sbin/awg-mtproto-install.sh"
            if not Path(installer).exists():
                return self._send_text(500, f"installer script is missing: {installer}")
            st = self._mtproto_install_status()
            if st.get("running"):
                return self._send_json(200, {"ok": True, "started": False, "running": True, "status": st})
            now = int(time.time())
            self._set_mtproto_install_status(
                running=True,
                action=action,
                started_at=now,
                finished_at=0,
                ok=None,
                error="",
                warnings=[],
                phase="queued",
            )
            t = threading.Thread(target=self._run_mtproto_install_worker, args=(action,), daemon=True)
            t.start()
            return self._send_json(202, {"ok": True, "started": True, "running": True, "status": self._mtproto_install_status()})

        if sp == "/api/mtproto/config/save":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            cfg_text = str(body.get("config_text", ""))
            if not cfg_text.strip():
                return self._send_text(400, "config_text is empty")
            ok_toml, toml_err = _validate_toml_text(cfg_text)
            if not ok_toml:
                return self._send_text(400, f"invalid TOML: {toml_err}")
            cfg_path = self._mtproto_config_path()
            try:
                _write_text(cfg_path, cfg_text)
            except OSError as e:
                return self._send_text(500, f"failed to write config: {e}")
            sync = self._sync_mtproto_derived_config(apply_upstream=False, restart_mtproto=False)
            if not sync.get("ok"):
                return self._send_text(500, str(sync.get("error", "")).strip() or "mtproto sync failed")
            applied_cfg = _read_text(cfg_path, "")
            svc = self._mtproto_service_name()
            _schedule_mtproto_user_config_restart(svc)
            return self._send_json(
                200,
                {
                    "ok": True,
                    "mtproto_sync": sync,
                    "service_action": "restart",
                    "restart_deferred": True,
                    "config_text_applied": applied_cfg,
                },
            )

        if sp == "/api/mtproto/users/upsert":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            username = str(body.get("username", "")).strip()
            secret = str(body.get("secret", "")).strip()
            if not username or not secret:
                return self._send_text(400, "username/secret required")
            cfg_path = self._mtproto_config_path()
            cfg_text = _read_text(cfg_path, "")
            users = _extract_access_users(cfg_text)
            disabled_users = _extract_disabled_users(cfg_text)
            users[username] = secret
            disabled_users.pop(username, None)
            new_cfg = _replace_access_users_section(cfg_text, users)
            new_cfg = _replace_disabled_users_section(new_cfg, disabled_users)
            _write_text(cfg_path, new_cfg)
            svc = self._mtproto_service_name()
            _schedule_mtproto_user_config_restart(svc)
            return self._send_json(
                200,
                {"ok": True, "service_action": "restart", "restart_deferred": True},
            )

        if sp == "/api/mtproto/users/toggle":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            username = str(body.get("username", "")).strip()
            enabled = bool(body.get("enabled", True))
            if not username:
                return self._send_text(400, "username required")
            cfg_path = self._mtproto_config_path()
            cfg_text = _read_text(cfg_path, "")
            users = _extract_access_users(cfg_text)
            disabled_users = _extract_disabled_users(cfg_text)
            if not enabled and username in users and len(users) <= 1:
                return self._send_text(400, "Нельзя выключить последнего активного пользователя MTProto.")
            if enabled:
                if username in disabled_users:
                    users[username] = disabled_users.pop(username)
            else:
                if username in users:
                    disabled_users[username] = users.pop(username)
            new_cfg = _replace_access_users_section(cfg_text, users)
            new_cfg = _replace_disabled_users_section(new_cfg, disabled_users)
            _write_text(cfg_path, new_cfg)
            svc = self._mtproto_service_name()
            _schedule_mtproto_user_config_restart(svc)
            return self._send_json(
                200,
                {"ok": True, "service_action": "restart", "restart_deferred": True},
            )

        if sp == "/api/mtproto/users/delete":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            body = self._read_json_body()
            username = str(body.get("username", "")).strip()
            if not username:
                return self._send_text(400, "username required")
            cfg_path = self._mtproto_config_path()
            cfg_text = _read_text(cfg_path, "")
            users = _extract_access_users(cfg_text)
            disabled_users = _extract_disabled_users(cfg_text)
            if username in users and len(users) <= 1:
                return self._send_text(400, "Нельзя удалить последнего активного пользователя MTProto.")
            users.pop(username, None)
            disabled_users.pop(username, None)
            new_cfg = _replace_access_users_section(cfg_text, users)
            new_cfg = _replace_disabled_users_section(new_cfg, disabled_users)
            _write_text(cfg_path, new_cfg)
            svc = self._mtproto_service_name()
            _schedule_mtproto_user_config_restart(svc)
            return self._send_json(
                200,
                {"ok": True, "service_action": "restart", "restart_deferred": True},
            )

        if sp == "/api/update/branch":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            return self._api_update_save_branch(self._read_json_body())

        if sp == "/api/update/start":
            if self._auth_enabled and not self._session_user():
                return self._send_text(401, "Unauthorized")
            if self._async_op_name_running("webui-self-update"):
                return self._send_text(409, "Update already running")
            body = self._read_json_body()
            if not isinstance(body, dict):
                body = {}
            task_id = self._start_async_op("webui-self-update", lambda: self._op_webui_self_update(body))
            return self._send_json(202, {"ok": True, "task_id": task_id})

        return self._send_text(404, "Not Found")

    def translate_path(self, path: str) -> str:
        # Same as base, but keep us inside directory.
        path = path.split("?", 1)[0]
        path = path.split("#", 1)[0]
        path = posixpath.normpath(path)
        words = [w for w in path.split("/") if w]

        base = Path(self.directory or os.getcwd()).resolve()
        for w in words:
            w = os.path.basename(w)
            base = (base / w).resolve()
        return str(base)

    def log_message(self, fmt, *args):
        # Keep logs concise
        super().log_message(fmt, *args)


def _self_test_write_cert(cert_path: Path, key_path: Path, host: str, days: int) -> None:
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            str(days),
            "-subj",
            f"/CN={host}",
            "-addext",
            f"subjectAltName=DNS:{host}",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def self_test() -> None:
    import tempfile

    parsed = _parse_openssl_enddate("notAfter=Mar 30 10:47:00 2027 GMT")
    assert parsed > 0
    state, label, days_left = _cert_state_from_end(int(time.time()) + 90 * 86400)
    assert state == "valid" and label == "действителен" and days_left >= 89
    state, label, _ = _cert_state_from_end(int(time.time()) + 10 * 86400)
    assert state == "expiring" and label == "скоро истекает"
    state, label, _ = _cert_state_from_end(int(time.time()) - 10)
    assert state == "expired" and label == "истёк"

    saved_env = {
        key: os.environ.get(key)
        for key in (
            "AWG_WEBUI_CFG_DIR",
            "AWG_UI_LE_LIVE_DIR",
            "AWG_UI_SELF_SIGNED_CERT_DIR",
            "AWG_UI_DOMAIN",
            "AWG_UI_TLS_MODE",
        )
    }
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            le_dir = root / "le"
            self_dir = root / "self"
            cfg.mkdir()
            os.environ["AWG_WEBUI_CFG_DIR"] = str(cfg)
            os.environ["AWG_UI_LE_LIVE_DIR"] = str(le_dir)
            os.environ["AWG_UI_SELF_SIGNED_CERT_DIR"] = str(self_dir)
            os.environ.pop("AWG_UI_DOMAIN", None)
            os.environ.pop("AWG_UI_TLS_MODE", None)

            missing = _cert_live_status("docs.example.test", "letsencrypt")
            assert missing["cert_state"] == "missing"
            assert _access_tls_needs_apply("docs.example.test") is True
            assert _access_save_dependent_settings() == (
                "tls",
                "ntfy",
                "mtproto",
                "mtproto-masking",
                "iface-routing",
                "amnezia-client-dnat",
            )
            access_save_src = Path(__file__).read_text(encoding="utf-8")
            save_fn = access_save_src.split("def _op_access_save", 1)[1].split("def _store_geo_config", 1)[0]
            assert "_refresh_access_dependents()" in save_fn
            assert "_access_tls_needs_apply(domain)" in save_fn
            assert 'payload["panel_url"]' in save_fn
            assert 'payload["reopen_required"] = True' in save_fn
            refresh_fn = access_save_src.split("def _refresh_access_dependents", 1)[1].split(
                "def _store_geo_config", 1
            )[0]
            assert "_apply_iface_routing()" in refresh_fn
            assert "apply_routing=False" in refresh_fn
            assert "_ensure_ntfy_public_url_synced()" in refresh_fn
            assert "_refresh_mtproto_masking_vhost()" in refresh_fn

            host = "docs.example.test"
            live = le_dir / host
            _self_test_write_cert(live / "fullchain.pem", live / "privkey.pem", host, 90)
            (cfg / "webui.env").write_text(
                f"AWG_UI_DOMAIN={host}\nAWG_UI_TLS_MODE=letsencrypt\n",
                encoding="utf-8",
            )
            status = _cert_live_status(host, "letsencrypt")
            assert status["cert_state"] == "valid"
            assert status["cert_kind"] == "Let's Encrypt"
            assert status["cert_reusable"] is True
            assert status["cert_not_after"]
            assert "дн." in status["cert_days_left_label"] or "дня" in status["cert_days_left_label"]
            assert _access_tls_needs_apply(host) is False
            assert _access_tls_needs_apply("other.example.test") is True

            short = le_dir / "soon.example.test"
            _self_test_write_cert(short / "fullchain.pem", short / "privkey.pem", "soon.example.test", 10)
            (cfg / "webui.env").write_text(
                "AWG_UI_DOMAIN=soon.example.test\nAWG_UI_TLS_MODE=letsencrypt\n",
                encoding="utf-8",
            )
            soon = _cert_live_status("soon.example.test", "letsencrypt")
            assert soon["cert_state"] == "expiring"
            assert soon["cert_reusable"] is False
            assert _access_tls_needs_apply("soon.example.test") is True

            _self_test_write_cert(self_dir / "fullchain.pem", self_dir / "privkey.pem", "wb.ru", 90)
            (cfg / "webui.env").write_text(
                "AWG_UI_DOMAIN=wb.ru\nAWG_UI_TLS_MODE=self-signed\n",
                encoding="utf-8",
            )
            local = _cert_live_status("", "self-signed")
            assert local["cert_state"] == "valid"
            assert local["cert_kind"] == "самоподписанный"
            assert _access_tls_needs_apply("") is False

            assert _mtproto_web_host("Docs.Example.TEST.") == "docs.example.test"
            assert _mtproto_web_host("203.0.113.10") == ""
            assert _mtproto_web_host("localhost") == ""
            secret = "00112233445566778899aabbccddeeff"
            web_tg, web_tme = _build_mtproto_web_links("docs.example.test", secret)
            assert web_tg == "tg://webproxy?server=docs.example.test&secret=dd" + secret
            assert web_tme == "https://t.me/webproxy?server=docs.example.test&secret=dd" + secret
            ee_tg, _ee_tme = _build_mtproto_proxy_links(
                "docs.example.test",
                443,
                secret,
                {"mask": True, "tls_domain": "docs.example.test"},
            )
            assert ee_tg.startswith("tg://proxy?")
            assert "secret=ee" + secret in ee_tg
            assert "webproxy" not in ee_tg

            base_mt = (
                "[upstream]\ntype = \"direct\"\n\n"
                "[server]\nport = 443\nmiddle_proxy_nat_ip = \"203.0.113.1\"\n\n"
                "[censorship]\nmask_port = 5000\n"
            )
            tun_mt = _patch_mtproto_upstream_cfg(base_mt, "tunnel", "", "awg-uplink")
            assert _mtproto_cfg_requires_full_restart(base_mt, tun_mt)
            assert not _mtproto_cfg_requires_full_restart(tun_mt, tun_mt)
            tun2 = _patch_mtproto_upstream_cfg(tun_mt, "egress", "eth0", "awg-uplink")
            assert _mtproto_cfg_requires_full_restart(tun_mt, tun2)
            nat_bump = base_mt.replace("203.0.113.1", "203.0.113.2")
            assert _mtproto_cfg_requires_full_restart(base_mt, nat_bump)
            pub_only = base_mt.replace(
                "middle_proxy_nat_ip = \"203.0.113.1\"",
                "middle_proxy_nat_ip = \"203.0.113.1\"\npublic_ip = \"198.51.100.5\"",
            )
            assert not _mtproto_cfg_requires_full_restart(base_mt, pub_only)
            mask_bump = base_mt.replace("mask_port = 5000", "mask_port = 5001")
            assert _mtproto_cfg_requires_full_restart(base_mt, mask_bump)

            (cfg / "access.json").write_text(
                '{"domain":"docs.example.test","public_ip":"203.0.113.10"}\n',
                encoding="utf-8",
            )
            (cfg / "webui.env").write_text(
                "AWG_UI_DOMAIN=docs.example.test\nAWG_UI_TLS_MODE=letsencrypt\n",
                encoding="utf-8",
            )
            available, reason, host = _mtproto_web_availability()
            assert available is True and host == "docs.example.test" and reason == ""
            (cfg / "webui.env").write_text(
                "AWG_UI_DOMAIN=wb.ru\nAWG_UI_TLS_MODE=self-signed\n",
                encoding="utf-8",
            )
            available, reason, _host = _mtproto_web_availability()
            assert available is False
            assert "самоподписанный" in reason

            staged = _upsert_toml_section_values(
                "[censorship]\nmask = true\n",
                "web",
                {"enabled": "true", "only": "false", "domain": '"docs.example.test"'},
            )
            assert _mtproto_web_save_is_noop(
                True, config_on=True, relay_active=True, site_enabled=True
            )
            assert not _mtproto_web_save_is_noop(
                True, config_on=True, relay_active=False, site_enabled=True
            )
            assert _mtproto_web_save_is_noop(
                False, config_on=False, relay_active=False, site_enabled=False
            )
            assert not _mtproto_web_save_is_noop(
                False, config_on=True, relay_active=True, site_enabled=True
            )
            web_save_src = Path(__file__).read_text(encoding="utf-8")
            web_save_fn = web_save_src.split("def _op_mtproto_web_set_locked", 1)[1].split(
                "def _unit_state", 1
            )[0]
            assert "_mtproto_web_save_is_noop(" in web_save_fn
            assert "unchanged" in web_save_fn
            assert _mtproto_web_is_on(staged)
            assert _mtproto_web_section(staged).get("only") is False
            kept = _upsert_mtproto_censorship_cfg(staged, "docs.example.test", 8443)
            assert "mask_port = 8443" in kept
            assert _mtproto_web_is_on(kept)

            vhost = (
                "server {\n"
                "    listen 127.0.0.1:8443 ssl;\n"
                "    ssl_session_cache shared:MTPROTOWEB:2m;\n"
                "    location / {\n"
                "        proxy_pass http://127.0.0.1:8081;\n"
                "    }\n"
                "}\n"
            )
            patched = _patch_mtproto_web_vhost_text(
                vhost, relay_port="8081", ws_path="/api/v1/socket", panel_port="8080"
            )
            assert "proxy_pass $awg_upstream;" in patched
            assert "default http://127.0.0.1:8080;" in patched
            assert "~1      http://127.0.0.1:8081;" in patched
            assert "/api/v1/socket 1;" in patched
            upstream_vhost = (
                "map $http_upgrade $mtproto_web_upgrade {\n"
                "    default upgrade;\n"
                "    '' close;\n"
                "}\n"
                "server {\n"
                "    listen 127.0.0.1:8443 ssl;\n"
                "    listen 127.0.0.1:8444 ssl proxy_protocol;\n"
                "    server_name docs.example.test;\n"
                "    ssl_session_cache shared:MTPROTOWEB:2m;\n"
                "    location / {\n"
                "        proxy_pass http://127.0.0.1:8081;\n"
                "        proxy_set_header X-Forwarded-For $proxy_protocol_addr;\n"
                "    }\n"
                "}\n"
            )
            upstream_patched = _patch_mtproto_web_vhost_text(
                upstream_vhost, relay_port="8081", ws_path="/api/v1/socket", panel_port="8080"
            )
            assert "listen 127.0.0.1:8444 ssl proxy_protocol;" in upstream_patched
            assert "proxy_pass $awg_upstream;" in upstream_patched
            assert "proxy_pass http://127.0.0.1:8081;" not in upstream_patched
            assert "map $http_upgrade $mtproto_web_upgrade" in upstream_patched
            assert upstream_patched.startswith("# awg-uplink-panel-front\n")
            repatched = _patch_mtproto_web_vhost_text(
                upstream_patched, relay_port="8081", ws_path="/api/v1/socket", panel_port="8080"
            )
            assert repatched == upstream_patched or "proxy_pass $awg_upstream;" in repatched
            bad_vhost = (
                "server {\n"
                "    location / {\n"
                "        proxy_pass http://10.0.0.1:8081;\n"
                "    }\n"
                "}\n"
            )
            failed = False
            try:
                _patch_mtproto_web_vhost_text(
                    bad_vhost, relay_port="8081", ws_path="/api/v1/socket", panel_port="8080"
                )
            except RuntimeError as ex:
                failed = "не удалось направить обычные заходы домена на обложку" in str(ex)
            assert failed
            masking = (
                "server {\n"
                "    listen 127.0.0.1:8443 ssl default_server;\n"
                "    server_name docs.example.test;\n"
                "    root /var/www/masking;\n"
                "    location / {\n"
                "        try_files $uri $uri/ =404;\n"
                "    }\n"
                "}\n"
            )
            masked = _patch_mtproto_masking_vhost_text(
                masking, panel_port="8080", domain="docs.example.test"
            )
            assert "server_name _;" in masked
            assert "awg-uplink-cover-front" in masked
            assert "proxy_pass http://127.0.0.1:8080;" in masked
            assert "try_files" not in masked

            assert _ntfy_subscription_display_name() == "AWG SG docs.example.test"
            (cfg / "access.json").write_text(
                '{"domain":"","public_ip":"203.0.113.55"}\n',
                encoding="utf-8",
            )
            (cfg / "webui.env").write_text("AWG_UI_TLS_MODE=self-signed\n", encoding="utf-8")
            assert _ntfy_subscription_display_name() == "AWG SG 203.0.113.55"
            assert quote(_ntfy_subscription_display_name()) == "AWG%20SG%20203.0.113.55"

            cr_script = _amnezia_client_routes_script()
            assert Path(cr_script).is_file()
            cr_rc, cr_out, _ = _run(["python3", cr_script, "self-test"], timeout=45.0)
            assert cr_rc == 0 and "self-test ok" in (cr_out or "")
            server_src = Path(__file__).read_text(encoding="utf-8")
            create_fn = server_src.split('if sp == "/api/amnezia/users/create":', 1)[1].split(
                'if sp == "/api/amnezia/users/rename":', 1
            )[0]
            assert "_apply_amnezia_user_route_runtime()" in create_fn
            install_fn = server_src.split("def _run_amnezia_install_worker", 1)[1].split(
                "def _mtproto_install_status", 1
            )[0]
            assert "_apply_iface_routing()" in install_fn

            webui_dir = Path(__file__).resolve().parent
            admin_src = (webui_dir / "admin.html").read_text(encoding="utf-8")
            mtp_sel_at = admin_src.index('id="mtpOutboundMode"')
            mtp_opts = admin_src[mtp_sel_at : admin_src.index("</select>", mtp_sel_at)]
            assert '<option value="direct">Как на шлюзе</option>' in mtp_opts
            assert '<option value="egress">Через egress</option>' in mtp_opts
            assert '<option value="tunnel">Через туннель</option>' in mtp_opts
            assert "Геомаршрутизация" not in mtp_opts
            assert ">direct<" not in mtp_opts
            assert ">Egress<" not in mtp_opts
            app_src = (webui_dir / "app.js").read_text(encoding="utf-8")
            assert '{ value: "common", label: "Как на шлюзе" }' in app_src
            assert '{ value: "egress", label: "Через egress" }' in app_src
            assert '{ value: "tunnel", label: "Через туннель" }' in app_src
            assert '{ value: "geo", label: "Геомаршрутизация" }' in app_src
            assert "переключите исходящий на «Через egress»" in app_src
            assert "confirmMtprotoWebSave" in app_src
            assert "previousStartedAt" in app_src
            assert "started_at" in app_src
            assert _iface_roles_swapped(
                {"egress_dev": "ens3", "ingress_dev": "ens4"},
                {"egress_dev": "ens4", "ingress_dev": "ens3"},
            )
            assert not _iface_roles_swapped(
                {"egress_dev": "ens3", "ingress_dev": "ens4"},
                {"egress_dev": "ens3", "ingress_dev": "ens4"},
            )
            save_src = server_src.split("def _op_net_routing_save", 1)[1].split(
                "def _op_net_routing_mode", 1
            )[0]
            assert "_iface_roles_swapped(prev, cfg)" in save_src
            assert "if _iface_split_active(cfg):" not in save_src.split("reopen_required", 1)[0][-400:]
            assert "followAnsweredPanelAddress" in app_src
            assert "waitForMtprotoInstallStatus" in app_src
            assert "followMtprotoPanelIfNeeded" in app_src
            assert "resumeMtprotoInstallIfNeeded" in app_src
            shell_src = (Path(__file__).resolve().parent / "admin-shell.css").read_text(encoding="utf-8")
            assert "#3dcc84" not in shell_src
            assert "#1f9f62" not in shell_src
            assert ".btn--primary[disabled]" in shell_src
            assert "mtproto-install-status.json" in server_src
            assert "panel_reconnect=old_port != new_port" in server_src
            assert "ifaceFwStatusItem" in app_src
            assert "iface-fw-service__edit" in app_src
            assert "mini-btn user-action iface-fw-service__edit" in app_src
            assert "openIfacePortModal" in app_src
            assert "ifacePortModalSaveBtn" in app_src
            assert "iface-fw-service--shared" in app_src
            assert "iface-fw-service__action" in app_src
            assert "/${proto}" in app_src or '/${proto}' in app_src
            assert "data-service-shared" in app_src or "serviceShared" in app_src
            assert "Сохраняем прежние переключатели" in server_src or "прежние переключатели" in server_src
            assert "ifaceFwCustomAdd" in app_src
            assert "ifaceFwCustomModalAddBtn" in app_src
            add_src = app_src.split("function addIfaceCustomService", 1)[1].split("function updateIfaceFwReservedUI", 1)[0]
            assert "saveInterfaceConfig" not in add_src
            assert "refreshSaveNeeded(\"interfaces\")" in add_src
            assert "closeIfaceCustomModal()" in add_src
            assert "ifaceCustomModalSides" in add_src
            assert "selectRouteMode" in app_src
            assert "applySelectedRouteMode" in app_src
            assert "/api/net/routing/mode" in app_src
            assert "syncNotifySettingsLock" in app_src
            assert "_sync_notifications_sending_runtime" in server_src
            assert "firewall_restore" in server_src
            save_notify_src = server_src.split("def _op_notifications_save", 1)[1].split("def _systemd_unit_known", 1)[0]
            assert "_sync_notifications_sending_runtime()" in save_notify_src
            assert "уведомления выключены" in app_src
            lock_src = app_src.split("function syncNotifySettingsLock", 1)[1].split("function copyNotifyField", 1)[0]
            assert "notify-subscribe-block" in lock_src
            assert "notifyCopyServerBtn" in lock_src
            assert "notifyCopyTopicBtn" in lock_src
            assert "notifyServerUrl" in lock_src
            assert "notifyTopic" in lock_src
            assert "notifyQrCanvas" in lock_src
            assert "notifyEnabledToggle" in lock_src
            copy_src = app_src.split("function copyNotifyField", 1)[1].split("let notifyQrLibPromise", 1)[0]
            assert "notifyEnabledToggle" in copy_src
            assert "Уведомления выключены." in copy_src
            assert "edit.disabled = true" in app_src
            assert "remove.disabled = true" in app_src
            admin_src = (Path(__file__).resolve().parent / "admin.html").read_text(encoding="utf-8")
            assert "btn--save" in admin_src
            assert 'id="dnsListsRefreshBtn"' in admin_src
            assert 'id="geoListsRefreshBtn"' in admin_src
            assert "dnsApplyBtn" in admin_src and "disabled>Сохранить</button>" in admin_src
            assert "saveFormCanApply" in app_src
            assert "redirectToWebUiLogin" in app_src
            assert 'window.location.href = basePath();' in app_src
            assert "/api/dns/lists/refresh" in app_src
            assert "/api/geo/lists/refresh" in app_src
            assert "login.html?next=" not in app_src
            assert "def _serve_admin_page" in server_src
            assert "def _op_dns_lists_refresh" in server_src
            assert "def _op_geo_lists_refresh" in server_src
            css_src = (Path(__file__).resolve().parent / "styles.css").read_text(encoding="utf-8")
            assert "#mtpUsersBody .mtp-user-actions" in css_src
            assert "flex-wrap: nowrap !important;" in css_src
            assert "ifaceFwCustomModalOverlay" in admin_src
            assert "ifaceFwCustomIngress" in admin_src
            assert "ifaceFwCustomEgress" in admin_src
            assert "notifyOffNotice" in admin_src
            assert 'id="footerTheme"' in admin_src
            assert "Графит и шалфей" in admin_src
            assert "Графит и сланец" in admin_src
            assert "Графит и медь" in admin_src
            assert "Графит и хвоя" in admin_src
            assert "Графит и чернила" in admin_src
            assert "Графит и вино" in admin_src
            assert "Графит и янтарь" in admin_src
            assert "Графит и олива" in admin_src
            assert "awgPanelTheme" in admin_src
            assert "initPanelTheme" in app_src
            assert 'html[data-theme="slate"]' in shell_src
            assert 'html[data-theme="copper"]' in shell_src
            assert 'html[data-theme="pine"]' in shell_src
            assert 'html[data-theme="ink"]' in shell_src
            assert 'html[data-theme="wine"]' in shell_src
            assert 'html[data-theme="amber"]' in shell_src
            assert 'html[data-theme="olive"]' in shell_src
            assert "Интерфейсы и файрвол" in admin_src
            assert 'data-screen="interfaces">Интерфейсы и файрвол<' in admin_src
            assert 'input.setAttribute("role", "switch")' in app_src
            assert "showIfaceReopenNotice(res);" in app_src
            fw_src = (Path(__file__).resolve().parent.parent / "lib" / "awg-uplink-firewall-apply.py").read_text(
                encoding="utf-8"
            )
            assert "schedule_drop_closed_egress_sessions" in fw_src
            assert "SESSION_DROP_DELAY_SEC" in fw_src
            (cfg / "notifications.json").write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "server_url": "https://docs.example.test:5001",
                        "topic": "keep-topic",
                        "alerts": {
                            "tunnels": True,
                            "list_update_errors": True,
                            "service_start_errors": True,
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (cfg / "interfaces.json").write_text(
                json.dumps(
                    {
                        "egress_dev": "lo",
                        "egress_ip": "127.0.0.1",
                        "ingress_dev": "lo",
                        "ingress_ip": "127.0.0.1",
                        "firewall": {
                            "enabled": True,
                            "services": {
                                "notifications": {"ingress": True, "egress": True},
                            },
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            boot = WebUIHandler.__new__(WebUIHandler)
            boot._op_notifications_save(
                {
                    "enabled": False,
                    "alerts": {
                        "tunnels": True,
                        "list_update_errors": False,
                        "service_start_errors": True,
                    },
                }
            )
            saved_notify = json.loads((cfg / "notifications.json").read_text(encoding="utf-8"))
            saved_iface = json.loads((cfg / "interfaces.json").read_text(encoding="utf-8"))
            saved_row = ((saved_iface.get("firewall") or {}).get("services") or {}).get("notifications") or {}
            assert saved_notify.get("enabled") is False
            assert saved_notify.get("topic") == "keep-topic"
            assert saved_notify.get("firewall_restore") == {"ingress": True, "egress": True}
            assert saved_row.get("ingress") is False
            assert saved_row.get("egress") is False
            boot._op_notifications_save(
                {
                    "enabled": True,
                    "alerts": {
                        "tunnels": True,
                        "list_update_errors": False,
                        "service_start_errors": True,
                    },
                }
            )
            saved_notify = json.loads((cfg / "notifications.json").read_text(encoding="utf-8"))
            saved_iface = json.loads((cfg / "interfaces.json").read_text(encoding="utf-8"))
            saved_row = ((saved_iface.get("firewall") or {}).get("services") or {}).get("notifications") or {}
            assert saved_notify.get("enabled") is True
            assert saved_notify.get("topic") == "keep-topic"
            assert "firewall_restore" not in saved_notify
            assert saved_row.get("ingress") is True
            assert saved_row.get("egress") is True
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("self-test ok")


def main():
    parser = argparse.ArgumentParser(description="AWG Split Gate web UI (static) with digest-style login")
    parser.add_argument("--host", default=os.environ.get("AWG_WEBUI_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AWG_WEBUI_PORT", "8080")))
    parser.add_argument(
        "--base-path",
        default=os.environ.get("AWG_WEBUI_BASE_PATH", "/"),
        help="Serve under this URL prefix, e.g. /ui/",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        default=_env_bool("AWG_WEBUI_NO_AUTH", False),
        help="Disable auth (debug only)",
    )
    args = parser.parse_args()
    _restore_dev_version_commit()
    _load_mtproto_install_status()
    try:
        boot = WebUIHandler.__new__(WebUIHandler)
        boot._sync_notifications_sending_runtime()
    except Exception as ex:
        print(f"notifications runtime sync failed: {ex}", flush=True)

    auth_enabled = not args.no_auth
    realm = panel_admins.REALM
    if auth_enabled:
        store = panel_admins.ensure_admins_migrated()
        realm = str(store.get("realm") or panel_admins.REALM)
    base_path = _normalize_base_path(args.base_path)
    secret = secrets.token_hex(16)

    directory = str(Path(__file__).parent.resolve())
    sessions: dict[str, dict] = _load_webui_sessions_from_disk() if auth_enabled else {}
    nonces: dict[str, float] = {}
    sessions_lock = threading.Lock()

    def handler(*h_args, **h_kwargs):
        return WebUIHandler(
            *h_args,
            directory=directory,
            base_path=base_path,
            auth_enabled=auth_enabled,
            realm=realm,
            secret=secret,
            sessions=sessions,
            sessions_lock=sessions_lock,
            nonces=nonces,
            **h_kwargs,
        )

    httpd = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Serving {directory} on http://{args.host}:{args.port}{base_path}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        main()

