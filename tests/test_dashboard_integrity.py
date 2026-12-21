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
    for name in ('02. 상세 분석/resource-use.json', '03. 심층 분석/server-hardware.json'):
        dashboard = json.loads((DASHBOARDS / name).read_text(encoding='utf-8'))
        def check(panels):
            for panel in panels:
                if panel.get('title', '').startswith('Data VM'):
                    continue
                for target in panel.get('targets', []):
                    expr = target.get('expr', '')
                    for selector in re.findall(r'\bnode_[a-zA-Z0-9_]+\{([^}]*)\}', expr):
                        assert re.search(r'(?:^|,)\s*job="node"\s*(?:,|$)', selector), (name, panel.get('title'), expr)
                check(panel.get('panels', []))
        check(dashboard['panels'])


def test_usage_over_request_groups_by_site():
    dashboard = json.loads((DASHBOARDS / '02. 상세 분석/resource-use.json').read_text(encoding='utf-8'))
    table = next(panel for panel in dashboard['panels'] if panel['type'] == 'table')
    targets = {target['refId']: target['expr'] for target in table['targets']}
    for ref in ('D', 'E'):
        assert targets[ref].count('sum by (site, pod, container)') == 2


def test_nats_memory_panels():
    dashboard = json.loads((DASHBOARDS / '02. 상세 분석/db-nats.json').read_text(encoding='utf-8'))
    panels = {panel.get('title'): panel for panel in dashboard['panels']}
    expected = {
        'nats-server 메모리 구성 (anon vs varz_mem vs GOMEMLIMIT)': ('node_memory_AnonPages_bytes', 'gnatsd_varz_mem', 'gnatsd_varz_gomemlimit'),
        'stream 저장량 증가 vs js 디스크 쓰기': ('deriv(jetstream_stream_total_bytes', 'node_disk_written_bytes_total'),
        'JetStream meta leader': ('gnatsd_varz_jetstream_meta_leader',),
    }
    for title, needles in expected.items():
        exprs = ' '.join(target['expr'] for target in panels[title]['targets'])
        for needle in needles:
            assert needle in exprs, (title, needle)
