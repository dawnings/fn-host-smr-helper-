#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export COPYFILE_DISABLE=1
git_hash=$(git rev-parse --short=8 HEAD)
mkdir -p work/sources work/artifacts dist
if [[ ${1:-} != --reuse-tools ]]; then
  (
    cd work/sources
    cp ../../app/compat/source/dm-zoned-tools.tar.gz .
    [[ -f xfs.tar.xz ]] || curl -fL --retry 3 -o xfs.tar.xz https://cdn.kernel.org/pub/linux/utils/fs/xfs/xfsprogs/xfsprogs-6.15.0.tar.xz
    [[ -f zonefs.tar.gz ]] || curl -fL --retry 3 -o zonefs.tar.gz https://deb.debian.org/debian/pool/main/z/zonefs-tools/zonefs-tools_1.6.0.orig.tar.gz
    shasum -a 256 -c <<'HASH'
13b91f74beef8ad11137f7d9d71055573d91e961bc55bb0245956f69b84cd704  xfs.tar.xz
b6eaed83a873e254d448e24b524e3210d3d24ce6707e9f611d5a8ad8d11c1166  zonefs.tar.gz
HASH
  )
  for arch in amd64 arm64; do
    docker run --rm --platform linux/$arch -v "$PWD/work/sources:/sources:ro" \
      -v "$PWD/packaging/linux-tools.sh:/build.sh:ro" -v "$PWD/work/artifacts:/out" debian:bookworm-slim bash /build.sh
  done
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
  cp -R app/compat/{Makefile,COPYING.GPL,smr_sata.c,source} work/artifacts/$arch/. "$stage/app/compat/"
  for tool in dmzadm tools/{mkfs.ext4,mkfs.btrfs,mkfs.xfs,mkfs.f2fs,mkzonefs}; do
    [[ -x "$stage/app/compat/$tool" ]] || { echo "Missing $arch $tool" >&2; exit 1; }
  done
  (cd "$stage" && fnpack build)
  mv "$stage"/*.fpk "dist/fn-smr-lite-$version-$platform-$git_hash.fpk"
  rm -rf -- "$stage"
  trap - EXIT
done
