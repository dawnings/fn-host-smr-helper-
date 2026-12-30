#!/bin/bash
# Shared by the Lite and Full packagers, run from the repository root.
build_format_tools() {
  mkdir -p work/sources work/artifacts
  local arch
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
  for arch in "$@"; do
    docker run --rm --platform linux/$arch -v "$PWD/work/sources:/sources:ro" \
      -v "$PWD/packaging/linux-tools.sh:/build.sh:ro" -v "$PWD/work/artifacts:/out" debian:bookworm-slim bash /build.sh
  done
}

stage_format_tools() {
  local arch=$1 dest=$2 tool
  local src="work/artifacts/$arch"
  mkdir -p "$dest/tools"
  for tool in mkfs.ext4 mkfs.btrfs mkfs.xfs mkfs.f2fs mkzonefs; do
    [[ -x "$src/tools/$tool" ]] || { echo "Missing $arch $tool" >&2; return 1; }
    cp "$src/tools/$tool" "$dest/tools/"
  done
  cp -R "$src/lib" "$src/licenses" "$dest/"
}
