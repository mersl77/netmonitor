"""Okno Skenovat síť: rozsah podle síťové karty, tabulka zařízení, přidání do ping cílů, web, export."""
from __future__ import annotations

import csv
import io
import ipaddress
import logging
import threading
from datetime import datetime
from html import escape

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QMenu, QProgressBar, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)

from ..core import netscan, netscan_history, target_order
from ..core.config import PingTarget
from . import theme
from .ping_panel import fmt_rtt

log = logging.getLogger(__name__)
COLS = ["IP adresa", "Změna", "Název", "MAC", "Výrobce", "Odezva", "Otevřené porty"]
C_IP, C_CHANGE, C_NAME, C_MAC, C_VENDOR, C_RTT, C_PORTS = range(len(COLS))
CHANGE_STYLE = {   # stav → (text, barva)
    netscan_history.NEW: ("● nové", "#4ade80"),
    netscan_history.IP_CHANGED: ("změna IP", "#ffb454"),
    netscan_history.MAC_CHANGED: ("jiná MAC", "#ff6b78"),
    netscan_history.GONE: ("zmizelo", "#8a94a6"),
}


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m. %H:%M")
    except ValueError:
        return iso


class _Bridge(QObject):
    host = Signal(object)
    progress = Signal(object)
    done = Signal(object)


class _IpItem(QTableWidgetItem):
    """Řazení podle čísla adresy, ne podle textu (…2 před …10)."""

    def __lt__(self, other):
        try:
            return int(self.data(Qt.ItemDataRole.UserRole)) < int(other.data(Qt.ItemDataRole.UserRole))
        except (TypeError, ValueError):
            return super().__lt__(other)


class _RttItem(QTableWidgetItem):
    def __lt__(self, other):
        a, b = self.data(Qt.ItemDataRole.UserRole), other.data(Qt.ItemDataRole.UserRole)
        return (a if a is not None else 1e9) < (b if b is not None else 1e9)


class NetScanDialog(QDialog):
    def __init__(self, ctrl, parent=None):
        super().__init__(parent)
        self.ctrl = ctrl
        self.setWindowTitle("NetMonitor – Skenovat síť")
        self.setStyleSheet(theme.DIALOG_QSS)
        self.resize(920, 560)
        v = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Karta"))
        self.adapter = QComboBox()
        self.adapter.setToolTip("Síťová karta, podle které se předvyplní rozsah a pozná vlastní síť (ARP)")
        self.adapter.activated.connect(lambda _i: self.fill_default_range())
        top.addWidget(self.adapter)
        top.addWidget(QLabel("Rozsah"))
        self.range = QLineEdit()
        self.range.setPlaceholderText("192.168.1.0/24, 192.168.1.10-50 nebo jedna adresa")
        self.range.returnPressed.connect(self.start)
        top.addWidget(self.range, 1)
        self.btn_reset = QPushButton("Podle karty")
        self.btn_reset.setToolTip("Znovu načíst rozsah z aktivní síťové karty")
        self.btn_reset.clicked.connect(self.fill_default_range)
        top.addWidget(self.btn_reset)
        self.ports = QCheckBox("Otevřené porty")
        self.ports.setChecked(True)
        self.ports.setToolTip("Zkusí běžné služby (" + ", ".join(f"{p} {n}" for p, n in netscan.PORTS) + ")")
        top.addWidget(self.ports)
        self.show_gone = QCheckBox("Zmizelá")
        self.show_gone.setChecked(True)
        self.show_gone.setToolTip("Zobrazit i zařízení z minulého skenu tohoto rozsahu, která teď nebyla nalezena")
        self.show_gone.toggled.connect(self._apply_gone_visibility)
        top.addWidget(self.show_gone)
        self.btn_run = QPushButton("Skenovat")
        self.btn_run.setProperty("accent", True)
        self.btn_run.clicked.connect(self._toggle)
        top.addWidget(self.btn_run)
        v.addLayout(top)
        self.note = QLabel()
        self.note.setProperty("hint", True)
        self.note.setWordWrap(True)
        v.addWidget(self.note)

        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.itemDoubleClicked.connect(lambda _i: self.open_web())
        self.table.itemSelectionChanged.connect(self._buttons)
        v.addWidget(self.table, 1)

        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        v.addWidget(self.bar)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.RichText)
        self.status.setProperty("hint", True)
        self.status.setWordWrap(True)
        v.addWidget(self.status)

        actions = QHBoxLayout()
        self.section = QComboBox()
        self.section.setToolTip("Do které sekce ping cílů aktivního profilu zařízení přidat")
        self.btn_add = QPushButton("Přidat jako ping cíl")
        self.btn_add.clicked.connect(self.add_targets)
        self.btn_web = QPushButton("Otevřít v prohlížeči")
        self.btn_web.clicked.connect(self.open_web)
        self.btn_copy = QPushButton("Kopírovat")
        self.btn_copy.clicked.connect(self.copy_selected)
        self.btn_forget = QPushButton("Zapomenout historii")
        self.btn_forget.setToolTip("Smazat uložený minulý sken tohoto rozsahu; příští sken bude brán jako první")
        self.btn_forget.clicked.connect(self.forget_history)
        self.btn_csv = QPushButton("Uložit CSV…")
        self.btn_csv.clicked.connect(self.save_csv)
        close = QPushButton("Zavřít")
        close.clicked.connect(self.close)
        actions.addWidget(QLabel("Sekce"))
        actions.addWidget(self.section)
        for b in (self.btn_add, self.btn_web, self.btn_copy, self.btn_csv, self.btn_forget):
            actions.addWidget(b)
        actions.addStretch(1)
        actions.addWidget(close)
        v.addLayout(actions)

        self.bridge = _Bridge()
        self.bridge.host.connect(self._host)
        self.bridge.progress.connect(self._progress)
        self.bridge.done.connect(self._done)
        self.hosts: dict[str, netscan.Host] = {}
        self.changes: dict[str, netscan_history.Change] = {}
        self.history = netscan_history.History()
        self._scan_range = ""
        self._items: dict[str, QTableWidgetItem] = {}
        self._cancel = False
        self._thread: threading.Thread | None = None
        self.fill_adapters()
        self.fill_default_range()
        self._buttons()

    # ------------------------------------------------------------------ rozsah a stav
    def _active(self):
        """Vybraná síťová karta (výchozí je aktivní karta s výchozí trasou)."""
        snap = self.ctrl.network
        name = self.adapter.currentData()
        if snap and name:
            for iface in snap.interfaces:
                if iface.name == name:
                    return iface
        return snap.active if snap else None

    def fill_adapters(self) -> None:
        snap = self.ctrl.network
        current = self.adapter.currentData()
        self.adapter.clear()
        if not snap:
            return
        cards = [i for i in snap.interfaces if i.is_up and any(not ip.startswith(("127.", "169.254.")) for ip in i.ipv4)]
        if snap.active and snap.active not in cards:
            cards.insert(0, snap.active)
        for iface in cards:
            ip = next((a for a in iface.ipv4 if not a.startswith(("127.", "169.254."))), "")
            mark = "  ★" if snap.active and iface.name == snap.active.name else ""
            self.adapter.addItem(f"{iface.display_name} ({ip}){mark}", iface.name)
        keep = self.adapter.findData(current) if current else -1
        active = self.adapter.findData(snap.active.name) if snap.active else -1
        self.adapter.setCurrentIndex(keep if keep >= 0 else max(active, 0))

    def _local_net(self, iface) -> str:
        if iface is None:
            return ""
        for ip, mask in zip(iface.ipv4, iface.ipv4_masks or ("",) * len(iface.ipv4)):
            if ip.startswith(("127.", "169.254.")):
                continue
            try:
                return str(ipaddress.IPv4Network(f"{ip}/{mask or 24}", strict=False))
            except ValueError:
                continue
        return ""

    def fill_default_range(self) -> None:
        text, note = netscan.default_range(self._active())
        if text:
            self.range.setText(text)
        self.note.setText(note)

    def prepare(self) -> None:
        """Při každém otevření: aktuální sekce a (pokud nic neběží a nic nebylo nalezeno) rozsah."""
        self.section.clear()
        self.section.addItem("bez sekce", None)
        for t in self.ctrl.cfg.ping.targets:
            if t.is_section:
                self.section.addItem(t.name, t.id)
        if not self.busy():
            self.fill_adapters()
            if not self.hosts:
                self.fill_default_range()

    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _buttons(self) -> None:
        selected = self.selected_hosts()
        self.btn_add.setEnabled(bool(selected))
        self.btn_copy.setEnabled(bool(selected))
        self.btn_web.setEnabled(len(selected) == 1 and selected[0].web_url() is not None)
        self.btn_csv.setEnabled(bool(self.hosts))
        self.btn_run.setText("Zastavit" if self.busy() else "Skenovat")
        self.range.setEnabled(not self.busy())
        self.ports.setEnabled(not self.busy())
        self.btn_reset.setEnabled(not self.busy())
        self.adapter.setEnabled(not self.busy())

    # ------------------------------------------------------------------ sken
    def _toggle(self) -> None:
        if self.busy():
            self._cancel = True
            self.status.setText("Zastavuji…")
            self.btn_run.setEnabled(False)
        else:
            self.start()

    def start(self) -> None:
        if self.busy():
            return
        try:
            addresses = netscan.parse_range(self.range.text())
        except ValueError as exc:
            self.status.setText(f"<span style='color:#ff6b78'>✖ {escape(str(exc))}</span>")
            return
        active = self._active()
        self_ip = next((ip for ip in (active.ipv4 if active else ()) if ip in set(addresses)), "")
        self.hosts.clear()
        self.changes.clear()
        self._items.clear()
        self._scan_range = self.range.text()
        self.table.setRowCount(0)
        self.bar.setValue(0)
        self._cancel = False
        self.status.setText(f"Pinguji {len(addresses)} adres…")
        pinger = self.ctrl.pinger
        with_ports = self.ports.isChecked()

        def ping(ip: str, timeout: float):
            result = pinger.ping(ip, timeout)
            return result.rtt_ms if result.ok else None

        def job():
            try:
                stats = netscan.scan(addresses, ping, self.bridge.host.emit, cancelled=lambda: self._cancel,
                                     on_progress=self.bridge.progress.emit, ports=with_ports, self_ip=self_ip,
                                     self_mac=active.mac if active else "",
                                     gateway=(active.gateway or "") if active else "",
                                     local_net=self._local_net(active))
            except Exception as exc:  # noqa: BLE001
                log.exception("netscan")
                stats = netscan.ScanStats(phase="error", errors=[str(exc)])
            self.bridge.done.emit(stats)

        self._thread = threading.Thread(target=job, name="netscan", daemon=True)
        self._thread.start()
        self._buttons()

    def _host(self, host: netscan.Host) -> None:
        self.hosts[host.ip] = host
        sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        item = self._items.get(host.ip)
        if item is None:
            row = self.table.rowCount()
            self.table.insertRow(row)
            item = _IpItem()
            self.table.setItem(row, 0, item)
            for col in range(1, len(COLS)):
                self.table.setItem(row, col, _RttItem() if col == C_RTT else QTableWidgetItem())
            self._items[host.ip] = item
        row = item.row()
        label = host.ip + ("  (tento počítač)" if host.is_self else "  (brána)" if host.is_gateway else "")
        item.setText(label)
        item.setData(Qt.ItemDataRole.UserRole, int(ipaddress.IPv4Address(host.ip)))
        item.setData(Qt.ItemDataRole.UserRole + 1, host.ip)
        self.table.item(row, C_NAME).setText(host.name)
        self.table.item(row, C_MAC).setText(host.mac)
        self.table.item(row, C_VENDOR).setText(host.vendor)
        rtt = self.table.item(row, C_RTT)
        if host.via == "history":
            rtt.setText("—")
            rtt.setToolTip("Nalezeno minule, teď neodpovídá.")
        elif host.rtt_ms is not None:
            rtt.setText(fmt_rtt(host.rtt_ms))
            rtt.setToolTip("")
        elif host.via == "tcp":
            rtt.setText("jen TCP")
            rtt.setToolTip("Na ping neodpovídá, ale odpověděl na TCP spojení (i odmítnutí znamená, že zařízení běží).")
        else:
            rtt.setText("jen ARP")
            rtt.setToolTip("Na ping neodpovídá (firewall), ale právě odpověděl na ARP dotaz – je v síti.")
        rtt.setData(Qt.ItemDataRole.UserRole, host.rtt_ms)
        self.table.item(row, C_PORTS).setText(host.ports_text)
        self.table.setSortingEnabled(sorting)
        self._buttons()

    def _progress(self, stats: netscan.ScanStats) -> None:
        if stats.phase == "ping" and stats.total:
            self.bar.setValue(int(600 * stats.pinged / stats.total))
            self.status.setText(f"Pinguji… {stats.pinged}/{stats.total}, nalezeno {len(self.hosts)}")
        elif stats.phase == "arp":
            self.fit_columns()
            self.bar.setValue(600)
            self.status.setText("Ověřuji přes ARP zařízení, která neodpovídají na ping…")
        elif stats.phase == "tcp":
            self.bar.setValue(650)
            self.status.setText("Mimo vlastní síť: ověřuji zařízení přes TCP…")
        elif stats.phase == "details" and stats.detail_total:
            self.bar.setValue(600 + int(400 * stats.detail_done / stats.detail_total))
            what = "názvy a porty" if self.ports.isChecked() else "názvy"
            self.status.setText(f"Zjišťuji {what}… nalezeno {stats.alive} zařízení")

    def fit_columns(self) -> None:
        """Šířky podle obsahu (MAC, „tento počítač“, dlouhé názvy); poslední sloupec vyplní zbytek."""
        header = self.table.horizontalHeader()
        for col in range(len(COLS) - 1):
            self.table.resizeColumnToContents(col)
            header.resizeSection(col, min(header.sectionSize(col) + 12, 320))

    def _done(self, stats: netscan.ScanStats) -> None:
        self._thread = None
        self.btn_run.setEnabled(True)
        self.fit_columns()
        silent = sum(1 for h in self.hosts.values() if h.rtt_ms is None)
        if stats.phase == "error":
            self.status.setText(f"<span style='color:#ff6b78'>✖ {escape('; '.join(stats.errors))}</span>")
        elif stats.phase == "cancelled":
            self.status.setText(f"Zastaveno. Nalezeno {len(self.hosts)} zařízení (přerušený sken se do historie "
                                "neukládá).")
        else:
            self.bar.setValue(1000)
            found = len(self.hosts)
            extra = f", z toho {silent} neodpovídá na ping (ověřeno přes ARP/TCP)" if silent else ""
            summary = escape(self._compare_with_history())
            warn = f" <span style='color:#ffb454'>⚠ {escape(' '.join(stats.errors[:2]))}</span>" if stats.errors else ""
            self.status.setText(f"✔ Hotovo: {found} zařízení v {stats.total} adresách{extra}. {summary}{warn}")
        self._buttons()

    # ------------------------------------------------------------------ historie
    def _compare_with_history(self) -> str:
        present = list(self.hosts.values())
        comparison = self.history.compare(self._scan_range, present)
        self.history.save(self._scan_range, present)
        self.changes = dict(comparison.changes)
        for host in comparison.gone:
            self._host(host)
        for ip, change in self.changes.items():
            self._show_change(ip, change)
        self._apply_gone_visibility()
        self.fit_columns()
        if not comparison.previous_at:
            return "První sken tohoto rozsahu – příště uvidíš, co přibylo nebo zmizelo."
        parts = [f"{n} {label}" for n, label in (
            (comparison.count(netscan_history.NEW), "nová"),
            (comparison.count(netscan_history.GONE), "zmizelá"),
            (comparison.count(netscan_history.IP_CHANGED), "se změnou IP"),
            (comparison.count(netscan_history.MAC_CHANGED), "s jinou MAC")) if n]
        since = f"Od skenu {_when(comparison.previous_at)}: "
        return since + (", ".join(parts) if parts else "beze změn") + "."

    def _show_change(self, ip: str, change: netscan_history.Change) -> None:
        item = self._items.get(ip)
        if item is None:
            return
        row = item.row()
        cell = self.table.item(row, C_CHANGE)
        text, color = CHANGE_STYLE.get(change.status, ("", ""))
        if change.status == netscan_history.GONE and change.last_seen:
            text = f"zmizelo (naposledy {_when(change.last_seen)})"
        elif change.detail and change.status != netscan_history.GONE:
            text = f"{text} ({change.detail})"
        if color:
            cell.setForeground(QColor(color))
        if change.status == netscan_history.GONE:
            for col in range(len(COLS)):
                self.table.item(row, col).setForeground(QColor(color))
        cell.setText(text)  # Při řazení podle změny se tím může celý řádek přesunout.

    def _apply_gone_visibility(self) -> None:
        for ip, change in self.changes.items():
            item = self._items.get(ip)
            if item is not None and change.status == netscan_history.GONE:
                self.table.setRowHidden(item.row(), not self.show_gone.isChecked())

    def forget_history(self) -> None:
        text = self._scan_range or self.range.text()
        self.history.forget(text)
        self.status.setText(f"Historie rozsahu {escape(text.strip())} smazána. Příští sken bude brán jako první.")

    # ------------------------------------------------------------------ akce
    def selected_hosts(self) -> list[netscan.Host]:
        rows = sorted({i.row() for i in self.table.selectedItems()})
        out = []
        for row in rows:
            ip = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole + 1)
            if ip in self.hosts:
                out.append(self.hosts[ip])
        return out

    def add_targets(self) -> None:
        hosts = self.selected_hosts()
        if not hosts:
            return
        cfg = self.ctrl.cfg.copy()
        existing = {t.host for t in cfg.ping.targets if not t.is_section}
        section_id = self.section.currentData()
        added, skipped = [], []
        for h in hosts:
            if h.ip in existing:
                skipped.append(h.ip)
                continue
            name = (h.name.split(".")[0] if h.name and not h.name[0].isdigit() else "") or h.vendor or h.ip
            if h.vendor.startswith("náhodná"):
                name = h.name.split(".")[0] if h.name else h.ip
            target = PingTarget(name=name[:40], host=h.ip, mac=h.mac)
            cfg.ping.targets = target_order.append_to_section(cfg.ping.targets, target, section_id)
            existing.add(h.ip)
            added.append(name)
        if added:
            self.ctrl.update_config(cfg)
        parts = []
        if added:
            parts.append(f"Přidáno do ping cílů: {', '.join(added)}")
        if skipped:
            parts.append(f"už v seznamu: {', '.join(skipped)}")
        self.status.setText(escape(". ".join(parts) + "."))

    def open_web(self) -> None:
        hosts = self.selected_hosts()
        if len(hosts) == 1 and (url := hosts[0].web_url()):
            QDesktopServices.openUrl(QUrl(url))

    def _rows(self, hosts: list[netscan.Host]) -> list[list[str]]:
        def change(ip: str) -> str:
            c = self.changes.get(ip)
            if c is None or c.status == netscan_history.SAME:
                return ""
            label = CHANGE_STYLE[c.status][0].lstrip("● ")
            return f"{label} ({c.detail})" if c.detail and c.status != netscan_history.GONE else label
        return [[h.ip, h.name, h.mac, h.vendor,
                 "" if h.rtt_ms is None else "<1" if h.rtt_ms <= 0 else f"{h.rtt_ms:.1f}", h.ports_text,
                 change(h.ip)]
                for h in sorted(hosts, key=lambda h: h.sort_key)]

    def copy_selected(self) -> None:
        rows = self._rows(self.selected_hosts())
        QGuiApplication.clipboard().setText("\n".join("\t".join(r) for r in rows))
        self.status.setText(f"Zkopírováno {len(rows)} řádků.")

    def csv_text(self) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(["IP", "Název", "MAC", "Výrobce", "Odezva (ms)", "Otevřené porty", "Změna"])
        writer.writerows(self._rows(list(self.hosts.values())))
        return buf.getvalue()

    def save_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Uložit výsledek skenování", "sken-site.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            # utf-8-sig: Excel pozná češtinu
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                f.write(self.csv_text())
        except OSError as exc:
            self.status.setText(f"<span style='color:#ff6b78'>✖ Nelze uložit: {escape(str(exc))}</span>")
            return
        self.status.setText(f"Uloženo: {escape(path)}")

    def _context_menu(self, pos) -> None:
        hosts = self.selected_hosts()
        if not hosts:
            return
        m = QMenu(self)
        m.addAction("Přidat jako ping cíl", self.add_targets)
        web = m.addAction("Otevřít v prohlížeči", self.open_web)
        web.setEnabled(len(hosts) == 1 and hosts[0].web_url() is not None)
        m.addAction("Kopírovat", self.copy_selected)
        m.exec(self.table.viewport().mapToGlobal(pos))

    def closeEvent(self, e):
        self._cancel = True                 # okno se jen skryje; vlákno doběhne a dál neruší
        super().closeEvent(e)
