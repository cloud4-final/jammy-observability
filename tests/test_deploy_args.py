import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_SH = REPO_ROOT / "hub" / "deploy.sh"


def run_deploy(args, env=None, cwd=REPO_ROOT):
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    cmd = ["bash", str(DEPLOY_SH)] + args
    return subprocess.run(cmd, capture_output=True, text=True, env=full_env, cwd=cwd)


def parse_plan(stdout: str) -> dict:
    plan = {}
    for line in stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            plan[k.strip()] = v.strip()
    return plan


def test_deploy_print_plan():
    res = run_deploy(["--print-plan"])
    assert res.returncode == 0
    plan = parse_plan(res.stdout)
    assert plan == {"HOST": "jammy-obs", "SSH_USER": plan["SSH_USER"]}


def test_deploy_missing_option_arguments():
    for opt in ["--host", "--ssh-user"]:
        res = run_deploy([opt])
        assert res.returncode == 2, f"Option {opt} without argument should exit with 2"
        assert f"Error: {opt} requires an argument" in res.stderr
        assert "Usage: deploy.sh" in res.stderr


def test_deploy_unknown_option():
    res = run_deploy(["--invalid-flag"])
    assert res.returncode == 2
    assert "Error: Unknown option '--invalid-flag'" in res.stderr
    assert "Usage: deploy.sh" in res.stderr
