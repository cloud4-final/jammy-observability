from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
ALERTS = ROOT / "alerts"


def _rules():
    found = {}
    counts = {}
    for path in sorted(ALERTS.glob("*.yml")):
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        for group in cfg["groups"]:
            for rule in group["rules"]:
                if "alert" in rule:
                    name = rule["alert"]
                    counts[name] = counts.get(name, 0) + 1
                    found[name] = rule
    # These alerts intentionally share a name across warning and critical rules.
    assert {name for name, count in counts.items() if count > 1} <= {
        "AirflowControlHistoryFallingBehind",
        "ArchiverSecondaryBacklogHigh",
        "DataVmDiskLow",
        "JetStreamRawBacklogHigh",
        "K3sCertificateExpiringSoon",
    }
    return found


def test_inventory_shapes_are_explicit_and_site_scoped():
    js = yaml.safe_load((ALERTS / "jetstream.yml").read_text(encoding="utf-8"))
    k3s = yaml.safe_load((ALERTS / "k3s.yml").read_text(encoding="utf-8"))
    js_expr = js["groups"][0]["rules"][0]["expr"]
    cp_expr = k3s["groups"][0]["rules"][0]["expr"]
    targets_expr = k3s["groups"][0]["rules"][1]["expr"]
    assert js_expr.count('"site", "jammy-a"') == 3
    assert js_expr.count('"site", "jammy-b"') == 1
    assert cp_expr.count('"site", "jammy-a"') == 3
    assert cp_expr.count('"site", "jammy-b"') == 1
    assert targets_expr.count('"target", "js-') == 4
    assert 'sum by (site)' in js["groups"][0]["rules"][2]["expr"]
    assert 'count by (site)' in js["groups"][0]["rules"][3]["expr"]
    assert 'unless on (site, target, job)' in k3s["groups"][0]["rules"][2]["expr"]


def test_k3s_covers_crashloop_and_expected_control_plane_nodes():
    rules = _rules()
    assert 'reason="CrashLoopBackOff"' in rules["PodCrashLoopBackOff"]["expr"]
    assert 'phase=~"Pending|Unknown|Failed"' in rules["PodNotStarted"]["expr"]
    assert 'unless on (site, node)' in rules["ControlPlaneNodeDown"]["expr"]
    assert 'timestamp(up' in rules["SiteMetricsStale"]["expr"]


def test_postgres_rule_metrics_preserve_site_and_count_physical_primaries():
    rules = _rules()
    assert 'pg_up{job="postgres"} == 0' in rules["PostgresDown"]["expr"]
    assert 'unless on (site)' in rules["PostgresMetricsMissing"]["expr"]
    assert rules["PostgresMetricsMissing"]["expr"].count('"site", "jammy-') == 2
    assert 'pg_stat_replication_pg_wal_lsn_diff{state="streaming"}' in rules["ReplicationLagHigh"]["expr"]
    assert 'pg_replication_slots_slot_is_active' in rules["ReplicationSlotInactive"]["expr"]
    assert 'count by (site)' in rules["MultiplePrimaries"]["expr"]
    assert 'group by (db_node)' in rules["MultiplePrimaries"]["expr"]
    assert 'unless on (site, db_node)' in rules["PostgresNodeMetricsMissing"]["expr"]
    assert all(rules[name]["labels"]["area"] == "db" for name in (
        "PostgresExporterDown", "PostgresMetricsMissing", "PostgresDown", "ReplicaNotStreaming",
        "ReplicationLagHigh", "ReplicationSlotInactive", "ReplicationSlotWalRetained",
        "MultiplePrimaries",
    ))


def test_alertmanager_groups_and_inhibits_require_site_match():
    cfg = yaml.safe_load((ROOT / "hub/alertmanager/alertmanager.yml").read_text(encoding="utf-8"))
    area = next(r for r in cfg["route"]["routes"] if any("area =~" in m for m in r.get("matchers", [])))
    assert "site" in area["group_by"]
    for alertname in ("JetStreamQuorumLost", "ClusterMetricsMissing"):
        rule = next(r for r in cfg["inhibit_rules"] if any(alertname in matcher for matcher in r.get("source_matchers", [])))
        assert "site" in rule["equal"]
    stale = next(r for r in cfg["inhibit_rules"] if any("SiteMetricsStale" in matcher for matcher in r.get("target_matchers", [])))
    assert {"site", "target", "job"}.issubset(stale["equal"])
