#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export COPYFILE_DISABLE=1
git_hash=$(git rev-parse --short=8 HEAD)
version=$(awk '$1=="version" {print $3}' manifest)
platform=$(awk '$1=="platform" {print $3}' manifest)
source packaging/format-tools.sh
if [[ ${1:-} != --reuse-tools ]]; then
  build_format_tools amd64
fi
mkdir -p dist
stage=$(mktemp -d "$PWD/dist/package.XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
cp -R app cmd config manifest ICON.PNG ICON_256.PNG LICENSE "$stage/"
stage_format_tools amd64 "$stage/app/compat"
mkdir -p "$stage/wizard"
find "$stage" -type f \( -name '*.pyc' -o -name .DS_Store \) -delete
(cd "$stage" && fnpack build)
mv "$stage"/*.fpk "dist/fn-smr-full-$version-$platform-$git_hash.fpk"
