#!/usr/bin/env python3
"""Файрвол панели «интерфейсы».

- Установлен **ufw**: при включённом переключателе панели — `ufw --force enable` и только правила с
  comment `awg-web-ui-fw` (остальные записи UFW не трогаем). На **egress**, **ingress** (если отдельный)
  и **awg-uplink** — входящий трафик: разрешённые TCP-порты панели, остальное deny; на **всех прочих**
  интерфейсах (docker/amn/veth и т.д.) — явный **allow in** на весь входящий, иначе при глобальном
  default deny UFW блокирует DNS и локальный трафик. При **выключенном** переключателе —
  снять помеченные правила, удалить таблицу `inet awg_webui_fw`, **`ufw --force disable`**.
- **Без пакета ufw** — те же ограничения через nftables (`inet awg_webui_fw`); переключатель «выкл»
  только снимает эту таблицу.

Службы HTTP, MTProto, панель, уведомления и SSH задаются отдельно. Пользовательская служба
задаёт имя, порт и протокол TCP или UDP. Панель на стороне входа
закрыть нельзя. Пока действует Let's Encrypt, HTTP 80 на входе тоже закрыть нельзя.
Пока MTProto не установлен, панель слушает 443, а 5000 не открывается. После установки MTProto
панель переходит на свой порт, по умолчанию 5000, и 443 остаётся входом MTProto.
Split — разные интерфейсы или два разных адреса, в том числе на одной сетевой карте.
При split службы на egress по умолчанию закрыты, пока оператор не включит их.
Уже открытые сессии на закрытых портах egress тоже закрываются: UFW и nft пропускают
established, поэтому после смены ролей старая вкладка иначе продолжает открывать панель.
Закрытие этих сессий откладывается, чтобы вкладка успела показать уведомление
с адресом ingress. Новые соединения на egress закрываются сразу.

Georouting / DNS-transport-lock — отдельные nft-таблицы.

Порты: interfaces.json → firewall (fallback — dns.json).
AWG_FW_ENABLED в interfaces.env (по умолчанию 1); переменные окружения перекрывают файл."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _cand in (_HERE, Path("/opt/awg-uplink/lib"), Path("/usr/local/sbin")):
    if (_cand / "awg_uplink_fw_services.py").is_file() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))
        break
import awg_uplink_fw_services as fwsvc  # noqa: E402

CFG = Path(os.environ.get("AWG_WEBUI_CFG_DIR", "/etc/awg-uplink-webui"))
ENV_FILE = CFG / "interfaces.env"
WEBUI_ENV = CFG / "webui.env"
IFACE_JSON = CFG / "interfaces.json"
DNS_JSON = CFG / "dns.json"
NFT_TABLE = "awg_webui_fw"
AWG_IFACE = os.environ.get("AWG_FW_AWG_IFACE", "awg-uplink").strip() or "awg-uplink"
UFW_MARKER = "awg-web-ui-fw"
DEFAULT_MASK_PORT = 5000
DEFAULT_NTFY_PORT = 5001
# TPROXY keeps the original foreign destination. UFW drops those packets in
# ufw-not-local before any "allow in on amn0" rule. Accept the intercept mark
# in before.rules first. Host TPROXY arrives on lo, which UFW already accepts.
TPROXY_MARK = "0x77b1"
UFW_BEFORE_RULES = Path(os.environ.get("AWG_UFW_BEFORE_RULES", "/etc/ufw/before.rules"))
UFW_TPROXY_COMMENT = "# awg-uplink-tproxy-input: accept TPROXY before ufw-not-local"
UFW_TPROXY_RULE = f"-A ufw-before-input -m mark --mark {TPROXY_MARK} -j ACCEPT"
UFW_NOT_LOCAL_JUMP = "-A ufw-before-input -j ufw-not-local"


def parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        out[k] = v
    return out


def env_flag_true(key: str, env: dict, *, default: str = "1") -> bool:
    raw = (os.environ.get(key) or env.get(key, default) or default).strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def load_mask_port() -> int:
    raw = (os.environ.get("AWG_UI_MASK_PORT") or "").strip()
    if not raw and WEBUI_ENV.exists():
        for line in WEBUI_ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("AWG_UI_MASK_PORT="):
                raw = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    if raw:
        try:
            n = int(raw)
            if 1 <= n <= 65535:
                return n
        except ValueError:
            pass
    return DEFAULT_MASK_PORT


def load_ntfy_port() -> int:
    raw = (os.environ.get("AWG_UI_NTFY_PORT") or "").strip()
    if not raw and WEBUI_ENV.exists():
        for line in WEBUI_ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("AWG_UI_NTFY_PORT="):
                raw = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    if raw:
        try:
            n = int(raw)
            if 1 <= n <= 65535:
                return n
        except ValueError:
            pass
    return DEFAULT_NTFY_PORT


def reserved_tcp_ports() -> list[int]:
    return fwsvc.reserved_tcp_ports()


def firewall_split_active(
    egress: str,
    ing_en: bool,
    ingress: str,
    egress_ip: str = "",
    ingress_ip: str = "",
) -> bool:
    """Отдельный вход: другой интерфейс или другой адрес, даже на той же карте."""
    if not (ing_en and str(ingress or "").strip()):
        return False
    if str(ingress).strip() != str(egress or "").strip():
        return True
    eg_ip = str(egress_ip or "").strip()
    in_ip = str(ingress_ip or "").strip()
    return bool(eg_ip and in_ip and eg_ip != in_ip)


def load_iface_ips(env: dict[str, str] | None = None) -> tuple[str, str]:
    data = env if isinstance(env, dict) else parse_env(ENV_FILE)
    return str(data.get("EGRESS_IP", "")).strip(), str(data.get("INGRESS_IP", "")).strip()


def closed_egress_session_ports(eg_ports: list[int], split: bool) -> list[int]:
    """Порты панели, чьи уже открытые сессии на адресе egress нужно оборвать."""
    if not split:
        return []
    allowed = set(eg_ports)
    ports = set(fwsvc.panel_closed_session_ports()) | set(reserved_tcp_ports())
    return [p for p in sorted(ports) if p not in allowed]


SESSION_DROP_DELAY_SEC = 45


def drop_closed_egress_sessions(egress_ip: str, ports: list[int]) -> None:
    """Оборвать established на закрытых портах адреса egress.

    UFW принимает RELATED,ESTABLISHED раньше пользовательских deny, поэтому
    смена ingress/egress сама по себе не закрывает уже открытую вкладку панели.
    """
    ip = str(egress_ip or "").strip()
    if not ip or not ports or not shutil.which("ss"):
        return
    for port in ports:
        subprocess.run(
            ["ss", "-K", "-H", "-t", "src", ip, "sport", "=", f":{int(port)}"],
            capture_output=True,
            text=True,
        )


def current_closed_egress_drop() -> tuple[str, list[int]]:
    """Текущий адрес egress и порты, чьи открытые сессии нужно закрыть."""
    env = parse_env(ENV_FILE)
    egress = env.get("EGRESS_DEV", "").strip()
    ing_en = env.get("INGRESS_ENABLED", "0").strip() == "1"
    ingress = env.get("INGRESS_DEV", "").strip()
    egress_ip, ingress_ip = load_iface_ips(env)
    if not firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip):
        return "", []
    eg_ports, ing_ports = load_fw_ports()
    eg_ports, _ing_ports = effective_fw_ports(
        egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip
    )
    return egress_ip, closed_egress_session_ports(eg_ports, True)


def schedule_drop_closed_egress_sessions() -> None:
    """Сразу закрыть новые входы на egress, а открытую вкладку — после паузы.

    Пауза нужна, чтобы сохранение интерфейсов успело вернуть уведомление
    с ожидаемым адресом ingress. Повторная смена ролей перечитывает текущий egress.
    """
    egress_ip, ports = current_closed_egress_drop()
    if not egress_ip or not ports:
        return
    try:
        pid = os.fork()
    except OSError:
        drop_closed_egress_sessions(egress_ip, ports)
        return
    if pid != 0:
        return
    try:
        os.setsid()
    except OSError:
        pass
    try:
        time.sleep(SESSION_DROP_DELAY_SEC)
        egress_ip, ports = current_closed_egress_drop()
        drop_closed_egress_sessions(egress_ip, ports)
    finally:
        os._exit(0)


def effective_fw_ports(
    egress: str,
    ing_en: bool,
    ingress: str,
    eg_ports: list[int],
    ing_ports: list[int],
    egress_ip: str = "",
    ingress_ip: str = "",
) -> tuple[list[int], list[int]]:
    """Порты для UFW/nft: замки служб на ingress при split, иначе на общем egress."""
    reserved = set(reserved_tcp_ports())
    if firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip):
        eg = sorted(set(eg_ports))
        ing_set = set(ing_ports) | reserved
        if not fwsvc.mtproto_installed():
            stale = fwsvc.stored_panel_port_after_mtproto()
            if stale not in reserved:
                ing_set.discard(stale)
                eg = [p for p in eg if p != stale]
        ing = sorted(ing_set)
        return eg, ing
    return sorted(set(eg_ports) | set(ing_ports) | reserved), sorted(set(ing_ports))


def load_fw_ports() -> tuple[list[int], list[int]]:
    fw = None
    if IFACE_JSON.exists():
        try:
            iface = json.loads(IFACE_JSON.read_text(encoding="utf-8"))
            fw = iface.get("firewall") if isinstance(iface.get("firewall"), dict) else None
        except Exception:
            fw = None
    if fw is None and DNS_JSON.exists():
        try:
            dns = json.loads(DNS_JSON.read_text(encoding="utf-8"))
            fw = dns.get("firewall") if isinstance(dns.get("firewall"), dict) else None
        except Exception:
            fw = None
    composed = fwsvc.compose_firewall(fw if isinstance(fw, dict) else None)
    return list(composed["egress_tcp_ports"]), list(composed["ingress_tcp_ports"])


def load_fw_udp_ports() -> tuple[list[int], list[int]]:
    fw = None
    if IFACE_JSON.exists():
        try:
            iface = json.loads(IFACE_JSON.read_text(encoding="utf-8"))
            fw = iface.get("firewall") if isinstance(iface.get("firewall"), dict) else None
        except Exception:
            fw = None
    if fw is None and DNS_JSON.exists():
        try:
            dns = json.loads(DNS_JSON.read_text(encoding="utf-8"))
            fw = dns.get("firewall") if isinstance(dns.get("firewall"), dict) else None
        except Exception:
            fw = None
    composed = fwsvc.compose_firewall(fw if isinstance(fw, dict) else None)
    return list(composed.get("egress_udp_ports") or []), list(composed.get("ingress_udp_ports") or [])


def effective_udp_ports(
    egress: str,
    ing_en: bool,
    ingress: str,
    eg_ports: list[int],
    ing_ports: list[int],
    egress_ip: str = "",
    ingress_ip: str = "",
) -> tuple[list[int], list[int]]:
    if firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip):
        return sorted(set(eg_ports)), sorted(set(ing_ports))
    return sorted(set(eg_ports) | set(ing_ports)), sorted(set(ing_ports))


def nft_delete_table() -> None:
    subprocess.run(["nft", "delete", "table", "inet", NFT_TABLE], capture_output=True)


def nft_escape(name: str) -> str:
    return name.replace("\\", "\\\\").replace('"', '\\"')


def ufw_purge_marker() -> None:
    """Удаляет только правила с comment awg-web-ui-fw."""
    if not shutil.which("ufw"):
        return
    for _ in range(256):
        proc = subprocess.run(["ufw", "status", "numbered"], capture_output=True, text=True)
        out = proc.stdout or ""
        nums: list[int] = []
        for line in out.splitlines():
            if UFW_MARKER not in line:
                continue
            m = re.match(r"\s*\[\s*(\d+)\s*\]", line)
            if m:
                nums.append(int(m.group(1)))
        if not nums:
            break
        subprocess.run(["ufw", "--force", "delete", str(max(nums))], capture_output=True)


def ufw_is_active() -> bool:
    if not shutil.which("ufw"):
        return False
    proc = subprocess.run(["ufw", "status"], capture_output=True, text=True)
    s = (proc.stdout or "").lower()
    return "status: active" in s


def ufw_force_enable() -> bool:
    if not shutil.which("ufw"):
        return False
    if ufw_is_active():
        return True
    proc = subprocess.run(["ufw", "--force", "enable"], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(f"[awg-uplink-firewall] ufw --force enable failed: {proc.stderr or proc.stdout}\n")
        return False
    return True


def ufw_force_disable() -> None:
    if not shutil.which("ufw"):
        return
    subprocess.run(["ufw", "--force", "disable"], capture_output=True, text=True)


def ufw_add(rule_args: list[str]) -> bool:
    proc = subprocess.run(["ufw", *rule_args], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(f"[awg-uplink-firewall] ufw {' '.join(rule_args)} failed: {proc.stderr or proc.stdout}\n")
        return False
    return True


def render_ufw_before_rules(text: str, enable: bool) -> str:
    """Insert or remove the TPROXY accept immediately before ufw-not-local."""
    lines = text.splitlines()
    kept: list[str] = []
    skip_next_rule = False
    for line in lines:
        stripped = line.strip()
        if stripped == UFW_TPROXY_COMMENT:
            skip_next_rule = True
            continue
        if skip_next_rule:
            skip_next_rule = False
            if stripped == UFW_TPROXY_RULE:
                continue
        if stripped == UFW_TPROXY_RULE:
            continue
        kept.append(line)
    if enable:
        inserted = False
        out: list[str] = []
        for line in kept:
            if not inserted and line.strip() == UFW_NOT_LOCAL_JUMP:
                out.append(UFW_TPROXY_COMMENT)
                out.append(UFW_TPROXY_RULE)
                inserted = True
            out.append(line)
        if not inserted:
            raise RuntimeError("ufw before.rules has no ufw-not-local jump")
        kept = out
    ending = "\n" if text.endswith("\n") or not text else ""
    return "\n".join(kept) + ending


def ufw_before_has_tproxy_accept(text: str) -> bool:
    jump = text.find(UFW_NOT_LOCAL_JUMP)
    rule = text.find(UFW_TPROXY_RULE)
    return rule != -1 and jump != -1 and rule < jump


def write_ufw_before_rules(enable: bool, path: Path | None = None) -> bool:
    target = path or UFW_BEFORE_RULES
    if not target.is_file():
        return False
    original = target.read_text(encoding="utf-8")
    updated = render_ufw_before_rules(original, enable)
    if updated != original:
        target.write_text(updated, encoding="utf-8")
        return True
    return False


def ufw_reload_if_active() -> None:
    if ufw_is_active():
        subprocess.run(["ufw", "reload"], capture_output=True, text=True)


def live_tproxy_accept_present() -> bool:
    if not shutil.which("iptables"):
        return False
    proc = subprocess.run(
        ["iptables", "-C", "ufw-before-input", "-m", "mark", "--mark", TPROXY_MARK, "-j", "ACCEPT"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def ensure_ufw_tproxy_input(enable: bool = True) -> None:
    """Keep TPROXY packets from being dropped as not local.

    User allow rules run after ufw-before-input, so an allow on amn0 is too
    late. The accept has to sit in before.rules before the not-local jump.
    """
    changed = write_ufw_before_rules(enable)
    if not enable:
        if changed:
            ufw_reload_if_active()
        return
    if changed or (ufw_is_active() and not live_tproxy_accept_present()):
        ufw_reload_if_active()
        if ufw_is_active() and not live_tproxy_accept_present() and shutil.which("iptables"):
            # Reload can fail on a partial UFW install; insert the live rule
            # immediately before the not-local jump.
            listed = subprocess.run(
                ["iptables", "-L", "ufw-before-input", "--line-numbers", "-n"],
                capture_output=True,
                text=True,
            )
            insert_at = "1"
            for raw in (listed.stdout or "").splitlines():
                if "ufw-not-local" in raw:
                    insert_at = raw.split()[0]
                    break
            subprocess.run(
                [
                    "iptables",
                    "-I",
                    "ufw-before-input",
                    insert_at,
                    "-m",
                    "mark",
                    "--mark",
                    TPROXY_MARK,
                    "-j",
                    "ACCEPT",
                ],
                capture_output=True,
                text=True,
            )


def load_tunnel_ifaces(env: dict[str, str]) -> list[str]:
    names: list[str] = []
    for key in ("TUNNEL_IFACE", "TUNNEL1_IFACE", "TUNNEL2_IFACE", "AWG_FW_AWG_IFACE"):
        v = (os.environ.get(key) or env.get(key, "") or "").strip()
        if v and v not in names:
            names.append(v)
    if AWG_IFACE not in names:
        names.append(AWG_IFACE)
    return names


def ufw_managed_input_ifaces(egress: str, distinct_ingress: bool, ingress: str, tunnel_ifaces: list[str]) -> set[str]:
    """Интерфейсы, на которых входящий трафик режем (остальные считаем «локальными» для UFW)."""
    s: set[str] = set(tunnel_ifaces)
    if egress:
        s.add(egress)
    if distinct_ingress and ingress:
        s.add(ingress)
    return {x for x in s if x}


def ufw_local_input_ifaces(managed: set[str]) -> list[str]:
    """Все интерфейсы кроме lo и managed — на них нужен allow in при глобальном UFW deny."""
    proc = subprocess.run(["ip", "-j", "link", "show"], capture_output=True, text=True, timeout=8)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    try:
        items = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        name = (it.get("ifname") or "").strip()
        if not name or name == "lo" or name in managed:
            continue
        out.add(name)
    return sorted(out)


def _nft_accept_tcp(dev: str, ports: list[int], dest_ip: str = "") -> str | None:
    return _nft_accept_proto(dev, ports, "tcp", dest_ip)


def _nft_accept_proto(dev: str, ports: list[int], proto: str, dest_ip: str = "") -> str | None:
    if not ports:
        return None
    ps = ", ".join(str(p) for p in ports)
    dest = f" ip daddr {dest_ip}" if dest_ip else ""
    return f'    iifname "{nft_escape(dev)}"{dest} {proto} dport {{ {ps} }} ct state new counter accept'


def apply_nft(
    egress: str,
    ing_en: bool,
    ingress: str,
    eg_ports: list[int],
    ing_ports: list[int],
    egress_ip: str = "",
    ingress_ip: str = "",
    eg_udp: list[int] | None = None,
    ing_udp: list[int] | None = None,
) -> None:
    """Если пакета ufw нет — ограничения через nft (отдельная таблица)."""
    if not shutil.which("nft"):
        sys.stderr.write("[awg-uplink-firewall] nft не найден — файрвол панели не применён.\n")
        return
    nft_delete_table()
    if not egress:
        return

    if not egress_ip and not ingress_ip:
        egress_ip, ingress_ip = load_iface_ips()
    eg_ports, ing_ports = effective_fw_ports(
        egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip
    )
    if eg_udp is None or ing_udp is None:
        loaded_eg, loaded_ing = load_fw_udp_ports()
        eg_udp = loaded_eg if eg_udp is None else eg_udp
        ing_udp = loaded_ing if ing_udp is None else ing_udp
    eg_udp, ing_udp = effective_udp_ports(
        egress, ing_en, ingress, eg_udp, ing_udp, egress_ip, ingress_ip
    )

    lines = [
        f"table inet {NFT_TABLE} {{",
        "  chain input {",
        "    type filter hook input priority 55; policy accept;",
        "    ct state established,related accept",
        "    iif lo accept",
        f"    meta mark {TPROXY_MARK} counter accept",
    ]
    tunnel_ifaces = load_tunnel_ifaces(parse_env(ENV_FILE))
    for tun in tunnel_ifaces:
        lines.append(f'    iifname "{nft_escape(tun)}" ct state new counter drop')

    distinct_ingress = firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip)
    same_iface_split = distinct_ingress and ingress == egress

    if distinct_ingress:
        eg_dest = egress_ip if same_iface_split or egress_ip else ""
        ing_dest = ingress_ip if same_iface_split or ingress_ip else ""
        eg_rule = _nft_accept_tcp(egress, eg_ports, eg_dest)
        ing_rule = _nft_accept_tcp(ingress, ing_ports, ing_dest)
        eg_udp_rule = _nft_accept_proto(egress, eg_udp, "udp", eg_dest)
        ing_udp_rule = _nft_accept_proto(ingress, ing_udp, "udp", ing_dest)
        if same_iface_split:
            if eg_rule:
                lines.append(eg_rule)
            if eg_udp_rule:
                lines.append(eg_udp_rule)
            if ing_rule:
                lines.append(ing_rule)
            if ing_udp_rule:
                lines.append(ing_udp_rule)
            lines.append(f'    iifname "{nft_escape(egress)}" ct state new counter drop')
        else:
            if eg_rule:
                lines.append(eg_rule)
            if eg_udp_rule:
                lines.append(eg_udp_rule)
            lines.append(f'    iifname "{nft_escape(egress)}" ct state new counter drop')
            if ing_rule:
                lines.append(ing_rule)
            if ing_udp_rule:
                lines.append(ing_udp_rule)
            lines.append(f'    iifname "{nft_escape(ingress)}" ct state new counter drop')
    else:
        rule = _nft_accept_tcp(egress, eg_ports, "")
        if rule:
            lines.append(rule)
        udp_rule = _nft_accept_proto(egress, eg_udp, "udp", "")
        if udp_rule:
            lines.append(udp_rule)
        lines.append(f'    iifname "{nft_escape(egress)}" ct state new counter drop')

    lines.extend(["  }", "}"])
    nft_body = "\n".join(lines) + "\n"

    with tempfile.NamedTemporaryFile("w", suffix=".nft", delete=False, encoding="utf-8") as tmp:
        tmp.write(nft_body)
        tmp_path = tmp.name
    try:
        subprocess.run(["nft", "-f", tmp_path], check=True)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def apply_ufw_panel(
    egress: str,
    ing_en: bool,
    ingress: str,
    eg_ports: list[int],
    ing_ports: list[int],
    egress_ip: str = "",
    ingress_ip: str = "",
    eg_udp: list[int] | None = None,
    ing_udp: list[int] | None = None,
) -> None:
    if not egress:
        return

    if not egress_ip and not ingress_ip:
        egress_ip, ingress_ip = load_iface_ips()
    eg_ports, ing_ports = effective_fw_ports(
        egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip
    )
    if eg_udp is None or ing_udp is None:
        loaded_eg, loaded_ing = load_fw_udp_ports()
        eg_udp = loaded_eg if eg_udp is None else eg_udp
        ing_udp = loaded_ing if ing_udp is None else ing_udp
    eg_udp, ing_udp = effective_udp_ports(
        egress, ing_en, ingress, eg_udp, ing_udp, egress_ip, ingress_ip
    )
    distinct_ingress = firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip)
    same_iface_split = distinct_ingress and ingress == egress

    def allow_proto_on(dev: str, ports: list[int], proto: str, dest_ip: str = "") -> None:
        if not ports:
            return
        ps = ",".join(str(p) for p in ports)
        dest = dest_ip if dest_ip else "any"
        ufw_add(
            [
                "allow",
                "in",
                "on",
                dev,
                "to",
                dest,
                "port",
                ps,
                "proto",
                proto,
                "comment",
                UFW_MARKER,
            ]
        )

    def allow_tcp_on(dev: str, ports: list[int], dest_ip: str = "") -> None:
        allow_proto_on(dev, ports, "tcp", dest_ip)

    def allow_side_on(dev: str, tcp_ports: list[int], udp_ports: list[int], dest_ip: str = "") -> None:
        allow_tcp_on(dev, tcp_ports, dest_ip)
        allow_proto_on(dev, udp_ports, "udp", dest_ip)

    def deny_in_on(dev: str) -> None:
        ufw_add(["deny", "in", "on", dev, "comment", UFW_MARKER])

    def allow_all_in_on(dev: str) -> None:
        """Полный входящий на «локальный» интерфейс (docker bridge, veth и т.д.)."""
        ufw_add(["allow", "in", "on", dev, "comment", UFW_MARKER])

    tunnel_ifaces = load_tunnel_ifaces(parse_env(ENV_FILE))
    managed = ufw_managed_input_ifaces(egress, distinct_ingress, ingress, tunnel_ifaces)
    for loc in ufw_local_input_ifaces(managed):
        allow_all_in_on(loc)

    if distinct_ingress:
        eg_dest = egress_ip if (same_iface_split or egress_ip) else ""
        ing_dest = ingress_ip if (same_iface_split or ingress_ip) else ""
        allow_side_on(egress, eg_ports, eg_udp, eg_dest)
        if same_iface_split:
            allow_side_on(ingress, ing_ports, ing_udp, ing_dest)
            deny_in_on(egress)
        else:
            deny_in_on(egress)
            allow_side_on(ingress, ing_ports, ing_udp, ing_dest)
            deny_in_on(ingress)
    else:
        allow_side_on(egress, eg_ports, eg_udp)
        deny_in_on(egress)

    for tun in tunnel_ifaces:
        deny_in_on(tun)


def self_test() -> None:
    sample = """*filter
:ufw-before-input - [0:0]
:ufw-not-local - [0:0]
-A ufw-before-input -i lo -j ACCEPT
-A ufw-before-input -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A ufw-before-input -j ufw-not-local
-A ufw-not-local -m addrtype --dst-type LOCAL -j RETURN
-A ufw-not-local -j DROP
COMMIT
"""
    enabled = render_ufw_before_rules(sample, True)
    assert ufw_before_has_tproxy_accept(enabled)
    assert enabled.index(UFW_TPROXY_RULE) < enabled.index(UFW_NOT_LOCAL_JUMP)
    assert enabled.index("-A ufw-before-input -i lo -j ACCEPT") < enabled.index(UFW_TPROXY_RULE)
    again = render_ufw_before_rules(enabled, True)
    assert again == enabled
    disabled = render_ufw_before_rules(enabled, False)
    assert UFW_TPROXY_RULE not in disabled
    assert UFW_NOT_LOCAL_JUMP in disabled
    tmp = Path(tempfile.mkdtemp(prefix="awg-ufw-before-"))
    try:
        path = tmp / "before.rules"
        path.write_text(sample, encoding="utf-8")
        assert write_ufw_before_rules(True, path) is True
        written = path.read_text(encoding="utf-8")
        assert ufw_before_has_tproxy_accept(written)
        assert write_ufw_before_rules(True, path) is False
        assert write_ufw_before_rules(False, path) is True
        assert UFW_TPROXY_RULE not in path.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    os.environ["AWG_MTPROTO_INSTALLED"] = "0"
    os.environ["AWG_UI_TLS_MODE"] = "letsencrypt"
    reserved = set(reserved_tcp_ports())
    assert reserved == {80, 443}
    assert firewall_split_active("ens4", True, "ens3", "192.168.0.84", "192.168.0.109")
    assert firewall_split_active("eth0", True, "eth0", "192.168.0.84", "192.168.0.109")
    assert not firewall_split_active("eth0", True, "eth0", "192.168.0.84", "192.168.0.84")
    assert not firewall_split_active("eth0", False, "eth0", "192.168.0.84", "192.168.0.109")
    eg, ing = effective_fw_ports(
        "ens4", True, "ens3", [22], [], "192.168.0.84", "192.168.0.109"
    )
    assert eg == [22]
    assert reserved.issubset(set(ing))
    assert 5000 not in ing
    eg, ing = effective_fw_ports(
        "ens4", True, "ens3", [22, 80, 443, 5000, 5001], [], "192.168.0.84", "192.168.0.109"
    )
    assert eg == [22, 80, 443, 5001]
    eg, ing = effective_fw_ports(
        "eth0", True, "eth0", [22], [22], "10.0.0.2", "10.0.0.3"
    )
    assert eg == [22]
    assert reserved.issubset(set(ing))
    eg, ing = effective_fw_ports("eth0", False, "eth0", [22], [22], "10.0.0.2", "10.0.0.2")
    assert reserved.issubset(set(eg))
    closed = closed_egress_session_ports([22], True)
    assert 443 in closed and 5001 in closed and 22 not in closed
    os.environ["AWG_MTPROTO_INSTALLED"] = "1"
    reserved_mt = set(reserved_tcp_ports())
    assert reserved_mt == {80, 443, 5000}
    eg_mt, _ing_mt = effective_fw_ports(
        "ens4", True, "ens3", [22, 5000], [], "192.168.0.84", "192.168.0.109"
    )
    assert 5000 in eg_mt
    closed_mt = closed_egress_session_ports([22], True)
    assert 5000 in closed_mt and 443 in closed_mt
    assert closed_egress_session_ports([22], False) == []
    assert SESSION_DROP_DELAY_SEC >= 20
    print("self-test ok")


def main() -> None:
    os.environ.setdefault("DEBIAN_FRONTEND", "noninteractive")
    if "--self-test" in sys.argv:
        self_test()
        return
    if "--ensure-tproxy-input" in sys.argv:
        ensure_ufw_tproxy_input(True)
        return

    env = parse_env(ENV_FILE)
    egress = env.get("EGRESS_DEV", "").strip()
    ing_en = env.get("INGRESS_ENABLED", "0").strip() == "1"
    ingress = env.get("INGRESS_DEV", "").strip()
    eg_ports, ing_ports = load_fw_ports()
    eg_udp, ing_udp = load_fw_udp_ports()
    egress_ip, ingress_ip = load_iface_ips(env)
    enabled = env_flag_true("AWG_FW_ENABLED", env, default="1")

    if not enabled:
        nft_delete_table()
        ufw_purge_marker()
        ensure_ufw_tproxy_input(False)
        ufw_force_disable()
        return

    nft_delete_table()
    ufw_purge_marker()
    # Patch before.rules before enable/reload so the first load already
    # accepts TPROXY packets whose destination is still foreign.
    ensure_ufw_tproxy_input(True)

    if not egress:
        sys.stderr.write(
            "[awg-uplink-firewall] EGRESS_DEV не задан — UFW/nft не применяются "
            "(сохраните настройки интерфейсов в панели).\n"
        )
        return

    eg_ports, ing_ports = effective_fw_ports(
        egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip
    )

    if shutil.which("ufw"):
        if not ufw_force_enable():
            sys.stderr.write("[awg-uplink-firewall] не удалось включить UFW — fallback на nftables.\n")
            apply_nft(egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip, eg_udp, ing_udp)
            if firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip):
                schedule_drop_closed_egress_sessions()
            return
        ensure_ufw_tproxy_input(True)
        apply_ufw_panel(egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip, eg_udp, ing_udp)
    else:
        sys.stderr.write("[awg-uplink-firewall] пакет ufw не установлен — правила панели через nftables.\n")
        apply_nft(egress, ing_en, ingress, eg_ports, ing_ports, egress_ip, ingress_ip, eg_udp, ing_udp)

    if firewall_split_active(egress, ing_en, ingress, egress_ip, ingress_ip):
        schedule_drop_closed_egress_sessions()


if __name__ == "__main__":
    main()
