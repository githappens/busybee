#!/usr/bin/env bash
# Puts the Tart release infra/vm/tart.json pins under this checkout's ignored
# build/host-tools/, where vmctl looks for it. Nothing is installed globally.
# Usage: install-tart.sh [checkout whose build/ to use; default this one]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "${1:-$here/../..}" && pwd)
pin() { python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$here/tart.json" "$1"; }
version=$(pin version)
dir=$root/build/host-tools/tart/$version
app=$dir/tart.app

if [ ! -d "$app" ]; then
  mkdir -p "$dir"
  work=$(mktemp -d "$dir/.install.XXXXXX")
  trap 'rm -rf "$work"' EXIT
  curl -fsSL -o "$work/tart.tar.gz" "$(pin url)"
  echo "$(pin sha256)  $work/tart.tar.gz" | shasum -a 256 -c -
  tar -xzf "$work/tart.tar.gz" -C "$work" tart.app
  codesign --verify --strict "$work/tart.app"
  mv "$work/tart.app" "$app"
fi
codesign --verify --strict "$app"
found=$("$app/Contents/MacOS/tart" --version)
[ "$found" = "$version" ] || { echo "install-tart.sh: $app reports $found, not $version" >&2; exit 1; }
echo "tart $version: $app/Contents/MacOS/tart"
