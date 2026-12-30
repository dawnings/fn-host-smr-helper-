#!/bin/bash
# Run inside the disposable Debian 12 builder, never on the NAS.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=2 update -qq
apt-get install -qy --no-install-recommends build-essential xz-utils autoconf automake libtool pkg-config gettext uuid-dev libinih-dev libblkid-dev liburcu-dev zlib1g-dev libedit-dev libkmod-dev libudev-dev libdevmapper-dev btrfs-progs f2fs-tools e2fsprogs patchelf > /tmp/packages.log
out=/out/$(dpkg --print-architecture)
mkdir -p "$out"/{tools,lib,licenses} /tmp/{xfs,zone,dmz}
cd /tmp/dmz
tar xzf /sources/dm-zoned-tools.tar.gz --strip-components=1
autoreconf -fi
./configure >/tmp/dmz.log
make -C src -j4
cp src/dmzadm "$out"
cd /tmp/zone
tar xzf /sources/zonefs.tar.gz --strip-components=1
autoreconf -fi
./configure >/tmp/zone.log
make -j4
cp "$(find . -type f -name mkzonefs | head -1)" "$out/tools/"
cp COPYING.GPL "$out/licenses/zonefs-tools"
cd /tmp/xfs
tar xf /sources/xfs.tar.xz --strip-components=1
./configure --disable-gettext --disable-libicu --disable-editline --disable-scrub > /tmp/xfs.log || { tail /tmp/xfs.log; exit 1; }
make headers
make -j4 mkfs > /tmp/make.log || { tail /tmp/make.log; exit 1; }
cp mkfs/mkfs.xfs "$out/tools/"
cp -r LICENSES "$out/licenses/xfsprogs"
for name in btrfs-progs f2fs-tools e2fsprogs; do cp /usr/share/doc/$name/copyright "$out/licenses/$name"; done
cp "$(command -v mkfs.btrfs)" "$(command -v mkfs.f2fs)" "$out/tools/"
cp -L "$(command -v mkfs.ext4)" "$out/tools/mkfs.ext4"
cd "$out"
for tool in dmzadm tools/*; do
 strip "$tool"
 # Private library search path is confined to these utilities.
 if [[ $tool == dmzadm ]]; then path='$ORIGIN/lib'; else path='$ORIGIN/../lib'; fi
 patchelf --force-rpath --set-rpath "$path" "$tool"
 while read -r lib; do
    case "${lib##*/}" in libc.so.*|libm.so.*|libpthread.so.*|librt.so.*|libdl.so.*) continue;; esac
    cp -L "$lib" "lib/${lib##*/}"
    pkg=$(dpkg-query -S "$(realpath "$lib")" 2>/dev/null | head -1 | cut -d: -f1 || true)
    if [[ -z $pkg ]]; then pkg=$(dpkg-query -S "*/${lib##*/}" 2>/dev/null | head -1 | cut -d: -f1 || true); fi
    if [[ -n $pkg && -f /usr/share/doc/$pkg/copyright ]]; then cp /usr/share/doc/$pkg/copyright "licenses/$pkg"; fi
 done < <(ldd "$tool" | awk '$2=="=>" && $3 ~ /^\// {print $3}' | grep -v '/out/' || true)
done
./dmzadm --version
tools/mkfs.xfs -V
tools/mkfs.ext4 -V
tools/mkfs.btrfs --version
tools/mkfs.f2fs -V
tools/mkzonefs --version
