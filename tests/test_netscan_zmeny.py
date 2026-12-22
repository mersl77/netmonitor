"""Regrese porovnání více IP, řazení sloupce Změna a textu ve stavovém řádku."""
from unittest.mock import mock_open

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextDocument

from netmonitor.core import netscan_history as nh
from netmonitor.core.netscan import Host, ScanStats
from netmonitor.gui import netscan_dialog as nd
from .test_gui_smoke import ctrl, qapp  # noqa: F401

RANGE = "192.0.2.0/24"
ADDITIONAL = "další adresa známého zařízení"


@pytest.mark.parametrize(("before", "after", "expected", "detail"), [
    ([1, 2], [2, 1], {1: nh.SAME, 2: nh.SAME}, ""),
    ([1], [1, 2], {1: nh.SAME, 2: nh.IP_CHANGED}, ADDITIONAL),
    ([1, 2], [1], {1: nh.SAME, 2: nh.GONE}, ""),
    ([1, 2], [3, 2], {2: nh.SAME, 3: nh.IP_CHANGED}, "dříve 192.0.2.1"),
    ([1], [3], {3: nh.IP_CHANGED}, "dříve 192.0.2.1"),
    ([1, 2], [3], {1: nh.GONE, 2: nh.GONE, 3: nh.IP_CHANGED}, ADDITIONAL),
    ([1], [3, 4], {1: nh.GONE, 3: nh.IP_CHANGED, 4: nh.IP_CHANGED}, ADDITIONAL),
    ([1, 2], [3, 4], {1: nh.GONE, 2: nh.GONE, 3: nh.IP_CHANGED, 4: nh.IP_CHANGED}, ADDITIONAL),
])
def test_addresses_on_same_mac(tmp_path, before, after, expected, detail):
    def hosts(numbers):
        return [Host(f"192.0.2.{n}", mac="02:00:00:00:00:01") for n in numbers]

    history = nh.History(tmp_path / "history.json")
    history.save(RANGE, hosts(before))
    result = history.compare(RANGE, hosts(after))
    assert {ip: c.status for ip, c in result.changes.items()} == {f"192.0.2.{n}": s for n, s in expected.items()}
    assert {h.ip for h in result.gone} == {f"192.0.2.{n}" for n, s in expected.items() if s == nh.GONE}
    for change in result.changes.values():
        if change.status == nh.IP_CHANGED:
            assert change.detail == detail


@pytest.mark.parametrize("fully_absent", [False, True])
def test_addresses_return_after_one_scan(tmp_path, fully_absent):
    history = nh.History(tmp_path / "history.json")
    first, second = [Host(f"192.0.2.{n}", mac="02:00:00:00:00:01") for n in (1, 2)]
    history.save(RANGE, [first, second])
    middle = [] if fully_absent else [first]
    assert history.compare(RANGE, middle).changes[second.ip].status == nh.GONE
    history.save(RANGE, middle)
    result = history.compare(RANGE, [first, second])
    assert result.changes == {
        first.ip: nh.Change(nh.SAME),
        second.ip: nh.Change(nh.SAME) if fully_absent else nh.Change(nh.IP_CHANGED, ADDITIONAL),
    }


@pytest.fixture
def dialog(ctrl, qapp):
    d = nd.NetScanDialog(ctrl)
    d._scan_range = RANGE
    yield d
    d.close()


@pytest.mark.parametrize("column", range(len(nd.COLS)), ids=nd.COLS)
def test_sorted_change_stays_with_host(dialog, column):
    hosts = [Host(f"192.0.2.{n}") for n in range(1, 8)]
    dialog.history.save(RANGE, hosts[:6])
    table = dialog.table
    table.sortByColumn(column, Qt.SortOrder.AscendingOrder)
    for host in hosts[3:]:
        dialog._host(host)
    dialog._done(ScanStats(total=7, phase="done"))

    assert table.isSortingEnabled() and table.horizontalHeader().sortIndicatorSection() == column
    for row in range(table.rowCount()):
        ip = table.item(row, nd.C_IP).text()
        gone = ip in {h.ip for h in hosts[:3]}
        cell = table.item(row, nd.C_CHANGE)
        if gone:
            assert cell.text().startswith("zmizelo (naposledy ")
        else:
            assert cell.text() == ("● nové" if ip == hosts[-1].ip else "")
        for col in range(table.columnCount()):
            assert (table.item(row, col).foreground().color().name() == "#8a94a6") == gone, (ip, col)
        if ip == hosts[-1].ip:
            assert cell.foreground().color().name() == "#4ade80"


def test_target_name_is_literal(dialog):
    name = "<b>NAS & SAN</b>"
    dialog._host(Host("192.0.2.7", name=name))
    dialog.table.selectRow(0)
    dialog.add_targets()
    doc = QTextDocument()
    doc.setHtml(dialog.status.text())
    assert doc.toPlainText() == f"Přidáno do ping cílů: {name}."
    assert dialog.ctrl.cfg.ping.targets[-1].name == name


@pytest.mark.parametrize(("phase", "color"), [("done", "#ffb454"), ("error", "#ff6b78")])
def test_scan_error_is_literal_and_colored(dialog, phase, color):
    message = "<b>chyba & detail</b>"
    dialog._done(ScanStats(phase=phase, errors=[message]))
    doc = QTextDocument()
    doc.setHtml(dialog.status.text())
    cursor = doc.find(message)
    assert not cursor.isNull()
    assert cursor.charFormat().foreground().color().name() == color


def test_invalid_range_is_literal(dialog):
    text = "192.0.2.<b>&"
    dialog.range.setText(text)
    dialog.start()
    doc = QTextDocument()
    doc.setHtml(dialog.status.text())
    assert text in doc.toPlainText() and not dialog.busy()


def test_forgotten_range_is_literal(dialog):
    text = "<b>rozsah & popis</b>"
    dialog._scan_range = ""
    dialog.range.setText(text)
    dialog.forget_history()
    doc = QTextDocument()
    doc.setHtml(dialog.status.text())
    assert f"Historie rozsahu {text} smazána." in doc.toPlainText()


@pytest.mark.parametrize("write_error", [False, True])
def test_save_csv_status_is_literal(dialog, monkeypatch, write_error):
    path = "sken<b>&.csv"
    error = "<b>chyba & detail</b>"
    monkeypatch.setattr(nd.QFileDialog, "getSaveFileName", lambda *args: (path, ""))
    opener = mock_open()
    if write_error:
        opener.return_value.write.side_effect = OSError(error)
    monkeypatch.setattr(nd, "open", opener, raising=False)
    dialog.save_csv()
    opener.return_value.write.assert_called_once_with(dialog.csv_text())
    doc = QTextDocument()
    doc.setHtml(dialog.status.text())
    assert doc.toPlainText() == (f"✖ Nelze uložit: {error}" if write_error else f"Uloženo: {path}")
