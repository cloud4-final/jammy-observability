import json
from pathlib import Path


NETWORK_DASHBOARD = (
    Path(__file__).resolve().parents[1]
    / "hub/grafana/dashboards/04. Infrastructure/network-paths.json"
)


def test_network_paths_dashboard_has_site_selector_and_panels():
    dashboard = json.loads(NETWORK_DASHBOARD.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "jammy-network-paths"
    variables = dashboard.get("templating", {}).get("list", [])
    assert any(variable.get("name") == "site" for variable in variables)
    assert dashboard.get("panels")
