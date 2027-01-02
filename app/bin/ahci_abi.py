"""Read the running x86-64 kernel's base and split BTF for manual AHCI probes."""

import json
import os
import struct
import subprocess

_HEADER = struct.Struct("<HBBIIIII")
_RECORD = struct.Struct("<III")
_FIXED = {1: 4, 3: 12, 14: 4, 17: 4}
_ENTRY = {4: 12, 5: 12, 6: 8, 13: 8, 15: 12, 19: 12}


def _valid(offset):
    return type(offset) is int and 0 < offset <= 4096 and offset % 8 == 0


def _read_types(blob, base_strings, kinds):
    magic, version, flags, header, start, length, strings, size = _HEADER.unpack_from(blob)
    if (magic != 0xeb9f or version != 1 or flags or header < _HEADER.size
            or start + length > strings or header + strings + size > len(blob)):
        raise ValueError("BTF 文件头异常")
    # Split BTF continues both the string offsets and type IDs of vmlinux.
    names = base_strings + blob[header + strings:header + strings + size]
    pos = header + start
    end = pos + length
    members = []
    while pos < end:
        name, info, width = _RECORD.unpack_from(blob, pos)
        kind, count = (info >> 24) & 31, info & 65535
        if not 1 <= kind <= 19:
            raise ValueError("无法解析 BTF 类型")
        kinds.append(kind)
        pos += 12
        next_pos = pos + _FIXED.get(kind, 0) + count * _ENTRY.get(kind, 0)
        if next_pos > end:
            raise ValueError("BTF 类型记录不完整")
        if kind == 4 and names.startswith(b"ahci_port_priv\0", name):
            for index in range(pos, next_pos, 12):
                field, type_id, bits = _RECORD.unpack_from(blob, index)
                if names.startswith(b"rx_fis\0", field):
                    if info >> 31 and bits >> 24:
                        raise ValueError("rx_fis 是位域")
                    members.append((type_id, bits, width))
        pos = next_pos
    offsets = set()
    for type_id, bits, width in members:
        offset = bits // 8
        if (type_id >= len(kinds) or kinds[type_id] != 2 or bits % 8
                or not _valid(offset) or offset + 8 > width):
            raise ValueError("rx_fis 指针类型或偏移异常")
        offsets.add(offset)
    return names, offsets


def _resolve(directory, abi):
    fis = abi.get("fis") or {}
    if abi.get("arch") != "x86_64" or abi.get("kernel") != os.uname().release:
        raise ValueError("内核版本或架构不匹配")
    if not abi.get("btf"):
        raise ValueError("后端无法读取内核 vmlinux BTF")
    if (fis.get("symbol") != "ahci_port_priv.rx_fis"
            or fis.get("source") not in ("libahci", "vmlinux")):
        raise ValueError("后端返回了未知的 AHCI 探针信息")
    offset = fis.get("offset")
    if offset is not None or abi.get("ok") or fis.get("ok"):
        if not (abi.get("ok") and fis.get("ok") and _valid(offset)):
            raise ValueError("后端校验结果与 rx_fis 偏移不一致")
        if fis["source"] == "libahci":
            return "libahci", offset

    kinds = bytearray([0])  # type ID 0 is void
    names, found = _read_types((directory / "vmlinux").read_bytes(), b"", kinds)
    sources = ["vmlinux"] if found else []
    for module in ("libahci", "ahci"):
        path = directory / module
        if path.is_file():
            _, offsets = _read_types(path.read_bytes(), names, kinds.copy())
            if offsets:
                sources.append(module)
                found.update(offsets)
    if not found:
        raise ValueError("可用的 BTF 中找不到 ahci_port_priv.rx_fis")
    if len(found) != 1 or (offset is not None and offset not in found):
        raise ValueError("rx_fis 偏移冲突")
    return "+".join(sources), found.pop()


def probe(root, var, sysfs):
    directory = sysfs / "kernel/btf"
    files = [name for name in ("vmlinux", "libahci", "ahci") if (directory / name).is_file()]
    prefix = f"内核 {os.uname().release} · {os.uname().machine} · BTF {', '.join(files) or '未找到'}"
    cmd = [str(root / "bin/smr-manager"), "--root", str(root), "--var", str(var),
           "--sysfs", str(sysfs), "--check-kprobe-abi"]
    try:
        abi = json.loads(subprocess.check_output(cmd, timeout=10))
        if not isinstance(abi, dict) or not isinstance(abi.get("fis"), dict):
            raise ValueError("后端未返回 AHCI 校验信息")
        source, offset = _resolve(directory, abi)
    except (ValueError, OSError, subprocess.SubprocessError, struct.error) as error:
        return {"ok": False, "message": f"{prefix} · AHCI 校验失败，{error}"}
    return {"ok": True, "source": source, "offset": offset,
            "message": f"{prefix} · AHCI 校验通过，{source} 的 rx_fis 偏移为 {offset} 字节"}
