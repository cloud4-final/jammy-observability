#!/usr/bin/env bash
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

git clone --quiet --depth 1 --branch flux-0.8.0 https://github.com/headlamp-k8s/plugins "$work/plugins"
if [[ $(git -C "$work/plugins" rev-parse HEAD) != 9bc9422cda7cbf86027057e8f0381f6279dec57d ]]; then
  printf 'Unexpected flux-0.8.0 commit.\n' >&2
  exit 1
fi
git -C "$work/plugins" apply "$here/flux-map.patch"

docker run --rm -v "$work/plugins/flux:/src" -w /src node:22.20.0-alpine \
  sh -ec 'npm ci --no-audit --no-fund && npm run tsc && npm run lint && npm run test && npm run build'

install -d "$here/plugins/flux"
rm -rf -- "$here/plugins/flux/locales"
cp -R "$work/plugins/flux/dist/." "$work/plugins/flux/package.json" "$here/plugins/flux/"
cp "$work/plugins/LICENSE" "$here/plugins/flux/"
