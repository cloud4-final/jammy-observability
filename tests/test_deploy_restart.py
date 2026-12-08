import os
import stat
import subprocess
from pathlib import Path

DEPLOY_SH = Path(__file__).resolve().parents[1] / "hub" / "deploy.sh"


def _shim(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def run_deploy(tmp_path, hub_lines, alert_lines):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ssh.log"
    (tmp_path / "hub.out").write_text("".join(f"{l}\n" for l in hub_lines), encoding="utf-8")
    (tmp_path / "alerts.out").write_text("".join(f"{l}\n" for l in alert_lines), encoding="utf-8")
    # Fake rsync prints the itemized changes for the tree it is asked to sync.
    _shim(bin_dir / "rsync", f'''for a in "$@"; do
  case "$a" in */hub/) cat "{tmp_path}/hub.out"; exit 0 ;; */alerts/) cat "{tmp_path}/alerts.out"; exit 0 ;; esac
done
''')
    # Fake ssh records each remote command line and its script, then succeeds.
    _shim(bin_dir / "ssh", f'''{{ echo "ARGS: $*"; cat 2>/dev/null || true; }} >> "{log}"
exit 0
''')
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    res = subprocess.run(["bash", str(DEPLOY_SH)], capture_output=True, text=True, env=env)
    return res, log.read_text(encoding="utf-8")


def test_no_changes_restarts_nothing(tmp_path):
    res, log = run_deploy(tmp_path, [], [])
    assert res.returncode == 0, res.stderr
    assert "compose.yaml restart" not in log
    assert "Restarting services" not in res.stdout


def test_changed_config_files_restart_only_their_services(tmp_path):
    res, log = run_deploy(
        tmp_path,
        [
            ">fc...... vmagent/scrape.yml",
            ">fc...... grafana/dashboards/01. Overview/fleet-overview.json",
            ">fc...... README.md",
            "*deleting   blackbox/old.yml",
        ],
        [">fc...... rules.yml"],
    )
    assert res.returncode == 0, res.stderr
    assert "Restarting services with changed config files: vmalert vmagent blackbox" in res.stdout
    restart_args = [l for l in log.splitlines() if l.startswith("ARGS:") and " vmalert" in l]
    assert restart_args and restart_args[0].endswith("/opt/jammy-obs vmalert vmagent blackbox")
