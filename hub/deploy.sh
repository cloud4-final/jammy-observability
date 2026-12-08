#!/usr/bin/env bash
# WARNING: step 3 runs `rsync -rl --checksum --delete` on hub/ and alerts/. Every file on the
# live host under stack/hub and stack/alerts that is NOT tracked in Git is deleted,
# including *.bak* backups (e.g. alertmanager.yml.bak_task15, rules.yml.bak*) and
# test rules such as alerts/zz-task15-test.yml.
#   - Always run `./hub/deploy.sh --check` first and read the "*deleting" lines.
#   - Never deploy while a live test window (e.g. S13) is running.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy.sh [OPTIONS]

Options:
  --host <hostname>       Target host DNS/IP (default: jammy-obs)
  --ssh-user <user>       SSH user for remote connection (default: yang or $SSH_USER)
  --check                 Show read-only rsync diffs for hub and alerts, then exit
  --print-plan            Print resolved deployment plan without connecting
  -h, --help              Show this help message
EOF
}

HOST="jammy-obs"
SSH_USER="${SSH_USER:-yang}"
PRINT_PLAN=false
CHECK=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)
      if [[ $# -lt 2 ]]; then
        echo "Error: --host requires an argument" >&2
        usage >&2
        exit 2
      fi
      HOST="$2"
      shift 2
      ;;
    --ssh-user)
      if [[ $# -lt 2 ]]; then
        echo "Error: --ssh-user requires an argument" >&2
        usage >&2
        exit 2
      fi
      SSH_USER="$2"
      shift 2
      ;;
    --print-plan)
      PRINT_PLAN=true
      shift
      ;;
    --check)
      CHECK=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REMOTE_USER="${SSH_USER}"
REMOTE_TARGET="${REMOTE_USER}@${HOST}"
STACK_ROOT="/opt/jammy-obs"

if [[ "${PRINT_PLAN}" == "true" ]]; then
  echo "HOST=${HOST}"
  echo "SSH_USER=${SSH_USER}"
  exit 0
fi

if [[ "${CHECK}" == "true" ]]; then
  echo "=== Read-only diff: local hub stack -> ${REMOTE_TARGET}:${STACK_ROOT}/stack/hub ==="
  rsync -rl --checksum --delete --exclude=/deploy.sh --dry-run --itemize-changes \
    "${REPO_ROOT}/hub/" "${REMOTE_TARGET}:${STACK_ROOT}/stack/hub/"
  echo "=== Read-only diff: local alerts -> ${REMOTE_TARGET}:${STACK_ROOT}/stack/alerts ==="
  rsync -rl --checksum --delete --dry-run --itemize-changes --exclude='*.test.yml' \
    "${REPO_ROOT}/alerts/" "${REMOTE_TARGET}:${STACK_ROOT}/stack/alerts/"
  exit 0
fi

echo "=== [1/5] Preparing remote directories on ${HOST} ==="
ssh "${REMOTE_TARGET}" bash -s -- "${STACK_ROOT}" << 'EOF'
set -euo pipefail
target_root="$1"
mkdir -p "${target_root}/stack/hub" \
         "${target_root}/stack/alerts" \
         "${target_root}/secrets" \
         "${target_root}/data/victoriametrics" \
         "${target_root}/data/vmagent" \
         "${target_root}/data/victorialogs" \
         "${target_root}/data/alloy" \
         "${target_root}/data/alertmanager" \
         "${target_root}/data/tempo" \
         "${target_root}/data/grafana"
# Clean up legacy paths from monorepo if present
rm -rf "${target_root}/stack/apps" "${target_root}/apps"
EOF

echo "=== [2/5] Checking secrets on ${HOST} ==="
ssh "${REMOTE_TARGET}" bash -s -- "${STACK_ROOT}" << 'EOF'
set -euo pipefail
target_root="$1"
secrets_dir="${target_root}/secrets"
chmod 700 "${secrets_dir}"

if [[ ! -f "${secrets_dir}/grafana_admin_password" ]]; then
  echo "Generating initial Grafana admin password..."
  openssl rand -base64 24 > "${secrets_dir}/grafana_admin_password"
  chmod 600 "${secrets_dir}/grafana_admin_password"
fi

webhook_file="${secrets_dir}/slack_webhook_url"
webhook_re='^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$'
if [[ ! -e "${webhook_file}" ]]; then
  echo "ERROR: ${webhook_file} is missing; alerts would not reach Slack #jammy-alerts." >&2
  echo "Create it on the hub host first (input is hidden):" >&2
  echo "  ssh -t <user>@<hub> 'umask 077; read -rsp \"Slack webhook URL: \" U; echo; printf \"%s\\n\" \"\$U\" > ${webhook_file}'" >&2
  exit 1
fi
if [[ -r "${webhook_file}" ]]; then
  # The whole file must be exactly one URL (one line, optional trailing newline).
  if [[ ! -s "${webhook_file}" ]] || [[ "$(wc -l < "${webhook_file}")" -gt 1 ]] || ! [[ "$(cat "${webhook_file}")" =~ ${webhook_re} ]]; then
    echo "ERROR: ${webhook_file} is not exactly one Slack Incoming Webhook URL." >&2
    exit 1
  fi
  if [[ -O "${webhook_file}" ]]; then chmod 600 "${webhook_file}"; fi
else
  echo "NOTE: ${webhook_file} is not readable by the deploy user; checking it from inside Alertmanager after start."
fi
EOF

echo "=== [3/5] Synchronizing stack configs to ${HOST} ==="
# DANGER: --delete removes every live file not tracked in Git (*.bak*, zz-*.yml test rules, ...).
# Run `--check` first. Do not deploy during a live test window.
# -rl --checksum (no -t/-p): files whose content matches live are left untouched (no mtime, mode or inode change).
# deploy.sh itself is not part of the live stack.
hub_changes="$(rsync -rl --checksum --delete --exclude=/deploy.sh --itemize-changes "${REPO_ROOT}/hub/" "${REMOTE_TARGET}:${STACK_ROOT}/stack/hub/")"
alert_changes="$(rsync -rl --checksum --delete --exclude='*.test.yml' --itemize-changes "${REPO_ROOT}/alerts/" "${REMOTE_TARGET}:${STACK_ROOT}/stack/alerts/")"
[[ -n "${hub_changes}${alert_changes}" ]] && printf '%s\n' "${hub_changes}" "${alert_changes}" | sed '/^$/d'

# `compose up -d` recreates only services whose compose definition changed. Mounted config
# files are not part of that, so restart the services whose config files changed.
restart_services=()
add_restart() {
  local svc
  for svc in ${restart_services[@]+"${restart_services[@]}"}; do [[ "${svc}" == "$1" ]] && return 0; done
  restart_services+=("$1")
}
[[ -n "${alert_changes}" ]] && add_restart vmalert
while IFS= read -r line; do
  [[ -z "${line}" ]] && continue
  # Itemized line: "<flags> <path>" (flag width differs between rsync versions; "*deleting" pads with spaces).
  path="${line#* }"
  path="${path#"${path%%[! ]*}"}"
  case "${path}" in
    vmagent/*|prometheus/targets/*) add_restart vmagent ;;
    alertmanager/*) add_restart alertmanager ;;
    blackbox/*) add_restart blackbox ;;
    demo/*) add_restart alloy ;;
    tempo/*) add_restart tempo ;;
    grafana/provisioning/*) add_restart grafana ;;
  esac
done <<< "${hub_changes}"

echo "=== [4/5] Deploying Docker Compose stack on ${HOST} ==="
ssh "${REMOTE_TARGET}" bash -s -- "${STACK_ROOT}" << 'EOF'
set -euo pipefail
target_root="$1"
cd "${target_root}/stack/hub"
docker compose -f compose.yaml up -d --remove-orphans
EOF
if [[ ${#restart_services[@]} -gt 0 ]]; then
  echo "Restarting services with changed config files: ${restart_services[*]}"
  ssh "${REMOTE_TARGET}" bash -s -- "${STACK_ROOT}" "${restart_services[@]}" << 'EOF'
set -euo pipefail
target_root="$1"
shift
cd "${target_root}/stack/hub"
docker compose -f compose.yaml restart "$@"
EOF
fi

echo "=== Verifying Alertmanager can read the Slack webhook ==="
# Checked inside the running container, so it uses the real Alertmanager uid, directory and file permissions.
if ! ssh "${REMOTE_TARGET}" 'docker exec jammy-obs-alertmanager sh -c '"'"'f=/etc/alertmanager/secrets/slack_webhook_url; test -r "$f" && [ "$(wc -l < "$f")" -le 1 ] && grep -qE "^https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+$" "$f"'"'"''; then
  echo "ERROR: Alertmanager cannot read a valid Slack webhook at /etc/alertmanager/secrets/slack_webhook_url; fix owner/permissions of ${STACK_ROOT}/secrets for the Alertmanager uid (OBS_UID)." >&2
  exit 1
fi

echo "=== [5/5] Waiting for services to become healthy (up to 120s) ==="
DEADLINE=$((SECONDS + 120))
ALL_HEALTHY=false

while [[ ${SECONDS} -lt ${DEADLINE} ]]; do
  if ssh "${REMOTE_TARGET}" bash -s << 'EOF'
set -e
check_endpoint() {
  local url="$1"
  local code
  code=$(curl -s -o /dev/null -w "%{http_code}" -m 3 "$url" || echo "000")
  if [[ "$code" != "200" ]]; then
    return 1
  fi
  return 0
}

check_endpoint "http://127.0.0.1:8428/health" && \
check_endpoint "http://127.0.0.1:8880/health" && \
check_endpoint "http://127.0.0.1:9093/-/ready" && \
check_endpoint "http://127.0.0.1:3200/ready" && \
check_endpoint "http://127.0.0.1:3000/api/health" && \
check_endpoint "http://127.0.0.1:9115/-/healthy" || exit 1
EOF
  then
    ALL_HEALTHY=true
    break
  fi
  echo "Waiting for services... (${SECONDS}s elapsed)"
  sleep 3
done

if [[ "${ALL_HEALTHY}" != "true" ]]; then
  echo "ERROR: Stack health check timed out after 120 seconds." >&2
  exit 1
fi

echo "✅ Central Observability Hub deployed and verified healthy on ${HOST}."
