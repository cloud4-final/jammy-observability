from pathlib import Path


DEPLOY_SH = Path(__file__).resolve().parents[1] / "hub" / "deploy.sh"


def test_check_mode_diffs_both_sync_trees_before_deployment():
    script = DEPLOY_SH.read_text(encoding="utf-8")
    check_start = script.index('if [[ "${CHECK}" == "true" ]]')
    deploy_start = script.index('echo "=== [1/5] Preparing remote directories')
    check_block = script[check_start:deploy_start]

    assert "--dry-run" in check_block
    assert "--itemize-changes" in check_block
    assert '"${REPO_ROOT}/hub/"' in check_block
    assert '"${REPO_ROOT}/alerts/"' in check_block
    assert check_block.index("rsync") < check_block.rindex("exit 0")
    assert check_start < deploy_start
