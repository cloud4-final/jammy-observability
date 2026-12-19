#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 5 ]]; then
  printf 'Usage: %s SITE_A_ADMIN_KUBECONFIG SITE_A_API_URL SITE_B_ADMIN_KUBECONFIG SITE_B_API_URL OUTPUT\n' "$0" >&2
  exit 2
fi

for server in "$2" "$4"; do
  if [[ ! $server =~ ^https://[a-zA-Z0-9.:-]+$ ]]; then
    printf 'Expected an HTTPS API URL with an address or hostname and optional port.\n' >&2
    exit 2
  fi
done

output_dir=$(cd -- "$(dirname -- "$5")" && pwd -P)
hub_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ "$output_dir/" == "$hub_dir/"* || -d $5 ]]; then
  printf 'Choose an output file outside hub/.\n' >&2
  exit 2
fi

read_credentials() {
  local credentials encoded_token
  credentials=$(kubectl --kubeconfig "$1" -n headlamp-access get secret headlamp-viewer-token \
    -o 'jsonpath={.data.token}{"\n"}{.data.ca\.crt}')
  encoded_token=${credentials%%$'\n'*}
  ca=${credentials#*$'\n'}
  if [[ $credentials != *$'\n'* || -z $encoded_token || -z $ca ]]; then
    printf 'The service-account token Secret is missing data.token or data.ca.crt.\n' >&2
    return 1
  fi

  if ! token=$(printf '%s' "$encoded_token" | base64 -d) ||
    [[ ! $token =~ ^[A-Za-z0-9._-]+$ || ! $ca =~ ^[A-Za-z0-9+/=]+$ ]]; then
    printf 'The service-account token Secret has invalid data.\n' >&2
    return 1
  fi
}

read_credentials "$1"
token_a=$token
ca_a=$ca
read_credentials "$3"

umask 077
tmp=$(mktemp "$output_dir/.kubeconfig.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp" <<CONFIG
apiVersion: v1
kind: Config
clusters:
- name: jammy-a
  cluster:
    server: "$2"
    certificate-authority-data: "$ca_a"
    tls-server-name: kubernetes
- name: jammy-b
  cluster:
    server: "$4"
    certificate-authority-data: "$ca"
    tls-server-name: kubernetes
users:
- name: jammy-a
  user:
    token: "$token_a"
- name: jammy-b
  user:
    token: "$token"
contexts:
- name: jammy-a
  context:
    cluster: jammy-a
    user: jammy-a
- name: jammy-b
  context:
    cluster: jammy-b
    user: jammy-b
current-context: jammy-a
CONFIG
mv -f -- "$tmp" "$5"
