#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export COPYFILE_DISABLE=1
git_hash=$(git rev-parse --short=8 HEAD)
source packaging/format-tools.sh
mkdir -p work dist
if [[ ${1:-} != --reuse-tools ]]; then
  build_format_tools amd64 arm64
fi
export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld
export CARGO_PROFILE_RELEASE_STRIP=symbols
cargo build --manifest-path rs/Cargo.toml --release --locked --target x86_64-unknown-linux-musl --target aarch64-unknown-linux-musl
version=$(awk '$1=="version" {print $3}' manifest)
for platform in x86 arm; do
  if [[ $platform == x86 ]]; then arch=amd64; cpu=x86_64; else arch=arm64; cpu=aarch64; fi
  stage=$(mktemp -d "$PWD/work/package-$platform.XXXXXX")
  trap 'rm -rf -- "$stage"' EXIT
  mkdir -p "$stage"/{app/bin,app/compat,wizard}
  cp -R cmd config LICENSE ICON.PNG ICON_256.PNG "$stage/"
  sed "s/^platform .*/platform                   = $platform/" manifest >"$stage/manifest"
  cp -R app/www app/ui "$stage/app/"
  cp app/bin/*.py rs/target/$cpu-unknown-linux-musl/release/smr-manager "$stage/app/bin/"
  cp -R app/compat/{Makefile,COPYING.GPL,smr_sata.c,source} "work/artifacts/$arch/dmzadm" "$stage/app/compat/"
  [[ -x "$stage/app/compat/dmzadm" ]]
  stage_format_tools "$arch" "$stage/app/compat"
  (cd "$stage" && fnpack build)
  mv "$stage"/*.fpk "dist/fn-smr-lite-$version-$platform-$git_hash.fpk"
  rm -rf -- "$stage"
  trap - EXIT
done
