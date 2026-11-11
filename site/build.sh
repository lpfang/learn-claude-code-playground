#!/bin/sh
# Build the teaching site = upstream web (unmodified copy) + our overlay + small patches (run tab, GitHub links).
#   site/build.sh [OUT_DIR]        default OUT_DIR: site/dist
# Needs: node/npm. Leaves upstream/ untouched; works in a scratch copy.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
UPSTREAM=${UPSTREAM_DIR:-$ROOT/upstream}
OUT=${1:-$ROOT/site/dist}
WORK=$ROOT/site/.build

rm -rf "$WORK"
mkdir -p "$WORK/repo"
# whole upstream repo: the web build reads chapters from ../sXX_*/
tar -C "$UPSTREAM" --exclude=./.git --exclude=./web/node_modules \
    --exclude=./web/.next --exclude=./web/out -cf - . | tar -C "$WORK/repo" -xf -

cp -R "$ROOT/site/overlay/." "$WORK/repo/web/"
for p in "$ROOT"/site/patches/*.patch; do
  echo "applying $(basename "$p")"
  patch -d "$WORK/repo/web" -p1 --forward < "$p"
done

cd "$WORK/repo/web"
npm ci --no-audit --no-fund
npm install --no-save --no-audit --no-fund @xterm/xterm@5.5.0 @xterm/addon-fit@0.10.0
npm run build

rm -rf "$OUT"
cp -R out "$OUT"
echo "site built -> $OUT"
