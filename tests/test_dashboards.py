import json
import re
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS_DIR = REPO_ROOT / "hub" / "grafana" / "dashboards"
DATASOURCES_YAML = REPO_ROOT / "hub" / "grafana" / "provisioning" / "datasources" / "datasources.yaml"


def _load_dashboards():
    return [(path, json.loads(path.read_text(encoding="utf-8"))) for path in sorted(DASHBOARDS_DIR.rglob("*.json"))]


def _panels(panels):
    for panel in panels:
        yield panel
        yield from _panels(panel.get("panels", []))


def test_live_dashboard_set_has_unique_uids():
    dashboards = _load_dashboards()
    assert len(dashboards) == 17
    uids = [dashboard.get("uid") for _, dashboard in dashboards]
    assert all(uids)
    assert len(uids) == len(set(uids))


def test_dashboard_datasources_exist_in_provisioning():
    configured = {
        source["uid"]
        for source in yaml.safe_load(DATASOURCES_YAML.read_text(encoding="utf-8"))["datasources"]
    }
    for path, dashboard in _load_dashboards():
        for panel in _panels(dashboard.get("panels", [])):
            for target in panel.get("targets", []):
                source = target.get("datasource", panel.get("datasource", {}))
                uid = source.get("uid") if isinstance(source, dict) else source
                if uid and uid != "-- Grafana --":
                    assert uid in configured, (path, panel.get("title"), uid)


def test_dashboard_variables_have_valid_defaults_and_references():
    for path, dashboard in _load_dashboards():
        variables = dashboard.get("templating", {}).get("list", [])
        names = {variable.get("name") for variable in variables}
        for variable in variables:
            name = variable.get("name")
            assert variable.get("current", {}).get("value") not in (None, ""), (path, name)
            if variable.get("type") == "query":
                query = variable.get("query", "")
                query = query.get("query", "") if isinstance(query, dict) else str(query)
                assert not re.search(r'=~""|!~""', query), (path, name, query)
        for panel in _panels(dashboard.get("panels", [])):
            strings = [panel.get("title", "")]
            strings.extend(target.get("expr", "") for target in panel.get("targets", []))
            for string in strings:
                for name in re.findall(r"\$([a-zA-Z_][a-zA-Z_0-9]*)", string):
                    assert name.startswith("__") or name in names, (path, name, string)


def test_dashboard_json_has_no_private_ip_literals():
    ipv4_pattern = re.compile(
        r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
    )
    for path, _ in _load_dashboards():
        matches = ipv4_pattern.findall(path.read_text(encoding="utf-8"))
        assert not matches, (path, matches)


def test_vmagent_blackbox_job_sets_target_site():
    scrape_file = REPO_ROOT / "hub" / "vmagent" / "scrape.yml"
    scrape_config = yaml.safe_load(scrape_file.read_text(encoding="utf-8"))
    blackbox = next(job for job in scrape_config["scrape_configs"] if job["job_name"] == "blackbox_path")
    assert any(rule.get("target_label") == "target_site" for rule in blackbox.get("relabel_configs", []))
