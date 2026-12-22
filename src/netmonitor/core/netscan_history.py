"""Historie skenování sítě: co je od posledního skenu nové, co zmizelo a kde se změnila IP nebo MAC.

Ukládá se jen v tomto počítači (data_dir()/netscan-history.json), zvlášť pro každý skenovaný rozsah.
Zařízení se poznává podle MAC adresy; bez MAC (zařízení za routerem) podle IP.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..utils.paths import data_dir
from .config import atomic_write_json
from .netscan import Host

log = logging.getLogger(__name__)
FILE = "netscan-history.json"
MAX_RANGES = 32               # nejstarší rozsahy se zapomenou
MAX_KNOWN = 2000              # pamatovaná zařízení na rozsah

NEW, GONE, IP_CHANGED, MAC_CHANGED, SAME = "new", "gone", "ip_changed", "mac_changed", "same"


@dataclass(frozen=True)
class Change:
    status: str                 # new | gone | ip_changed | mac_changed | same
    detail: str = ""            # text pro tabulku („dříve 192.168.1.20“)
    last_seen: str = ""         # ISO čas posledního výskytu (u zmizelých)


@dataclass
class Comparison:
    changes: dict[str, Change]          # IP → změna, pro všechna nalezená i zmizelá zařízení
    gone: list[Host]                    # zmizelá zařízení (stav z minulého skenu)
    previous_at: str = ""               # čas minulého skenu; "" = první sken tohoto rozsahu

    def count(self, status: str) -> int:
        return sum(1 for c in self.changes.values() if c.status == status)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _host_dict(h: Host) -> dict:
    return {"ip": h.ip, "mac": h.mac, "name": h.name, "vendor": h.vendor, "ports": list(h.ports)}


def _host_from(d: dict) -> Host:
    return Host(ip=str(d.get("ip", "")), mac=str(d.get("mac", "")), name=str(d.get("name", "")),
                vendor=str(d.get("vendor", "")), ports=tuple(int(p) for p in d.get("ports", []) if str(p).isdigit()),
                via="history")


def _ips_by_mac(hosts: list[Host]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for h in hosts:
        if h.mac:
            result.setdefault(h.mac, set()).add(h.ip)
    return result


class History:
    def __init__(self, path: Path | None = None):
        self.path = path or data_dir() / FILE
        self.data = self._load()

    def _load(self) -> dict:
        try:
            with self.path.open(encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("ranges"), dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("Historie skenování je poškozená, začíná se znovu: %s", exc)
        return {"version": 1, "ranges": {}}

    @staticmethod
    def key(range_text: str) -> str:
        return range_text.strip().replace(" ", "")

    def last(self, range_text: str) -> dict | None:
        return self.data["ranges"].get(self.key(range_text))

    def compare(self, range_text: str, hosts: list[Host]) -> Comparison:
        """Porovná výsledek s minulým skenem téhož rozsahu (nic neukládá)."""
        entry = self.last(range_text)
        if not entry:
            return Comparison({h.ip: Change(SAME) for h in hosts}, [], "")
        previous = [_host_from(d) for d in entry.get("hosts", [])]
        known = entry.get("known", {})                     # MAC → {"ip", "name", "last_seen"}
        prev_by_ip = {h.ip: h for h in previous}
        prev_by_mac = _ips_by_mac(previous)
        moved: dict[str, str] = {}                        # nová IP → původní IP
        for mac, ips in _ips_by_mac(hosts).items():
            if mac in prev_by_mac:
                added = ips - prev_by_mac[mac]
                removed = prev_by_mac[mac] - ips
                # Přesun lze přiřadit jen tehdy, když jedna IP přibyla a jedna zmizela.
                if len(added) == len(removed) == 1:
                    moved[added.pop()] = removed.pop()
        changes: dict[str, Change] = {}
        current_ips = {h.ip for h in hosts}
        for h in hosts:
            before_ip = prev_by_ip.get(h.ip)
            if h.mac and before_ip and before_ip.mac and before_ip.mac != h.mac:
                # Na stejné IP je jiné zařízení (výměna zařízení, DHCP, nebo podvržená odpověď ARP).
                changes[h.ip] = Change(MAC_CHANGED, f"dříve MAC {before_ip.mac}")
            elif h.ip in moved:
                changes[h.ip] = Change(IP_CHANGED, f"dříve {moved[h.ip]}")
            elif not before_ip and h.mac in prev_by_mac:
                changes[h.ip] = Change(IP_CHANGED, "další adresa známého zařízení")
            elif before_ip or (h.mac and h.mac in known):
                changes[h.ip] = Change(SAME)
            else:
                changes[h.ip] = Change(NEW)
        gone = []
        moved_from = set(moved.values())
        for h in previous:
            if h.ip in current_ips or h.ip in moved_from:
                continue
            gone.append(h)
            changes[h.ip] = Change(GONE, "nenalezeno", entry.get("time", ""))
        return Comparison(changes, gone, entry.get("time", ""))

    def save(self, range_text: str, hosts: list[Host]) -> None:
        """Uloží úplný sken jako nový základ pro porovnání (přerušený sken se neukládá)."""
        key = self.key(range_text)
        stamp = now_iso()
        entry = self.data["ranges"].get(key, {})
        known = entry.get("known", {})
        for h in hosts:
            if h.mac:
                known[h.mac] = {"ip": h.ip, "name": h.name, "last_seen": stamp}
        if len(known) > MAX_KNOWN:
            known = dict(sorted(known.items(), key=lambda kv: kv[1].get("last_seen", ""))[-MAX_KNOWN:])
        self.data["ranges"][key] = {"time": stamp, "hosts": [_host_dict(h) for h in hosts],
                                    "known": known}
        if len(self.data["ranges"]) > MAX_RANGES:
            oldest = sorted(self.data["ranges"].items(), key=lambda kv: kv[1].get("time", ""))
            for k, _ in oldest[:len(self.data["ranges"]) - MAX_RANGES]:
                del self.data["ranges"][k]
        try:
            atomic_write_json(self.path, self.data)
        except OSError as exc:
            log.warning("Historii skenování nelze uložit: %s", exc)

    def forget(self, range_text: str) -> None:
        self.data["ranges"].pop(self.key(range_text), None)
        try:
            atomic_write_json(self.path, self.data)
        except OSError as exc:
            log.warning("Historii skenování nelze uložit: %s", exc)
