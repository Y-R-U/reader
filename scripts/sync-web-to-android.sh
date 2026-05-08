#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/web/"
DST="$ROOT/android/app/src/main/assets/reader/"

mkdir -p "$DST"
rsync -a --delete \
  --exclude "downloads/" \
  "$SRC" "$DST"

echo "Synced web/ to android/app/src/main/assets/reader/"
