import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS = ROOT / 'hub/grafana/dashboards'


def test_dashboard_integrity():
    paths = sorted(DASHBOARDS.rglob('*.json'))
    assert len(paths) == 15
    sources = yaml.safe_load((ROOT / 'hub/grafana/provisioning/datasources/datasources.yaml').read_text(encoding='utf-8'))
    valid_uids = {item['uid'] for item in sources['datasources']}
    dashboard_uids = set()
    for path in paths:
        dashboard = json.loads(path.read_text(encoding='utf-8'))
        assert dashboard.get('uid')
        assert dashboard['uid'] not in dashboard_uids
        dashboard_uids.add(dashboard['uid'])
        variables = {v['name'] for v in dashboard.get('templating', {}).get('list', [])}
        ids = set()
        def check_panels(panels):
            for panel in panels:
                panel_id = panel.get('id')
                if panel_id is not None:
                    assert panel_id not in ids, (path, panel_id)
                    ids.add(panel_id)
                if panel.get('repeat'):
                    assert panel['repeat'] in variables, (path, panel['repeat'])
                strings = [panel.get('title', '')]
                for target in panel.get('targets', []):
                    datasource = target.get('datasource', panel.get('datasource', {}))
                    datasource_uid = datasource.get('uid') if isinstance(datasource, dict) else datasource
                    if datasource_uid and datasource_uid != '-- Grafana --':
                        assert datasource_uid in valid_uids, (path, panel.get('title'))
                    strings.append(target.get('expr', ''))
                for string in strings:
                    for name in re.findall(r'\$([a-zA-Z_][a-zA-Z_0-9]*)', string):
                        assert name.startswith('__') or name in variables, (path, name)
                check_panels(panel.get('panels', []))
        check_panels(dashboard.get('panels', []))


def test_host_node_queries_exclude_data_vm():
    for name in ('02. By Signal/signal-fleet-hosts.json', '03. By Server & Service/server-host-detail.json'):
        dashboard = json.loads((DASHBOARDS / name).read_text(encoding='utf-8'))
        def check(panels):
            for panel in panels:
                for target in panel.get('targets', []):
                    expr = target.get('expr', '')
                    for selector in re.findall(r'\bnode_[a-zA-Z0-9_]+\{([^}]*)\}', expr):
                        assert re.search(r'(?:^|,)\s*job="node"\s*(?:,|$)', selector), (name, panel.get('title'), expr)
                check(panel.get('panels', []))
        check(dashboard['panels'])
