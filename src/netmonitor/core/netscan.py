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
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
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
    via: str = ""                      # ping | arp | tcp – čím se ověřilo, že zařízení žije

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
    phase: str = ""             # ping | arp | tcp | details | done | cancelled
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


# ---------------------------------------------------------------------------- ověření, že zařízení žije

TCP_PROBE_TIMEOUT_S = 0.8
DISCOVERY_PORTS = (22, 80, 443, 445, 3389)
_SIO_TCP_INITIAL_RTO = 0x98000011          # _WSAIOW(IOC_VENDOR, 17), Windows 8+
_win_fast_probe: bool | None = None


def _windows_no_syn_retries(sock: socket.socket) -> bool:
    """Windows po odmítnutí (RST) zkouší spojení ještě dvakrát a „odmítnuto“ ohlásí až asi po 2 s.

    SIO_TCP_INITIAL_RTO s MaxSynRetransmissions = TCP_INITIAL_RTO_NO_SYN_RETRANSMISSIONS to vypne.
    """
    import ctypes
    from ctypes import wintypes
    ws2 = ctypes.windll.ws2_32
    ws2.WSAIoctl.argtypes = [ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p]
    ws2.WSAIoctl.restype = ctypes.c_int
    params = struct.pack("<HBx", 0xFFFF, 0xFE)   # Rtt = výchozí, bez opakování SYN
    buf = ctypes.create_string_buffer(params, len(params))
    returned = wintypes.DWORD(0)
    return ws2.WSAIoctl(sock.fileno(), _SIO_TCP_INITIAL_RTO, buf, len(params), None, 0,
                        ctypes.byref(returned), None, None) == 0


def tcp_probe(ip: str, port: int, timeout: float = TCP_PROBE_TIMEOUT_S) -> str | None:
    """"open", "refused" (zařízení žije, port je zavřený), nebo None (nic neodpovědělo)."""
    global _win_fast_probe
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            try:
                fast = _windows_no_syn_retries(sock)
            except (OSError, AttributeError):
                fast = False
            if _win_fast_probe is None:
                _win_fast_probe = fast
                if not fast:
                    log.info("Windows nepodporuje SIO_TCP_INITIAL_RTO; odmítnutí TCP se čeká déle")
            if not fast:
                timeout = max(timeout, 2.6)
        sock.settimeout(timeout)
        sock.connect((ip, port))
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return None
    finally:
        sock.close()


def windows_arp_probe(ip: str) -> str | None:
    """Aktivní ARP dotaz přes iphlpapi!SendARP (bez práv správce). MAC, nebo None když nikdo neodpověděl."""
    import ctypes
    from ctypes import wintypes
    iphlpapi = ctypes.windll.iphlpapi
    iphlpapi.SendARP.argtypes = [wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG)]
    iphlpapi.SendARP.restype = wintypes.DWORD
    dest = struct.unpack("<L", socket.inet_aton(ip))[0]      # IPAddr = adresa v pořadí bajtů sítě
    buf = (ctypes.c_ubyte * 8)()
    length = wintypes.ULONG(8)
    if iphlpapi.SendARP(dest, 0, buf, ctypes.byref(length)) != 0 or length.value != 6:
        return None
    raw = bytes(buf[:6])
    if raw == b"\x00" * 6 or raw[0] & 1:
        return None
    return format_mac(raw)


_NEIGH = re.compile(r"^(?P<ip>(?:\d{1,3}\.){3}\d{1,3})\s.*?(?:lladdr\s+(?P<mac>\S+)\s.*?)?(?P<state>[A-Z]+)\s*$")
LIVE_STATES = {"REACHABLE", "PERMANENT", "NOARP"}
PENDING_STATES = {"DELAY", "PROBE", "STALE"}
INCOMPLETE_WAIT_S = 4.0                  # první ARP dotazy jádro obvykle uzavře asi za 3 s


def _neighbor_priority(mac: str, state: str) -> int:
    if mac and state in LIVE_STATES:
        return 3
    if state in PENDING_STATES:
        return 2
    if state == "INCOMPLETE":
        return 1
    return 0


def parse_neighbors(text: str) -> dict[str, tuple[str, str]]:
    """IP → (MAC, stav) z `ip -4 neigh show`. Stav REACHABLE = čerstvá odpověď, STALE = starý záznam."""
    out: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        m = _NEIGH.match(line.strip())
        if not m:
            continue
        mac = ""
        if m.group("mac"):
            try:
                raw = parse_mac(m.group("mac"))
                if raw != b"\x00" * 6 and not raw[0] & 1:
                    mac = format_mac(raw)
            except ValueError:
                pass
        ip, state = m.group("ip"), m.group("state")
        # Stejná IP může být na Ethernetu i Wi-Fi. Přednost má potvrzená MAC, pak probíhající ověření.
        if ip not in out or _neighbor_priority(mac, state) > _neighbor_priority(*out[ip]):
            out[ip] = (mac, state)
    return out


def linux_neighbors() -> dict[str, tuple[str, str]] | None:
    """Tabulka sousedů se stavy; None, pokud `ip` v systému není (pak se použije /proc/net/arp)."""
    text = run_cmd(["ip", "-4", "neigh", "show"], timeout=5)
    return None if text is None else parse_neighbors(text)


def default_arp_probe():
    return windows_arp_probe if sys.platform == "win32" else None


def default_neighbors():
    return linux_neighbors if sys.platform.startswith("linux") else None


# ---------------------------------------------------------------------------- sken

class _Pool:
    """Pracovní vlákna, která při přerušení nečekají na rozběhnuté dotazy (DNS na Windows trvá i sekundy)."""

    def __init__(self, workers: int, name: str):
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)

    def run(self, jobs: list, fn: Callable, cancelled: Callable[[], bool], on_result: Callable) -> bool:
        """Spustí fn(*job) pro každou úlohu; on_result(job, výsledek_nebo_None). False = přerušeno."""
        futures = {self.pool.submit(fn, *job): job for job in jobs}
        pending = set(futures)
        try:
            while pending:
                if cancelled():
                    return False
                done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    try:
                        result = fut.result()
                    except Exception:  # noqa: BLE001 – chyba jedné adresy nesmí zastavit sken
                        result = None
                    on_result(futures[fut], result)
            return not cancelled()
        finally:
            self.pool.shutdown(wait=not cancelled(), cancel_futures=True)


def scan(addresses: Iterable[str], ping: Callable[[str, float], float | None],
         on_host: Callable[[Host], None], *, cancelled: Callable[[], bool] = lambda: False,
         on_progress: Callable[[ScanStats], None] = lambda s: None, ports: bool = True,
         self_ip: str = "", self_mac: str = "", gateway: str = "",
         local_net: str | ipaddress.IPv4Network | None = None,
         arp: Callable[[], dict[str, str]] = read_arp_table,
         arp_probe: Callable[[str], str | None] | None | str = "auto",
         neighbors: Callable[[], dict[str, tuple[str, str]] | None] | None | str = "auto",
         names: Callable[[str], str] = host_name, port_check: Callable[[str, int], bool] = tcp_open,
         probe: Callable[[str, int], str | None] = tcp_probe, sleep: Callable[[float], None] = time.sleep,
         neighbor_wait_s: float = 9.0, workers: int = 64) -> ScanStats:
    """Prohledá adresy. on_host dostává nové i doplněné záznamy (podle IP); volá se z pracovních vláken.

    Živé zařízení = odpověď na ping, NEBO (ve vlastní síti) čerstvá odpověď na ARP, NEBO (mimo vlastní
    síť, za routerem) jakákoli odpověď na TCP včetně odmítnutí. Starý záznam v ARP tabulce nestačí.
    """
    targets = list(addresses)
    stats = ScanStats(total=len(targets), phase="ping")
    found: dict[str, Host] = {}
    lock = threading.Lock()
    if arp_probe == "auto":
        arp_probe = default_arp_probe()
    if neighbors == "auto":
        neighbors = default_neighbors()
    net = local_net or None
    if isinstance(net, str):
        net = ipaddress.IPv4Network(net, strict=False)

    def is_local(ip: str) -> bool:
        return net is not None and ipaddress.IPv4Address(ip) in net

    def update(ip: str, **changes) -> None:
        with lock:
            host = found.get(ip) or Host(ip, is_self=ip == self_ip, is_gateway=ip == gateway)
            host = replace(host, **changes)
            found[ip] = host
        on_host(host)

    def progress() -> None:
        on_progress(replace(stats, errors=list(stats.errors)))

    def stop() -> ScanStats:
        stats.phase = "cancelled"
        progress()
        return stats

    if not targets:
        stats.phase = "done"
        progress()
        return stats

    # 1) ping
    def on_ping(job, rtt):
        stats.pinged += 1
        if rtt is not None:
            update(job[0], rtt_ms=rtt, via="ping")
        if stats.pinged % 16 == 0 or stats.pinged == stats.total:
            progress()

    if not _Pool(workers, "netscan-ping").run([(ip, PING_TIMEOUT_S) for ip in targets], ping, cancelled, on_ping):
        return stop()

    # 2) zařízení, která ping blokují
    stats.phase = "arp"
    progress()
    silent = [ip for ip in targets if ip not in found]
    local_silent = [ip for ip in silent if is_local(ip)]
    remote_silent = [ip for ip in silent if not is_local(ip)]
    macs: dict[str, str] = {}
    fallback_table = False

    if local_silent and callable(arp_probe):
        # Windows: aktivní ARP dotaz – odpověď je čerstvá, starý záznam v tabulce nehraje roli.
        def on_arp(job, mac):
            if mac:
                macs[job[0]] = mac
                update(job[0], mac=mac, vendor=vendor_for(mac), via="arp")
        if not _Pool(max(workers, 128), "netscan-arp").run([(ip,) for ip in local_silent], arp_probe,
                                                             cancelled, on_arp):
            return stop()
    elif local_silent and callable(neighbors) and (table := neighbors()) is not None:
        # Linux: ping vyvolal ARP. Čekáme, až jádro ověří i staré záznamy (DELAY/PROBE → REACHABLE/FAILED).
        waiting = set(local_silent)
        waited = 0.0
        while waiting:
            for ip in list(waiting):
                mac, state = table.get(ip, ("", "FAILED"))
                if state in LIVE_STATES and mac:
                    macs[ip] = mac
                    update(ip, mac=mac, vendor=vendor_for(mac), via="arp")
                    waiting.discard(ip)
                elif state == "INCOMPLETE" and waited < INCOMPLETE_WAIT_S:
                    continue
                elif state not in PENDING_STATES:
                    waiting.discard(ip)
            if not waiting or waited >= neighbor_wait_s or cancelled():
                break
            interval = min(1.0, neighbor_wait_s - waited)
            sleep(interval)
            waited += interval
            table = neighbors() or {}
        if cancelled():
            return stop()
    elif local_silent:
        fallback_table = True                           # macOS / bez `ip`: tabulka ARP bez stavů

    if remote_silent:
        # Za routerem ARP nefunguje: živé je i zařízení, které TCP spojení odmítne.
        stats.phase = "tcp"
        progress()
        refused: dict[str, bool] = {}

        def on_probe(job, result):
            if result:
                refused[job[0]] = refused.get(job[0], True) and result == "refused"
        if not _Pool(max(workers, 128), "netscan-tcp").run([(ip, port) for ip in remote_silent
                                                            for port in DISCOVERY_PORTS], probe, cancelled, on_probe):
            return stop()
        only_refused = [ip for ip, r in refused.items() if r]
        if len(only_refused) > 16 and len(only_refused) > 0.5 * len(remote_silent):
            # Firewall, který odmítá za všechny adresy – odmítnutí pak nic neznamená.
            stats.errors.append("Firewall v cestě odmítá spojení za všechny adresy; zařízení bez otevřeného "
                                "portu nelze rozlišit.")
            refused = {ip: r for ip, r in refused.items() if not r}
        for ip in refused:
            update(ip, via="tcp")

    # MAC adresy z tabulky ARP – jen pro už ověřená zařízení (kromě macOS, kde jiný zdroj není)
    try:
        table = arp()
    except Exception as exc:  # noqa: BLE001
        table = {}
        stats.errors.append(f"ARP: {exc}")
    wanted = set(targets)
    for ip, mac in table.items():
        if ip in wanted and ip not in macs and (ip in found or (fallback_table and is_local(ip))):
            update(ip, mac=mac, vendor=vendor_for(mac), **({} if ip in found else {"via": "arp"}))
    if self_ip in wanted and self_mac:
        update(self_ip, mac=format_mac(parse_mac(self_mac)) if _MAC.fullmatch(self_mac) else self_mac,
               vendor=vendor_for(self_mac))
    with lock:
        alive = sorted(found, key=lambda a: int(ipaddress.IPv4Address(a)))
    stats.alive = len(alive)
    if cancelled():
        return stop()

    # 3) názvy a 4) porty – souběžně, jen u nalezených zařízení
    stats.phase = "details"
    progress()
    jobs = [("name", ip, 0) for ip in alive]
    if ports:
        jobs += [("port", ip, port) for ip in alive for port, _ in PORTS]
    stats.detail_total = len(jobs)
    open_ports: dict[str, list[int]] = {}

    def detail(kind, ip, port):
        return names(ip) if kind == "name" else port_check(ip, port)

    def on_detail(job, value):
        kind, ip, port = job
        stats.detail_done += 1
        if kind == "name" and value:
            update(ip, name=str(value)[:80])
        elif kind == "port" and value:
            open_ports.setdefault(ip, []).append(port)
            update(ip, ports=tuple(sorted(open_ports[ip])))
        if stats.detail_done % 32 == 0:
            progress()

    if not _Pool(max(workers, 96), "netscan-detail").run(jobs, detail, cancelled, on_detail):
        return stop()
    stats.phase = "done"
    progress()
    return stats
