"""Skenování místní sítě: kdo odpovídá, jeho MAC, výrobce, název a otevřené porty.

Postup: ping všech adres → ARP tabulka (najde i zařízení, která ping blokují, ale odpoví na ARP)
→ názvy (reverzní DNS, NetBIOS) → vybrané TCP porty. Vše běží paralelně a dá se přerušit.
Nic se neodesílá mimo zvolený rozsah adres.
"""
from __future__ import annotations

import codecs
import gzip
import ipaddress
import logging
import random
import re
import socket
import struct
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

from ..utils.proc import run_cmd
from .network_info import InterfaceInfo
from .wol import format_mac, parse_mac

log = logging.getLogger(__name__)

MAX_HOSTS = 4096                       # nejvýš /20; větší rozsah by trval neúměrně dlouho
DEFAULT_PREFIX_LIMIT = 22              # větší síť se předvyplní jen jako /24 kolem vlastní adresy
PING_TIMEOUT_S = 0.8
PORT_TIMEOUT_S = 0.5
NAME_TIMEOUT_S = 1.5

# Běžné služby v domácí a kancelářské síti (port, popis).
PORTS: tuple[tuple[int, str], ...] = (
    (21, "FTP"), (22, "SSH"), (23, "Telnet"), (53, "DNS"), (80, "HTTP"), (139, "NetBIOS"), (443, "HTTPS"),
    (445, "SMB"), (554, "RTSP"), (631, "IPP"), (1883, "MQTT"), (3389, "RDP"), (5000, "DSM"), (5001, "DSM-S"),
    (8006, "Proxmox"), (8080, "HTTP-alt"), (8096, "Jellyfin"), (8123, "Home Assistant"), (8443, "HTTPS-alt"),
    (9100, "Tisk"), (9443, "HTTPS-alt"), (32400, "Plex"),
)
PORT_NAMES = dict(PORTS)
WEB_PORTS = (443, 8443, 9443, 5001, 8006, 80, 8080, 5000, 8096, 8123, 32400)
HTTPS_PORTS = {443, 8443, 9443, 5001, 8006}


@dataclass(frozen=True)
class Host:
    ip: str
    rtt_ms: float | None = None        # None = na ping neodpověděl (může být nalezen jen přes ARP)
    mac: str = ""
    vendor: str = ""
    name: str = ""
    ports: tuple[int, ...] = ()
    is_self: bool = False
    is_gateway: bool = False

    @property
    def sort_key(self) -> int:
        return int(ipaddress.IPv4Address(self.ip))

    @property
    def ports_text(self) -> str:
        return ", ".join(f"{p} {PORT_NAMES.get(p, '')}".strip() for p in self.ports)

    def web_url(self) -> str | None:
        """Nejpravděpodobnější webové rozhraní zařízení (správa routeru, NAS, kamery…)."""
        for port in WEB_PORTS:
            if port in self.ports:
                scheme = "https" if port in HTTPS_PORTS else "http"
                default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
                return f"{scheme}://{self.ip}" + ("" if default else f":{port}")
        return None


@dataclass
class ScanStats:
    total: int = 0
    pinged: int = 0
    alive: int = 0
    detail_done: int = 0
    detail_total: int = 0
    phase: str = ""             # ping | arp | details | done | cancelled
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------- rozsah

def default_range(iface: InterfaceInfo | None) -> tuple[str, str]:
    """Rozsah pro předvyplnění podle aktivní síťové karty: (text, poznámka)."""
    if iface is None:
        return "", "Není aktivní síťové připojení."
    for ip, mask in zip(iface.ipv4, iface.ipv4_masks or ("",) * len(iface.ipv4)):
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local:
            continue
        try:
            net = ipaddress.IPv4Network(f"{ip}/{mask or 24}", strict=False)
        except ValueError:
            net = ipaddress.IPv4Network(f"{ip}/24", strict=False)
        if net.prefixlen < DEFAULT_PREFIX_LIMIT:
            small = ipaddress.IPv4Network(f"{ip}/24", strict=False)
            return str(small), (f"Síťová karta má rozsah {net} ({net.num_addresses} adres); "
                                f"předvyplněna je jen část /24 kolem této adresy.")
        return str(net), f"Podle síťové karty {iface.display_name}."
    return "", "Síťová karta nemá IPv4 adresu."


def parse_range(text: str) -> list[str]:
    """Přijímá 192.168.1.0/24, 192.168.1.10-50, 192.168.1.10-192.168.1.60 nebo jednu adresu.

    Vrací seznam adres bez adresy sítě a broadcastu. Neplatný nebo příliš velký rozsah => ValueError.
    """
    s = text.strip().replace(" ", "")
    if not s:
        raise ValueError("Zadejte rozsah, např. 192.168.1.0/24.")
    try:
        if "/" in s:
            net = ipaddress.IPv4Network(s, strict=False)
            if net.num_addresses > MAX_HOSTS + 2:
                raise ValueError(f"Rozsah {net} má {net.num_addresses} adres; nejvýš lze {MAX_HOSTS} (/20).")
            hosts = list(net.hosts()) if net.prefixlen < 31 else list(net)
        elif "-" in s:
            first, last = s.split("-", 1)
            start = ipaddress.IPv4Address(first)
            end = ipaddress.IPv4Address(last) if "." in last else ipaddress.IPv4Address(
                ".".join(first.split(".")[:3] + [last]))
            if end < start:
                raise ValueError("Konec rozsahu je před začátkem.")
            if int(end) - int(start) + 1 > MAX_HOSTS:
                raise ValueError(f"Rozsah má víc než {MAX_HOSTS} adres.")
            hosts = [ipaddress.IPv4Address(i) for i in range(int(start), int(end) + 1)]
        else:
            hosts = [ipaddress.IPv4Address(s)]
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Neplatná adresa: {exc}") from exc
    except ipaddress.NetmaskValueError as exc:
        raise ValueError(f"Neplatná maska: {exc}") from exc
    if any(h.is_multicast or h.is_unspecified for h in hosts):
        raise ValueError("Rozsah obsahuje multicast nebo 0.0.0.0.")
    return [str(h) for h in hosts]


# ---------------------------------------------------------------------------- ARP a výrobci

_IP = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
_MAC = re.compile(r"(?<![0-9a-fA-F:-])((?:[0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2})(?![0-9a-fA-F:-])")


def parse_arp_table(text: str) -> dict[str, str]:
    """IP → MAC z /proc/net/arp, `arp -a` (Windows, libovolný jazyk) nebo `arp -an` (macOS).

    Vynechá neúplné záznamy, broadcast a multicast.
    """
    table: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 6 and fields[1].startswith("0x") and fields[2].startswith("0x"):
            if fields[2] == "0x0":                     # /proc/net/arp: neúplný záznam
                continue
        ip, mac = _IP.search(line), _MAC.search(line)
        if not ip or not mac:
            continue
        try:
            raw = parse_mac(mac.group(1))
        except ValueError:
            continue
        if raw == b"\x00" * 6 or raw[0] & 1:          # nulová, broadcast a multicast adresa
            continue
        table[ip.group(1)] = format_mac(raw)
    return table


def read_arp_table() -> dict[str, str]:
    if sys.platform.startswith("linux"):
        try:
            return parse_arp_table(Path("/proc/net/arp").read_text())
        except OSError:
            return parse_arp_table(run_cmd(["ip", "neigh"], timeout=5) or "")
    if sys.platform == "darwin":
        return parse_arp_table(run_cmd(["arp", "-an"], timeout=5) or "")
    return parse_arp_table(run_cmd(["arp", "-a"], timeout=5, c_locale=False) or "")


@lru_cache(maxsize=1)
def _vendors() -> dict[str, str]:
    path = Path(__file__).resolve().parent.parent / "resources" / "oui" / "oui.tsv.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return dict(line.rstrip("\n").split("\t", 1) for line in f if "\t" in line)
    except OSError as exc:
        log.warning("Databáze výrobců (OUI) není dostupná: %s", exc)
        return {}


def vendor_for(mac: str) -> str:
    try:
        raw = parse_mac(mac)
    except ValueError:
        return ""
    if raw[0] & 2:
        # Lokálně spravovaná adresa: telefony a počítače s náhodnou MAC (soukromá adresa Wi-Fi), virtuální stroje.
        return "náhodná / lokální MAC"
    return _vendors().get(raw[:3].hex().upper(), "")


# ---------------------------------------------------------------------------- názvy

def netbios_query_packet(txid: int) -> bytes:
    # NBSTAT dotaz na jméno „*“ (RFC 1002, 4.2.17).
    name = b"*" + b"\x00" * 15
    encoded = b"".join(bytes((0x41 + (c >> 4), 0x41 + (c & 0x0F))) for c in name)
    return struct.pack(">HHHHHH", txid, 0, 1, 0, 0, 0) + b"\x20" + encoded + b"\x00" + struct.pack(">HH", 0x21, 1)


def parse_netbios_response(data: bytes, txid: int) -> str:
    """Jméno počítače (unikátní jméno se sufixem 0x00) z odpovědi NBSTAT; jinak ""."""
    try:
        if len(data) < 57 or struct.unpack(">H", data[:2])[0] != txid:
            return ""
        offset = 12
        while offset < len(data) and data[offset] != 0:      # jméno v odpovědi
            offset += data[offset] + 1
        offset += 1 + 2 + 2 + 4 + 2                           # nula, typ, třída, TTL, délka dat
        count = data[offset]
        offset += 1
        for _ in range(count):
            entry = data[offset:offset + 18]
            if len(entry) < 18:
                break
            name, suffix, flags = entry[:15], entry[15], struct.unpack(">H", entry[16:18])[0]
            offset += 18
            if suffix == 0x00 and not flags & 0x8000:         # 0x8000 = skupinové jméno (pracovní skupina)
                text = name.decode("ascii", "replace").strip(" \x00")
                if text and text.isprintable():
                    return text
    except (IndexError, struct.error):
        pass
    return ""


def netbios_name(ip: str, timeout: float = NAME_TIMEOUT_S) -> str:
    txid = random.randint(1, 0xFFFF)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(netbios_query_packet(txid), (ip, 137))
            data, _ = s.recvfrom(2048)
        return parse_netbios_response(data, txid)
    except OSError:
        return ""


def decode_idn(name: str) -> str:
    """xn--brna-dvr… → brána-dvr…: názvy s diakritikou jsou v DNS uložené jako punycode."""
    labels = []
    for label in name.split("."):
        if label.lower().startswith("xn--"):
            try:
                label = codecs.decode(label[4:].encode("ascii"), "punycode")
            except (UnicodeError, ValueError):
                pass
        labels.append(label)
    return ".".join(labels)


def reverse_dns(ip: str) -> str:
    try:
        name = socket.gethostbyaddr(ip)[0]
    except (OSError, UnicodeError):
        return ""
    return "" if name == ip else decode_idn(name.rstrip("."))


def host_name(ip: str) -> str:
    """Název zařízení: reverzní DNS (např. z AdGuardu nebo routeru), jinak jméno NetBIOS (Windows, Samba)."""
    return reverse_dns(ip) or netbios_name(ip)


def tcp_open(ip: str, port: int, timeout: float = PORT_TIMEOUT_S) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------- sken

def scan(addresses: Iterable[str], ping: Callable[[str, float], float | None],
         on_host: Callable[[Host], None], *, cancelled: Callable[[], bool] = lambda: False,
         on_progress: Callable[[ScanStats], None] = lambda s: None, ports: bool = True,
         self_ip: str = "", self_mac: str = "", gateway: str = "",
         arp: Callable[[], dict[str, str]] = read_arp_table, names: Callable[[str], str] = host_name,
         port_check: Callable[[str, int], bool] = tcp_open, workers: int = 64) -> ScanStats:
    """Prohledá adresy. on_host dostává nové i doplněné záznamy (podle IP); volá se z pracovních vláken."""
    targets = list(addresses)
    stats = ScanStats(total=len(targets), phase="ping")
    found: dict[str, Host] = {}
    lock = threading.Lock()

    def update(ip: str, **changes) -> None:
        with lock:
            host = found.get(ip) or Host(ip, is_self=ip == self_ip, is_gateway=ip == gateway)
            host = replace(host, **changes)
            found[ip] = host
        on_host(host)

    def progress() -> None:
        on_progress(replace(stats, errors=list(stats.errors)))

    if not targets:
        stats.phase = "done"
        progress()
        return stats

    # 1) ping
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="netscan-ping") as pool:
        futures = {pool.submit(ping, ip, PING_TIMEOUT_S): ip for ip in targets}
        for fut in as_completed(futures):
            ip = futures[fut]
            stats.pinged += 1
            try:
                rtt = fut.result()
            except Exception as exc:  # noqa: BLE001 – chyba jedné adresy nesmí zastavit sken
                rtt = None
                stats.errors.append(f"{ip}: {exc}")
            if rtt is not None:
                update(ip, rtt_ms=rtt)
            if stats.pinged % 16 == 0 or stats.pinged == stats.total:
                progress()
            if cancelled():
                for f in futures:
                    f.cancel()
                break
    if cancelled():
        stats.phase = "cancelled"
        progress()
        return stats

    # 2) ARP: MAC u odpovídajících a zařízení, která ping blokují
    stats.phase = "arp"
    progress()
    wanted = set(targets)
    try:
        table = arp()
    except Exception as exc:  # noqa: BLE001
        table = {}
        stats.errors.append(f"ARP: {exc}")
    for ip, mac in table.items():
        if ip in wanted:
            update(ip, mac=mac, vendor=vendor_for(mac))
    if self_ip in wanted and self_mac:
        update(self_ip, mac=format_mac(self_mac) if _MAC.fullmatch(self_mac) else self_mac,
               vendor=vendor_for(self_mac))
    with lock:
        alive = sorted(found, key=lambda a: int(ipaddress.IPv4Address(a)))
    stats.alive = len(alive)

    # 3) názvy a 4) porty – souběžně, porty jen u nalezených zařízení
    stats.phase = "details"
    progress()
    jobs = [("name", ip, 0) for ip in alive]
    if ports:
        jobs += [("port", ip, port) for ip in alive for port, _ in PORTS]
    open_ports: dict[str, list[int]] = {}
    stats.detail_total = len(jobs)
    with ThreadPoolExecutor(max_workers=max(workers, 96), thread_name_prefix="netscan-detail") as pool:
        futures = {pool.submit(names if kind == "name" else port_check, *((ip,) if kind == "name" else (ip, port))):
                   (kind, ip, port) for kind, ip, port in jobs}
        for fut in as_completed(futures):
            kind, ip, port = futures[fut]
            stats.detail_done += 1
            try:
                value = fut.result()
            except Exception:  # noqa: BLE001
                value = None
            if kind == "name" and value:
                update(ip, name=str(value)[:80])
            elif kind == "port" and value:
                open_ports.setdefault(ip, []).append(port)
                update(ip, ports=tuple(sorted(open_ports[ip])))
            if stats.detail_done % 32 == 0:
                progress()
            if cancelled():
                for f in futures:
                    f.cancel()
                stats.phase = "cancelled"
                progress()
                return stats
    stats.phase = "done"
    progress()
    return stats
