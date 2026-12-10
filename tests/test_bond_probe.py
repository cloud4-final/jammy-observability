import subprocess
from pathlib import Path

import pytest

PROBE = Path(__file__).resolve().parents[1] / "hosts" / "bond-probe" / "jammy-bond-probe"


def _status(active, primary_up="up"):
    return f"""Ethernet Channel Bonding Driver: v6.8.0-149-generic

Bonding Mode: fault-tolerance (active-backup)
Primary Slave: eno1 (primary_reselect always)
Currently Active Slave: {active}
MII Status: up
ARP IP target/s (n.n.n.n form): 192.168.10.1, 192.168.20.1

Slave Interface: eno1
MII Status: {primary_up}
Link Failure Count: 2
Permanent HW addr: 02:00:00:00:00:01

Slave Interface: enx1
MII Status: up
Link Failure Count: 3
Permanent HW addr: 02:00:00:00:00:02
"""


def _run(tmp_path, content):
    if content is not None:
        (tmp_path / "bond0").write_text(content)
    out = tmp_path / "out.prom"
    subprocess.run(
        ["sh", str(PROBE), str(out), "bond0", "eno1"],
        check=True,
        env={"PATH": "/usr/bin:/bin", "BOND_PROC_DIR": str(tmp_path)},
    )
    assert out.stat().st_mode & 0o777 == 0o644
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("out")) == ["out.prom"]
    samples = dict(
        line.rsplit(" ", 1) for line in out.read_text().splitlines() if not line.startswith("#")
    )
    assert int(samples.pop('jammy_bond_probe_timestamp_seconds{bond="bond0"}')) > 0
    return samples


@pytest.mark.parametrize(
    "active, primary_up, label, is_primary, up",
    [
        ("eno1", "up", "eno1", "1", "1"),
        ("enx1", "down", "enx1", "0", "0"),
        ("None", "down", "none", "0", "0"),
    ],
)
def test_parses_bond_status(tmp_path, active, primary_up, label, is_primary, up):
    assert _run(tmp_path, _status(active, primary_up)) == {
        f'jammy_bond_active_is_primary{{bond="bond0",primary="eno1",active="{label}"}}': is_primary,
        'jammy_bond_slave_link_failures_total{bond="bond0",slave="eno1"}': "2",
        'jammy_bond_slave_link_failures_total{bond="bond0",slave="enx1"}': "3",
        'jammy_bond_slave_up{bond="bond0",slave="eno1"}': up,
        'jammy_bond_slave_up{bond="bond0",slave="enx1"}': "1",
        'jammy_bond_probe_success{bond="bond0"}': "1",
    }


@pytest.mark.parametrize(
    "content",
    [None, "", "garbage\n", _status("eno1").rsplit("Link Failure Count", 1)[0]],
    ids=["unreadable", "empty", "garbage", "truncated"],
)
def test_unparsable_reports_failure_without_primary_state(tmp_path, content):
    assert _run(tmp_path, content) == {'jammy_bond_probe_success{bond="bond0"}': "0"}
