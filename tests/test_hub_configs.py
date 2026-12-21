import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
HUB_DIR = REPO_ROOT / "hub"
COMPOSE_PATH = HUB_DIR / "compose.yaml"
VMAGENT_YML = HUB_DIR / "vmagent" / "scrape.yml"
PATHS_YML = HUB_DIR / "prometheus" / "targets" / "paths.yml"
ALERTMANAGER_YML = HUB_DIR / "alertmanager" / "alertmanager.yml"
DATASOURCES_YAML = (
    HUB_DIR / "grafana" / "provisioning" / "datasources" / "datasources.yaml"
)
DASHBOARD_JSON = HUB_DIR / "grafana" / "dashboards" / "02. 상세 분석" / "resource-use.json"


def test_vmagent_remote_write_enabled():
    assert COMPOSE_PATH.exists()
    with open(COMPOSE_PATH, "r", encoding="utf-8") as f:
        compose = yaml.safe_load(f)
    vmagent_svc = compose.get("services", {}).get("vmagent", {})
    command = vmagent_svc.get("command", [])
    if isinstance(command, str):
        command = command.split()
    assert any(arg.startswith("-remoteWrite.url=") for arg in command), (
        "vmagent command does not configure remote write"
    )


def test_blackbox_jobs_use_file_sd_with_vantage():
    assert VMAGENT_YML.exists()
    with open(VMAGENT_YML, "r", encoding="utf-8") as f:
        scrape_cfg = yaml.safe_load(f)
    scrape_configs = {
        job["job_name"]: job for job in scrape_cfg.get("scrape_configs", [])
    }
    # One ICMP job probes every host; the old A-only blackbox_icmp job is gone.
    assert "blackbox_path" in scrape_configs, (
        "blackbox_path job missing in vmagent scrape config"
    )
    assert "blackbox_icmp" not in scrape_configs, (
        "blackbox_icmp should be absent: blackbox_path probes the same hosts"
    )
    assert "blackbox_ssh" not in scrape_configs, (
        "blackbox_ssh should be absent from vmagent scrape config"
    )

    job = scrape_configs["blackbox_path"]
    file_sds = job.get("file_sd_configs", [])
    files = [f for sd in file_sds for f in sd.get("files", [])]
    assert any("targets/paths.yml" in f for f in files), (
        "blackbox_path does not reference targets/paths.yml in file_sd_configs"
    )
    relabel = job.get("relabel_configs", [])
    vantage_set = any(
        r.get("target_label") == "vantage" and r.get("replacement") == "jammy-obs"
        for r in relabel
    )
    assert vantage_set, "blackbox_path relabel_configs does not set vantage=jammy-obs"


def test_vmagent_internal_targets_no_localhost():
    assert VMAGENT_YML.exists()
    content = VMAGENT_YML.read_text(encoding="utf-8")
    assert "localhost" not in content, (
        "vmagent scrape config should use '127.0.0.1' instead of 'localhost' for local targets"
    )


def test_readme_requirements():
    readme_path = HUB_DIR / "README.md"
    assert readme_path.exists()
    readme_text = readme_path.read_text(encoding="utf-8")

    # Item 7: Grafana SSH tunneling
    assert "ssh -L 3000:127.0.0.1:3000 yang@jammy-obs" in readme_text, (
        "README missing Grafana SSH tunnel command: 'ssh -L 3000:127.0.0.1:3000 yang@jammy-obs'"
    )




def test_path_probe_targets_cover_every_host():
    assert PATHS_YML.exists()
    with open(PATHS_YML, "r", encoding="utf-8") as f:
        paths_cfg = yaml.safe_load(f)
    assert isinstance(paths_cfg, list)

    sites_found = set()
    targets_found = set()
    for entry in paths_cfg:
        labels = entry.get("labels", {})
        if "site" in labels:
            sites_found.add(labels["site"])
        for t in entry.get("targets", []):
            targets_found.add(t)

    # SiteProbeDown reads these probes, so the B hosts must be here as well as the A hosts.
    assert sites_found == {"jammy-main", "jammy-a1", "jammy-a2", "jammy-b1", "jammy-b2"}, (
        f"Sites mismatch: {sites_found}"
    )
    assert targets_found == {
        "100.105.186.89", "100.79.12.79", "100.111.251.123", "100.75.178.67", "100.66.19.28",
    }


def test_alertmanager_slack_uses_file():
    with open(ALERTMANAGER_YML, "r", encoding="utf-8") as f:
        am_cfg = yaml.safe_load(f)
    receivers = {r["name"]: r for r in am_cfg.get("receivers", [])}
    assert am_cfg["route"]["receiver"] == "slack-jammy-alerts"
    for name in ("slack-jammy-alerts", "slack-jammy-alerts-critical"):
        cfgs = receivers[name].get("slack_configs", [])
        assert cfgs, f"{name} has no slack_configs"
        for cfg in cfgs:
            assert cfg.get("api_url_file") == "/etc/alertmanager/secrets/slack_webhook_url"
            assert "api_url" not in cfg, "webhook URL must not be inlined"
            assert cfg.get("send_resolved") is True
    critical = [r for r in am_cfg["route"]["routes"] if "severity = critical" in r.get("matchers", [])]
    assert critical and critical[0]["receiver"] == "slack-jammy-alerts-critical"
    assert "discord" not in open(ALERTMANAGER_YML, encoding="utf-8").read()


def test_datasource_uids():
    assert DATASOURCES_YAML.exists()
    with open(DATASOURCES_YAML, "r", encoding="utf-8") as f:
        ds_cfg = yaml.safe_load(f)
    datasources = ds_cfg.get("datasources", [])
    uids = {ds.get("uid") for ds in datasources}
    expected_uids = {"prometheus", "victorialogs", "tempo", "alertmanager"}
    assert expected_uids.issubset(uids), f"Missing datasources: {expected_uids - uids}"


def test_dashboard_has_site_variable_and_no_ips():
    assert DASHBOARD_JSON.exists()
    with open(DASHBOARD_JSON, "r", encoding="utf-8") as f:
        dashboard = json.load(f)

    assert dashboard.get("uid") == "jammy-workload-detail", (
        f"Unexpected dashboard uid {dashboard.get('uid')}"
    )

    variables = dashboard.get("templating", {}).get("list", [])
    site_var = next((v for v in variables if v.get("name") == "site"), None)
    assert site_var is not None, "Dashboard missing 'site' variable"
    query = site_var.get("query", "")
    if isinstance(query, dict):
        query = query.get("query", "")
    assert all(host in query for host in ("jammy-main", "jammy-b1", "jammy-obs")), (
        f"Unexpected site query: {query}"
    )

    dashboard_text = json.dumps(dashboard)
    ipv4_pattern = re.compile(
        r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
    )
    matches = ipv4_pattern.findall(dashboard_text)
    assert not matches, f"Dashboard contains forbidden IP literals: {matches}"


def test_rules_use_vantage_filter():
    rules_file = REPO_ROOT / "alerts" / "rules.yml"
    assert rules_file.exists()
    with open(rules_file, "r", encoding="utf-8") as f:
        rules_cfg = yaml.safe_load(f)

    alerts = {}
    for group in rules_cfg.get("groups", []):
        for r in group.get("rules", []):
            if "alert" in r:
                alerts[r["alert"]] = r.get("expr", "").strip()

    assert 'vantage=""' in alerts.get("InstanceDown", ""), (
        f"InstanceDown expr missing vantage=\"\": {alerts.get('InstanceDown')}"
    )
    assert 'vantage=""' in alerts.get(
        "SiteNetworkPartition", ""
    ), f"SiteNetworkPartition expr missing vantage=\"\": {alerts.get('SiteNetworkPartition')}"
    assert (
        'up{vantage=""}'
        in alerts.get("SiteTelemetryMissing", "")
    ), f"SiteTelemetryMissing expr missing vantage=\"\": {alerts.get('SiteTelemetryMissing')}"

def test_alertmanager_groups_by_alertname_and_site():
    with open(ALERTMANAGER_YML, "r", encoding="utf-8") as f:
        am_cfg = yaml.safe_load(f)
    assert {"alertname", "site"}.issubset(am_cfg["route"]["group_by"])
    assert am_cfg["route"]["group_wait"] == "5s"
    assert am_cfg["route"]["group_interval"] == "30s"


def test_alertmanager_area_routes_and_deadman_webhook():
    with open(ALERTMANAGER_YML, "r", encoding="utf-8") as f:
        am_cfg = yaml.safe_load(f)
    routes = am_cfg["route"]["routes"]
    watchdog = next(route for route in routes if "alertname = Watchdog" in route.get("matchers", []))
    area_route = next(route for route in routes if any("area =~" in matcher for matcher in route.get("matchers", [])))
    assert routes.index(watchdog) < routes.index(area_route)
    assert watchdog["receiver"] == "deadmans-switch"
    assert watchdog["group_wait"] == "0s"
    assert watchdog["group_interval"] == "1m"
    assert watchdog["repeat_interval"] == "5m"
    assert watchdog.get("continue", False) is False
    assert area_route["group_by"] == ["alertname", "area", "namespace", "site"]
    assert "group_wait" not in area_route
    assert "group_interval" not in area_route
    children = {child["matchers"][0]: child["receiver"] for child in area_route["routes"]}
    backlog_route = next(child for child in area_route["routes"] if child["matchers"] == ["alertname = JetStreamRawBacklogHigh"])
    assert backlog_route["group_by"] == ["alertname", "area", "site", "stream_name"]
    assert "group_wait" not in backlog_route
    raw_b_pending_route = next(child for child in area_route["routes"] if child["matchers"] == ["alertname = JetStreamRawBPending"])
    assert raw_b_pending_route["group_by"] == ["alertname", "area", "site", "stream_name"]
    assert raw_b_pending_route["repeat_interval"] == "24h"
    assert children == {
        "alertname = JetStreamRawBacklogHigh": "slack-jammy-alerts",
        "alertname = JetStreamRawMetricsMissing": "slack-jammy-alerts",
        "alertname = JetStreamRawBPending": "slack-jammy-alerts",
        "severity = critical": "slack-jammy-alerts-critical",
        "severity = warning": "slack-jammy-alerts",
    }
    deadman = next(receiver for receiver in am_cfg["receivers"] if receiver["name"] == "deadmans-switch")
    assert deadman["webhook_configs"] == [{
        "url_file": "/etc/alertmanager/secrets/aws_watchdog_url",
        "http_config": {"authorization": {
            "type": "Bearer",
            "credentials_file": "/etc/alertmanager/secrets/aws_watchdog_token",
        }},
        "send_resolved": False,
        "max_alerts": 1,
    }]


def test_postgres_replication_rules_have_db_area_and_correct_slot_metric():
    rules_file = REPO_ROOT / "alerts" / "rules.yml"
    rules_cfg = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
    group = next(group for group in rules_cfg["groups"] if group["name"] == "postgres_replication")
    alerts = [rule for rule in group["rules"] if "alert" in rule]
    assert alerts
    assert all(rule.get("labels", {}).get("area") == "db" for rule in alerts)
    slot_rule = next(rule for rule in alerts if rule["alert"] == "ReplicationSlotInactive")
    assert "pg_replication_slots_slot_is_active" in slot_rule["expr"]
    assert "pg_replication_slot_slot_is_active" not in slot_rule["expr"]


def test_deploy_refuses_missing_slack_webhook():
    script = (Path(__file__).resolve().parents[1] / "hub" / "deploy.sh").read_text(encoding="utf-8")
    assert "PLACEHOLDER" not in script, "deploy must not write a placeholder webhook"
    assert "hooks\\.slack\\.com/services/" in script


def test_deploy_checks_webhook_from_inside_alertmanager():
    script = (Path(__file__).resolve().parents[1] / "hub" / "deploy.sh").read_text(encoding="utf-8")
    assert "docker exec jammy-obs-alertmanager" in script
    assert 'id -u' not in script, "deploy must not require the SSH user uid to match OBS_UID"


def test_inhibit_rules_scope_collection_gaps_and_severity_to_same_source():
    rules = yaml.safe_load(ALERTMANAGER_YML.read_text(encoding="utf-8"))["inhibit_rules"]
    collection_rules = [
        rule for rule in rules if rule["source_matchers"] == ["alertname = ClusterMetricsMissing"]
    ]
    assert collection_rules == [{
        "source_matchers": ["alertname = ClusterMetricsMissing"],
        "target_matchers": ["alertname = SiteMetricsStale"],
        "equal": ["site", "target", "job"],
    }]

    severity_rule = next(rule for rule in rules if rule["source_matchers"] == ["severity = critical"])
    assert severity_rule["target_matchers"] == ["severity = warning"]
    assert set(severity_rule["equal"]) == {"site", "instance", "alertname"}
