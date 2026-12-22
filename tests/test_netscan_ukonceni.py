import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from netmonitor.core.netscan import _Pool


@pytest.mark.parametrize("blocked", ["dns", "ping", "tcp"])
def test_process_exits_with_blocked_scan_worker(blocked):
    """Regrese L53: po přerušení skenu nesmí rozběhnutý dotaz držet proces."""
    script = textwrap.dedent("""
        import socket
        import sys
        import threading
        from netmonitor.core import netscan

        blocked = sys.argv[1]
        cancel = threading.Event()

        def hang(*args):
            cancel.set()
            threading.Event().wait()  # Dotaz se nevrátí ani během ukončování Pythonu.

        socket.gethostbyaddr = hang
        stats = netscan.scan(
            ["192.0.2.1"], hang if blocked == "ping" else lambda ip, timeout: 1.0,
            lambda host: None, cancelled=cancel.is_set, arp=lambda: {},
            arp_probe=None, neighbors=None, ports=blocked == "tcp",
            names=netscan.host_name if blocked == "dns" else lambda ip: "",
            port_check=hang,
        )
        assert cancel.is_set() and stats.phase == "cancelled"
        print("scan cancelled", flush=True)
    """)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-c", script, blocked], env=env, capture_output=True,
                            text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "scan cancelled" in result.stdout


def test_finished_pool_joins_workers_and_delivers_errors():
    caller = threading.current_thread()
    workers = set()
    results = {}

    def query(ip):
        workers.add(threading.current_thread())
        if ip == "192.0.2.1":
            raise OSError("Chyba dotazu")
        return ip

    def on_result(job, result):
        assert threading.current_thread() is caller
        results[job[0]] = result

    jobs = [("192.0.2.1",), ("192.0.2.2",)]
    assert _Pool(1, "test-netscan").run(jobs, query, lambda: False, on_result)
    assert results == {"192.0.2.1": None, "192.0.2.2": "192.0.2.2"}
    assert len(workers) == 1 and not workers.pop().is_alive()


def test_scan_preserves_worker_start_error(monkeypatch):
    def fail_start(worker):
        raise RuntimeError("Vlákno se nepodařilo spustit")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="Vlákno se nepodařilo spustit"):
        _Pool(1, "test-netscan").run([("192.0.2.1",)], str, lambda: False, lambda job, result: None)
