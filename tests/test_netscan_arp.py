import pytest

from netmonitor.core import netscan


IP = "192.0.2.5"
NET = "192.0.2.0/24"
MAC = "02:00:00:00:00:05"


def scan(addresses=(IP,), *, local_net=NET, neighbors=None, probe=lambda ip, port: None, **kw):
    seen = {}
    stats = netscan.scan(addresses, lambda ip, timeout: None, lambda h: seen.update({h.ip: h}),
                         local_net=local_net, arp=lambda: {}, arp_probe=None, neighbors=neighbors,
                         probe=probe, names=lambda ip: "", ports=False, **kw)
    return stats, seen


@pytest.mark.parametrize("local_net", ["", None])
def test_no_local_net_uses_tcp(local_net):
    stats, seen = scan(local_net=local_net, probe=lambda ip, port: "open" if port == 80 else None)
    assert stats.phase == "done"
    assert seen[IP].via == "tcp"


@pytest.mark.parametrize("final_state", ["REACHABLE", "FAILED"])
def test_incomplete_waits_for_kernel_decision(final_state):
    slept = []

    def neighbors():
        if sum(slept) < 2:
            return {IP: ("", "INCOMPLETE")}
        return {IP: (MAC if final_state == "REACHABLE" else "", final_state)}

    stats, seen = scan(neighbors=neighbors, sleep=slept.append)
    assert stats.phase == "done" and sum(slept) == 2
    if final_state == "REACHABLE":
        assert (seen[IP].mac, seen[IP].via) == (MAC, "arp")
    else:
        assert not seen


@pytest.mark.parametrize(("wait", "expected"), [(9, 4), (1.5, 1.5), (0, 0)])
def test_incomplete_has_one_wait_budget_for_subnet(wait, expected):
    addresses = netscan.parse_range(NET)
    table = {ip: ("", "INCOMPLETE") for ip in addresses}
    slept = []
    stats, seen = scan(addresses, neighbors=lambda: table, sleep=slept.append, neighbor_wait_s=wait)
    assert stats.phase == "done" and not seen
    assert sum(slept) == expected


@pytest.mark.parametrize("other", ["FAILED", "lladdr 02:00:00:00:00:06 STALE"])
@pytest.mark.parametrize("reverse", [False, True])
def test_live_neighbor_wins_on_two_interfaces(other, reverse):
    lines = [f"{IP} dev eth0 lladdr {MAC} REACHABLE", f"{IP} dev wlan0 {other}"]
    if reverse:
        lines.reverse()
    assert netscan.parse_neighbors("\n".join(lines))[IP] == (MAC, "REACHABLE")
