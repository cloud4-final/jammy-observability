import json
import re
import shutil
import subprocess
import sys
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
    assert len(dashboards) == 15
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


OVERVIEW_TITLES = {
    "jammy-fleet-overview": "01-1. Fleet Overview (전체 현황)",
    "jammy-fleet-components": "01-2. Fleet Components (구성요소 생존)",
    "jammy-dr-ha": "01-3. Fleet DR·HA (재해복구 상태)",
    "jammy-service-health": "01-4. Service Health (서비스 상태)",
    "jammy-infra-optimal": "01-5. Infra Health (인프라 상태)",
    "jammy-operator-overview": "01-6. 운영자 상황판 · 수신과 저장",
}
NAV_ORDER = ["jammy-fleet-overview", "jammy-fleet-components", "jammy-dr-ha", "jammy-service-health",
             "jammy-infra-optimal", "jammy-workload-detail"]


def test_overview_titles_and_nav_order():
    by_uid = {d["uid"]: d for _, d in _load_dashboards()}
    for uid, title in OVERVIEW_TITLES.items():
        assert by_uid[uid]["title"] == title
    for uid in NAV_ORDER:
        linked = [re.search(r"/d/([^/]+)/", link["url"]).group(1) for link in by_uid[uid]["links"]]
        assert linked == [u for u in NAV_ORDER if u != uid], uid


def test_dashboard_panel_queries_within_size_limit():
    for path, dashboard in _load_dashboards():
        for panel in _panels(dashboard.get("panels", [])):
            for target in panel.get("targets", []):
                expr = target.get("expr", "")
                size = len(expr.encode("utf-8"))
                assert size <= 15000, (path, panel.get("title"), target.get("refId"), size)


def test_dashboard_links_point_to_existing_dashboards():
    dashboards = _load_dashboards()
    uids = {dashboard["uid"] for _, dashboard in dashboards}
    for path, _ in dashboards:
        # "d", "<uid>" pairs are link targets built inside PromQL (label_replace).
        text = path.read_text(encoding="utf-8")
        linked = set(re.findall(r"/d/([a-z0-9-]+)", text)) | set(re.findall(r'\\"d\\", \\"(jammy-[a-z0-9-]+)', text))
        assert linked <= uids, (path, linked - uids)


def test_generator_output_matches_committed_dashboards(tmp_path):
    shutil.copytree(DASHBOARDS_DIR, tmp_path / "hub/grafana/dashboards")
    subprocess.run([sys.executable, str(REPO_ROOT / "tools/gen_dashboards.py"), str(tmp_path)],
                   check=True, capture_output=True)

    def snapshot(root):
        return {path.relative_to(root): path.read_text(encoding="utf-8") for path in root.rglob("*.json")}

    assert snapshot(tmp_path / "hub/grafana/dashboards") == snapshot(DASHBOARDS_DIR)
