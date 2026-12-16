#!/usr/bin/env sh
# Assemble the installable plugin zip from an existing build and print its path.
set -eu

name=decky-manifest-downloader
version=$(node -p "require('./package.json').version")
out=out
stage="$out/$name"

test -f dist/index.js || { echo "dist/index.js is missing, run the build first" >&2; exit 1; }

rm -rf "$out"
mkdir -p "$stage/dist"
cp dist/index.js "$stage/dist/"
cp main.py cdp_client.py manifest_tools.py plugin.json package.json LICENSE README.md "$stage/"
(cd "$out" && zip -qr "$name-v$version.zip" "$name")
echo "$out/$name-v$version.zip"
