import base64
import datetime
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

HUB = Path(__file__).resolve().parents[1] / "hub"


@pytest.mark.parametrize("failure", [None, "missing", "down"])
def test_smoke_targets(tmp_path, failure):
    config = yaml.safe_load((HUB / "vmagent/scrape.yml").read_text())
    targets = []
    for job in config["scrape_configs"]:
        groups = list(job.get("static_configs", []))
        for discovery in job.get("file_sd_configs", []):
            for filename in discovery["files"]:
                groups.extend(yaml.safe_load((HUB / "prometheus" / filename).read_text()))
        for group in groups:
            for address in group["targets"]:
                targets.append({
                    "scrapePool": job["job_name"],
                    "discoveredLabels": {"__address__": address},
                    "health": "up",
                })
    path_target = next(target for target in targets if target["scrapePool"] == "blackbox_path")
    if failure == "missing":
        targets.remove(path_target)
    elif failure == "down":
        path_target["health"] = "down"

    (tmp_path / "smoke.sh").write_text((HUB / "smoke.sh").read_text())
    (tmp_path / "check_dashboards.sh").write_text("echo 'Dashboard check reached'\n")
    (tmp_path / "targets.json").write_text(json.dumps({
        "status": "success", "data": {"activeTargets": targets}
    }))
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/bash\ncase "${!#}" in */api/v1/targets) cat "$(dirname "$0")/targets.json";; esac\n'
    )
    curl.chmod(0o755)
    result = subprocess.run(
        ["bash", str(tmp_path / "smoke.sh")],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=10,
    )
    if failure:
        assert result.returncode == 1
        assert f"{failure}: blackbox_path {path_target['discoveredLabels']['__address__']}" in result.stderr
        assert "Dashboard check reached" not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert f"{len(targets)} expected, {len(targets)} active" in result.stdout
        assert "Dashboard check reached" in result.stdout


@pytest.mark.parametrize("failure", [None, "redirect", "folder", "logs", "metrics", "replay"])
def test_dashboard_live_checks(tmp_path, failure):
    dashboards = {
        d["uid"]: (d, path.parent.name)
        for path in (HUB / "grafana/dashboards").glob("*/*.json")
        for d in [json.loads(path.read_text())]
    }
    requests = []
    replay_start = int(datetime.datetime.fromisoformat(
        dashboards["jammy-exp-compare"][0]["time"]["from"].replace("Z", "+00:00")
    ).timestamp())

    class API(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            requests.append((url.path, params))
            if url.path == "/api/search":
                auth = base64.b64encode(b"admin:fixture-password").decode()
                assert self.headers.get("Authorization") == f"Basic {auth}"
                if failure == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{self.server.server_port}/redirected")
                    self.end_headers()
                    return
                body = [{"uid": uid} for uid in dashboards]
            elif url.path == "/api/folders":
                body = [{"title": title} for title in sorted({f for _, f in dashboards.values()})]
            elif url.path.startswith("/api/dashboards/uid/"):
                dashboard, folder = dashboards[url.path.rsplit("/", 1)[-1]]
                if failure == "folder" and dashboard["uid"] == "jammy-exp-compare":
                    folder = "01. Overview"
                body = {"dashboard": dashboard, "meta": {"folderTitle": folder}}
            elif url.path.endswith("/values"):
                historic = params.get("start") == [str(replay_start)]
                body = {"status": "success", "data": [] if historic else ["fixture"]}
            elif url.path == "/select/logsql/query":
                self.send_response(200)
                self.end_headers()
                if failure != "logs" and params["query"] == ["*"]:
                    self.wfile.write(b'{"_msg":"fixture"}\n')
                return
            else:
                rows = [] if failure == "metrics" else [{"value": [0, "1"]}]
                body = {"status": "success", "data": {"result": rows}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_):
            pass

    (tmp_path / "grafana_admin_password").write_text("fixture-password\n")
    python = tmp_path / "python3"
    python.write_text(
        '#!/bin/bash\n'
        'for arg in "$@"; do [[ "$arg" == fixture-password ]] && exit 99; done\n'
        '[[ ${ADMIN_PASSWORD+x} == x ]] && exit 99\n'
        'exec "$PYTHON_REAL" "$@"\n'
    )
    python.chmod(0o755)
    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            result = subprocess.run(
                ["bash", str(HUB / "check_dashboards.sh"),
                 "--grafana-url", url, "--prometheus-url", url, "--vlogs-url", url,
                 "--secrets-dir", str(tmp_path), *(["--check-replay"] if failure == "replay" else [])],
                env={
                    **os.environ,
                    "ADMIN_USER": "admin",
                    "ADMIN_PASSWORD": "fixture-password" if failure == "redirect" else "",
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "PYTHON_REAL": sys.executable,
                },
                capture_output=True, text=True, timeout=15,
            )
        finally:
            server.shutdown()
            thread.join()

    if failure:
        expected = {
            "redirect": "HTTP Error 302",
            "folder": "jammy-exp-compare: expected folder",
            "logs": "no logs in the last hour",
            "metrics": "no healthy vmagent sample in the last 2 minutes",
            "replay": "jammy-exp-compare: variable $run_id returned 0 values",
        }
        assert result.returncode == 1
        assert expected[failure] in result.stderr
        assert not any(path == "/redirected" for path, _ in requests)
    else:
        assert result.returncode == 0, result.stderr
        log_queries = [params for path, params in requests if path == "/select/logsql/query"]
        assert log_queries and all("start" in params and "end" in params for params in log_queries)
