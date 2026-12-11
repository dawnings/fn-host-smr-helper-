#!/usr/bin/env python3
"""SATA link policy: ALPM power management and the link speed ceiling.

Two settings live in /etc/smr-manager and are applied to the kernel:

  alpm    "on" / "off", default "off".  "off" writes max_performance to every
          /sys/class/scsi_host/host*/link_power_management_policy, "on" writes
          med_power_with_dipm.  smr-manager-alpm.service (oneshot, started after
          udev has settled) applies it on every boot, and this module is that
          unit's ExecStart.  A host that refuses the write is skipped: the unit
          must never fail boot, and a box with no SATA disk must exit cleanly.

  speed   "<controller identity> <Mbit/s>" lines, same identity format as
          /etc/smr-manager/controllers (vendor|device|subsystem_vendor|
          subsystem_device|slot-path).  app/bin/initramfs-policy turns the rows
          that still match live hardware into the smr_policy parameters
          speed= and speed_mbps=; the module then caps the negotiated link speed
          before each reset.  A new ceiling only lands after the link is reset,
          so the UI says "next link reset".

Reloading smr_policy is the risky half of this module.  The module carries the
only NCQ / 32-bit DMA protection on the box, so a reload always rmmods first and
then modprobes, and when the new parameters fail to load it immediately
modprobes the previous parameters back.  The config files are backed up before
they are rewritten and restored when the reload fails, so the saved policy never
claims something the kernel did not accept.

Command line (used by cmd/install_callback and cmd/uninstall_init):

  link_policy.py --install-service --root <app dir>   write + enable the unit
  link_policy.py --uninstall-service                  disable + remove the unit
  link_policy.py --apply-alpm [--wait 30]             apply the sysfs values now
  link_policy.py --reload                             reload the module now
  link_policy.py --status                             JSON state for debugging
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ETC = Path("/etc/smr-manager")
SPEED_FILE = ETC / "speed"
ALPM_FILE = ETC / "alpm"
CONTROLLERS_FILE = ETC / "controllers"
SYSFS = Path("/sys")
UNIT = Path("/etc/systemd/system/smr-manager-alpm.service")
UNIT_NAME = "smr-manager-alpm"
MODULE = "smr_policy"
SPEED_CHOICES = (1500, 3000, 6000)   # 仅用于界面下拉的预设，不再作为校验白名单
SPEED_TEXT = {1500: "1.5 Gbps", 3000: "3.0 Gbps", 6000: "6.0 Gbps"}
SPEED_MIN_MBPS = 100
SPEED_MAX_MBPS = 100000
ALPM_MODES = {"off": "max_performance", "on": "med_power_with_dipm"}
SPEED_HEADER = "# 链路速率上限：控制器完整身份 + Mbit/s (1500/3000/6000)"

BDF_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
ROOT_PORT_RE = re.compile(r"^pci[0-9a-f]{4}:[0-9a-f]{2}$")
SLOT_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
SPD_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*gbps$")


class PolicyError(RuntimeError):
    """A rejected change, or a reload that failed but was rolled back."""

    # The HTTP layer answers 409 for these: the box is fine and the caller can
    # retry, but nothing was changed.
    critical = False


class PolicyCritical(RuntimeError):
    """The module is not loaded and NCQ / DMA protection is currently missing."""

    critical = True


class ModuleUnavailable(RuntimeError):
    """smr_policy cannot load on this kernel; the saved config keeps its value."""

    critical = False


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _run(command, timeout=120):
    """Run one command and return (returncode, combined output)."""
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output.strip()


def _spd_number(text):
    """'6.0 Gbps' -> 6000, '<unknown>' -> None."""
    match = SPD_RE.match(str(text or "").strip().strip("<>").strip().lower())
    if not match:
        return None
    try:
        mbps = int(round(float(match.group(1)) * 1000))
    except (TypeError, ValueError):
        return None
    # 硬件报什么就认什么：除了 1.5/3.0/6.0 Gbps，桥接与外置控制器还会报
    # 1.2 Gbps 之类的速率，按白名单过滤只会把「已限速」显示成「未知」。
    return mbps if mbps > 0 else None


def parse_speed(value):
    """Validate a requested ceiling.

    A non-integer argument is what once left the module unloaded, so every path
    funnels through this function before anything is written.
    """
    if isinstance(value, bool):
        raise PolicyError("速率上限必须是整数（Mbit/s）。")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise PolicyError("速率上限必须是整数（Mbit/s）。")
    # 只挡「不是整数」，不限定具体档位：模块在 >= 6000 时本来就不做限制，
    # 而硬件可能存在 1200 这类非标速率。
    if not SPEED_MIN_MBPS <= number <= SPEED_MAX_MBPS:
        raise PolicyError("速率上限需在 {}–{} 之间（Mbit/s）。".format(
            SPEED_MIN_MBPS, SPEED_MAX_MBPS))
    return number


def speed_label(mbps):
    if mbps in SPEED_TEXT:
        return SPEED_TEXT[mbps]
    return "不限速"


def parse_alpm(value):
    text = str(value or "").strip().lower()
    if text in ("on", "1", "true", "yes"):
        return "on"
    if text in ("off", "0", "false", "no"):
        return "off"
    raise PolicyError("ALPM 只能是 on 或 off。")


def _atomic_write(path, text):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise PolicyError("无法创建 {}：{}".format(path.parent, error))
    temporary = path.with_name(".{}.tmp".format(path.name))
    try:
        with open(str(temporary), "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(temporary), 0o644)
        os.replace(str(temporary), str(path))
    except OSError as error:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise PolicyError("无法写入 {}：{}".format(path, error))


def _index(item):
    digits = re.sub(r"[^0-9]", "", item.name)
    try:
        return int(digits)
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# Configuration files
# ---------------------------------------------------------------------------

def read_alpm(path=None):
    path = Path(path) if path else ALPM_FILE
    try:
        text = path.read_text()
    except OSError:
        return "off"
    return "on" if text.strip().lower().startswith("on") else "off"


def write_alpm(path=None, value="off"):
    path = Path(path) if path else ALPM_FILE
    value = parse_alpm(value)
    _atomic_write(path, value + "\n")
    return value


def read_speed(path=None):
    """Parse the speed file, keeping comment lines out of the result."""
    path = Path(path) if path else SPEED_FILE
    rows = []
    errors = []
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {"path": str(path), "rows": [], "speed_mbps": None,
                "mixed": False, "errors": errors}
    except OSError as error:
        return {"path": str(path), "rows": [], "speed_mbps": None,
                "mixed": False, "errors": [str(error)]}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            errors.append("忽略格式不完整的行：{}".format(stripped))
            continue
        try:
            mbps = int(parts[1])
        except ValueError:
            errors.append("忽略非整数的速率：{}".format(stripped))
            continue
        if mbps not in SPEED_CHOICES:
            errors.append("忽略不支持的速率 {}：{}".format(mbps, parts[0]))
            continue
        rows.append((parts[0], mbps))
    values = []
    for _identity, mbps in rows:
        if mbps not in values:
            values.append(mbps)
    chosen = values[-1] if values else None
    return {"path": str(path), "rows": rows, "speed_mbps": chosen,
            "mixed": len(values) > 1, "errors": errors}


def write_speed(path=None, mbps=6000, controllers_path=None):
    """Rewrite every data row with the new ceiling, keeping comments in place.

    Rows are keyed by controller identity, so only the number changes; a file
    that has no rows yet gets one row per saved controller, because the ceiling
    is applied per controller and initramfs-policy needs a row to match.
    """
    path = Path(path) if path else SPEED_FILE
    mbps = parse_speed(mbps)
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ""
    except OSError as error:
        raise PolicyError("无法读取 {}：{}".format(path, error))

    lines = []
    rows = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            lines.append(line.rstrip())
            continue
        parts = stripped.split()
        if len(parts) < 2:
            lines.append(line.rstrip())
            continue
        lines.append("{} {}".format(parts[0], mbps))
        rows += 1
    if not rows:
        identities = [row["identity"] for row in read_controllers(controllers_path)
                      if row["identity"].count("|") == 4]
        if not identities:
            raise PolicyError("没有找到可设置的 SATA 控制器，速率上限未写入。")
        if not lines:
            lines = [SPEED_HEADER]
        for identity in identities:
            lines.append("{} {}".format(identity, mbps))
            rows += 1
    _atomic_write(path, "\n".join(lines).rstrip("\n") + "\n")
    return rows


def read_controllers(path=None):
    path = Path(path) if path else CONTROLLERS_FILE
    rows = []
    try:
        text = path.read_text()
    except OSError:
        return rows
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        rows.append({
            "identity": parts[0],
            "ncq": parts[1] in ("1", "yes", "true", "on"),
            "dma32": len(parts) > 2 and parts[2] in ("1", "yes", "true", "on"),
        })
    return rows


# ---------------------------------------------------------------------------
# sysfs: link speeds, ALPM, module state
# ---------------------------------------------------------------------------

def current_speeds(sysfs=None):
    """Normalised link speeds: ({linkN: '6.0 Gbps'}, {linkN: 6000 | None})."""
    sysfs = Path(sysfs) if sysfs else SYSFS
    text = {}
    numbers = {}
    try:
        entries = sorted((sysfs / "class" / "ata_link").glob("link*"), key=_index)
    except OSError:
        entries = []
    for entry in entries:
        try:
            raw = (entry / "sata_spd").read_text()
        except OSError:
            continue
        mbps = _spd_number(raw)
        text[entry.name] = SPEED_TEXT.get(mbps, "unknown")
        numbers[entry.name] = mbps
    return text, numbers


def _host_paths(sysfs=None):
    """[(hostN, path/to/link_power_management_policy)] for ATA SCSI hosts."""
    sysfs = Path(sysfs) if sysfs else SYSFS
    hosts = []
    try:
        entries = sorted((sysfs / "class" / "scsi_host").glob("host*"), key=_index)
    except OSError:
        entries = []
    for entry in entries:
        target = entry / "link_power_management_policy"
        try:
            if target.is_file():
                hosts.append((entry.name, target))
        except OSError:
            continue
    return hosts


def alpm_status(sysfs=None):
    result = {}
    for name, target in _host_paths(sysfs):
        try:
            result[name] = target.read_text().strip()
        except OSError:
            result[name] = ""
    return result


def apply_alpm(value=None, sysfs=None, wait=0.0, poll=0.5):
    """Write the LPM policy to every ATA host, skipping hosts that refuse it.

    The boot unit may run before disks have been probed, so wait up to the
    given number of seconds for a host to appear.  No hosts at all is a normal
    outcome (a box without SATA), never an error.
    """
    if value is None:
        value = read_alpm()
    value = parse_alpm(value)
    mode = ALPM_MODES[value]
    deadline = time.monotonic() + max(0.0, float(wait or 0.0))
    hosts = _host_paths(sysfs)
    while not hosts and time.monotonic() < deadline:
        time.sleep(poll)
        hosts = _host_paths(sysfs)

    written = []
    unchanged = []
    skipped = []
    for name, target in hosts:
        try:
            current = target.read_text().strip()
        except OSError:
            current = ""
        if current == mode:
            unchanged.append(name)
            continue
        try:
            with open(str(target), "w") as handle:
                handle.write(mode)
        except OSError as error:
            skipped.append({"host": name, "error": str(error)})
            continue
        written.append(name)
    return {"value": value, "mode": mode, "hosts": len(hosts),
            "written": written, "unchanged": unchanged, "skipped": skipped}


def module_state(sysfs=None):
    sysfs = Path(sysfs) if sysfs else SYSFS
    base = sysfs / "module" / MODULE
    try:
        loaded = base.is_dir()
    except OSError:
        loaded = False
    parameters = {}
    if loaded:
        for key in ("ncq", "dma32", "speed", "speed_mbps"):
            try:
                parameters[key] = (base / "parameters" / key).read_text().strip()
            except OSError:
                continue
    return {"loaded": loaded, "parameters": parameters}


# ---------------------------------------------------------------------------
# Controller identity, the same format initramfs-policy matches
# ---------------------------------------------------------------------------

def _slots(path):
    root = ""
    parts = []
    for part in Path(path).parts:
        if ROOT_PORT_RE.match(part):
            root = part
        elif SLOT_RE.match(part):
            parts.append(part[8:])
    if not root:
        return ""
    return root + "/" + "/".join(parts)


def controller_table(sysfs=None):
    """{identity: BDF} for every PCI device, mirroring app/bin/initramfs-policy.

    The identity is vendor|device|subsystem_vendor|subsystem_device|slot-path.
    PCI addresses are renumbered when hardware moves, so matching on the BDF
    alone could hand one controller's policy to another; the identity check
    prevents that (same reasoning as the boot script).
    """
    sysfs = Path(sysfs) if sysfs else SYSFS
    table = {}
    try:
        devices = sorted((sysfs / "bus" / "pci" / "devices").glob("*"), key=_index)
    except OSError:
        devices = []
    for device in devices:
        try:
            target = os.path.realpath(str(device))
            vendor = (device / "vendor").read_text().strip()
            product = (device / "device").read_text().strip()
            subsystem_vendor = (device / "subsystem_vendor").read_text().strip()
            subsystem_device = (device / "subsystem_device").read_text().strip()
        except OSError:
            continue
        slots = _slots(target)
        if not slots:
            continue
        identity = "|".join([vendor, product, subsystem_vendor,
                             subsystem_device, slots])
        table[identity] = device.name
    return table


def module_arguments(sysfs=None, controllers_path=None, speed_path=None):
    """Compute the smr_policy parameters from the saved policy.

    Only controllers whose full identity is still live contribute, exactly like
    app/bin/initramfs-policy at boot, so a runtime reload and the next boot
    agree on what the module should do.
    """
    table = controller_table(sysfs)
    warnings = []
    ncq = []
    dma32 = []
    for row in read_controllers(controllers_path):
        bdf = table.get(row["identity"])
        if not bdf:
            if row["ncq"] or row["dma32"]:
                warnings.append("控制器已不在位，忽略其 NCQ/DMA 设置：{}".format(
                    row["identity"]))
            continue
        if row["ncq"] and bdf not in ncq:
            ncq.append(bdf)
        if row["dma32"] and bdf not in dma32:
            dma32.append(bdf)

    speed = []
    speed_mbps = None
    saved = read_speed(speed_path)
    warnings.extend(saved["errors"])
    for identity, mbps in saved["rows"]:
        bdf = table.get(identity)
        if not bdf:
            warnings.append("速率设置里的控制器已不在位，下次启动不会应用：{}".format(
                identity))
            continue
        if bdf not in speed:
            speed.append(bdf)
        speed_mbps = mbps
    if speed and speed_mbps is None:
        speed = []

    arguments = []
    if ncq:
        arguments.append("ncq=" + ",".join(ncq))
    if dma32:
        arguments.append("dma32=" + ",".join(dma32))
    if speed and speed_mbps is not None:
        arguments.append("speed=" + ",".join(speed))
        arguments.append("speed_mbps=" + str(int(speed_mbps)))
    return {"arguments": arguments, "ncq": ncq, "dma32": dma32,
            "speed": speed, "speed_mbps": speed_mbps, "warnings": warnings}


# ---------------------------------------------------------------------------
# Module reload with rollback
# ---------------------------------------------------------------------------

def _verify_reload(state, desire):
    if not state.get("loaded"):
        return "smr_policy 没有出现在 /sys/module 里"
    parameters = state.get("parameters") or {}
    expected_mbps = desire.get("speed_mbps")
    if expected_mbps is not None:
        try:
            actual = int(str(parameters.get("speed_mbps", "")).strip())
        except ValueError:
            return "模块报告的 speed_mbps 不是整数：{!r}".format(
                parameters.get("speed_mbps"))
        if actual != expected_mbps:
            return "模块报告的 speed_mbps={} 与期望的 {} 不一致".format(
                actual, expected_mbps)
    for key in ("ncq", "dma32", "speed"):
        expected = set(desire.get(key) or [])
        actual = set(part for part in str(parameters.get(key, "")).split(",")
                     if part)
        if expected and not expected.issubset(actual):
            missing = ",".join(sorted(expected - actual))
            return "模块报告的 {}={} 缺少 {}".format(
                key, parameters.get(key), missing)
    return ""


def _load_failure(detail, original, sysfs, run):
    """Restore the previous parameters immediately, then describe the failure.

    A module left unloaded is not a cosmetic error: NCQ / DMA protection would
    silently disappear.  The rollback therefore runs before anything else and
    its outcome decides whether the caller may treat the change as safe.
    """
    if not original:
        return ModuleUnavailable(
            "smr_policy 未能加载（{}）。当前内核没有可用的该模块，配置已保存，"
            "下次启动在模块可用时生效。".format(detail))
    code, output = run(["modprobe", MODULE] + original)
    state = module_state(sysfs)
    if code == 0 and state.get("loaded"):
        return PolicyError(
            "新参数未能加载（{}），已立即用原参数重新加载 smr_policy，"
            "NCQ/DMA 保护仍在，配置未改动。".format(detail))
    return PolicyCritical(
        "新参数未能加载（{}），回滚也失败（{}）：smr_policy 当前未加载，"
        "NCQ/DMA 保护已失效，请立即重启或重新保存控制器策略。".format(
            detail, output or "modprobe 失败"))


def reload_module(sysfs=None, controllers_path=None, speed_path=None, run=None):
    """rmmod, then modprobe with freshly computed parameters.

    Returns the applied result; raises PolicyError / ModuleUnavailable /
    PolicyCritical.  Callers keep or restore the config files accordingly.
    """
    run = run or _run
    sysfs = Path(sysfs) if sysfs else SYSFS
    desire = module_arguments(sysfs=sysfs, controllers_path=controllers_path,
                              speed_path=speed_path)
    state = module_state(sysfs)
    was_loaded = bool(state.get("loaded"))
    original = []
    if was_loaded:
        for key in ("ncq", "dma32", "speed", "speed_mbps"):
            value = str(state.get("parameters", {}).get(key, "")).strip()
            if value:
                original.append("{}={}".format(key, value))
        code, output = run(["rmmod", MODULE])
        if code != 0:
            raise PolicyError(
                "无法卸载 smr_policy，链路策略未改动：{}".format(
                    output or "rmmod 失败"))

    if not desire["arguments"]:
        # Nothing is enabled any more: leave the module unloaded instead of
        # installing kprobes that would do nothing.
        return {"loaded": False, "reloaded": was_loaded, "arguments": [],
                "rolled_back": False, "was_loaded": was_loaded,
                "warnings": list(desire["warnings"])}

    code, output = run(["modprobe", MODULE] + desire["arguments"])
    if code != 0:
        raise _load_failure(output or "modprobe 返回 {}".format(code),
                            original, sysfs, run)
    problem = _verify_reload(module_state(sysfs), desire)
    if problem:
        raise _load_failure(problem, original, sysfs, run)
    return {"loaded": True, "reloaded": was_loaded,
            "arguments": desire["arguments"], "rolled_back": False,
            "was_loaded": was_loaded, "warnings": list(desire["warnings"])}


# ---------------------------------------------------------------------------
# Transaction: back up, write, apply, reload, roll back on failure
# ---------------------------------------------------------------------------

def _backup(paths, stamp=None):
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    saved = []
    for path in paths:
        path = Path(path)
        if not path.is_file():
            continue
        target = path.with_name("{}.bak-{}".format(path.name, stamp))
        try:
            shutil.copy2(str(path), str(target))
        except OSError as error:
            raise PolicyError(
                "无法备份 {}：{}，为避免无法回滚，配置未改动。".format(
                    path, error))
        saved.append({"path": str(path), "backup": str(target)})
    return saved


def _restore(saved):
    restored = []
    for item in saved:
        try:
            shutil.copy2(item["backup"], item["path"])
            restored.append(item["path"])
        except OSError:
            continue
    return restored


def apply_policy(speed_mbps, alpm, sysfs=None, speed_path=None, alpm_path=None,
                 controllers_path=None, wait=0.0, run=None, stamp=None):
    """Save both settings and make the kernel match them.

    Order matters: validate everything, back up both files, write both files,
    apply ALPM (idempotent sysfs writes), then reload the module.  If the reload
    fails, the files are restored and ALPM is put back so the saved policy still
    describes the running kernel.
    """
    run = run or _run
    sysfs = Path(sysfs) if sysfs else SYSFS
    speed_path = Path(speed_path) if speed_path else SPEED_FILE
    alpm_path = Path(alpm_path) if alpm_path else ALPM_FILE
    mbps = parse_speed(speed_mbps)
    alpm = parse_alpm(alpm)

    before = {"speed_mbps": read_speed(speed_path)["speed_mbps"],
              "alpm": read_alpm(alpm_path)}
    backups = _backup([speed_path, alpm_path], stamp)
    try:
        rows = write_speed(speed_path, mbps, controllers_path)
        write_alpm(alpm_path, alpm)
    except Exception:
        _restore(backups)
        raise

    warnings = []
    alpm_result = apply_alpm(alpm, sysfs, wait=wait)
    for item in alpm_result["skipped"]:
        warnings.append("端口 {host} 的 ALPM 写入被拒绝（{error}）。".format(**item))
    if alpm_result["hosts"] == 0:
        warnings.append("当前没有 SATA 主机，ALPM 设置会在下次启动时应用。")

    try:
        module = reload_module(sysfs=sysfs, controllers_path=controllers_path,
                               speed_path=speed_path, run=run)
    except ModuleUnavailable as error:
        # The ceiling is saved and applies at boot; nothing was lost right now.
        module = {"loaded": False, "reloaded": False, "skipped": True,
                  "warnings": []}
        warnings.append(str(error))
    except Exception as error:
        restored = _restore(backups)
        try:
            apply_alpm(before["alpm"], sysfs)
        except Exception:
            pass
        message = str(error)
        if restored:
            message += "（配置已恢复到保存前的值）"
        if isinstance(error, PolicyCritical):
            raise PolicyCritical(message)
        raise PolicyError(message)

    warnings.extend(module.get("warnings") or [])
    parts = []
    parts.append("速率上限已写入 {} 个控制器（{}）".format(rows, speed_label(mbps)))
    if module.get("loaded"):
        parts.append("smr_policy 已用新参数重新加载")
    elif module.get("skipped"):
        parts.append("smr_policy 当前不可用，速率上限要等模块可用后才生效")
    else:
        parts.append("smr_policy 已卸载（没有需要应用的策略）")
    if alpm_result["written"]:
        parts.append("ALPM {} 已写入 {} 个端口".format(
            "已关闭" if alpm == "off" else "已开启", len(alpm_result["written"])))
    elif alpm_result["unchanged"]:
        parts.append("ALPM {} 已是目标状态（{} 个端口）".format(
            "已关闭" if alpm == "off" else "已开启", len(alpm_result["unchanged"])))
    parts.append("速率上限在下次链路复位后生效")
    return {"speed_mbps": mbps, "alpm": alpm, "rows": rows,
            "backups": backups, "module": module, "alpm_applied": alpm_result,
            "before": before, "warnings": warnings,
            "message": "；".join(parts) + "。"}


# ---------------------------------------------------------------------------
# systemd unit
# ---------------------------------------------------------------------------

def service_state():
    enabled_link = Path("/etc/systemd/system/multi-user.target.wants") / \
        (UNIT_NAME + ".service")
    return {"unit": UNIT_NAME, "path": str(UNIT), "installed": UNIT.is_file(),
            "enabled": os.path.lexists(str(enabled_link))}


def unit_text(root):
    root = Path(root)
    python = shutil.which("python3") or "/usr/bin/python3"
    return ("[Unit]\n"
            "Description=SMR Manager ALPM link power policy\n"
            "# ahci/libata comes from the initramfs or from udev coldplug, so\n"
            "# wait for udev to settle before touching link_power_management_policy;\n"
            "# the script also waits for host* itself and always exits 0.\n"
            "After=local-fs.target systemd-udev-settle.service systemd-modules-load.service\n"
            "Before=smr-manager-identify.service smr-manager-mapping.service\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            "RemainAfterExit=yes\n"
            "ExecStart={} {} --root {} --apply-alpm --wait 30\n"
            "TimeoutStartSec=90\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n").format(
                python, root / "bin" / "link_policy.py", root)


def install_service(root, run=None):
    run = run or _run
    if not root:
        raise PolicyError("缺少应用目录（--root）。")
    root = Path(root)
    script = root / "bin" / "link_policy.py"
    if not script.is_file():
        raise PolicyError("找不到 {}，无法安装 ALPM 服务。".format(script))
    if not ALPM_FILE.is_file():
        write_alpm(ALPM_FILE, "off")
    _atomic_write(UNIT, unit_text(root))
    commands = []
    for command in (["systemctl", "daemon-reload"],
                    ["systemctl", "enable", "--now", UNIT_NAME]):
        code, output = run(command)
        commands.append({"command": " ".join(command), "code": code,
                         "output": output})
    applied = apply_alpm(read_alpm())
    return {"unit": str(UNIT), "root": str(root), "commands": commands,
            "alpm": applied, "installed": True}


def uninstall_service(run=None):
    run = run or _run
    commands = []
    for command in (["systemctl", "disable", "--now", UNIT_NAME],):
        code, output = run(command)
        commands.append({"command": " ".join(command), "code": code,
                         "output": output})
    try:
        UNIT.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        raise PolicyError("无法删除 {}：{}".format(UNIT, error))
    code, output = run(["systemctl", "daemon-reload"])
    commands.append({"command": "systemctl daemon-reload", "code": code,
                     "output": output})
    return {"unit": str(UNIT), "commands": commands, "removed": True}


# ---------------------------------------------------------------------------
# State for the UI and the gateway
# ---------------------------------------------------------------------------

def link_state(sysfs=None, speed_path=None, alpm_path=None,
               controllers_path=None):
    speed = read_speed(speed_path)
    alpm = read_alpm(alpm_path)
    speeds_text, speeds_mbps = current_speeds(sysfs)
    module = module_state(sysfs)
    actual = alpm_status(sysfs)
    service = service_state()
    warnings = list(speed["errors"])
    if speed["mixed"]:
        warnings.append("速率设置里存在多个不同的上限，模块只会应用文件中的最后一个。")
    if not module["loaded"]:
        warnings.append("smr_policy 内核模块当前没有加载，速率上限不会生效。")
    controllers = [row["identity"] for row in read_controllers(controllers_path)
                   if row["identity"].count("|") == 4]
    return {
        "ok": True,
        "speed_mbps": speed["speed_mbps"],
        "speed_label": speed_label(speed["speed_mbps"]),
        "alpm": alpm,
        "module_loaded": bool(module["loaded"]),
        "module_parameters": module["parameters"],
        "current_speeds": speeds_text,
        "current_speeds_mbps": speeds_mbps,
        "alpm_actual": actual,
        "alpm_hosts": len(actual),
        "service": service,
        "controllers": controllers,
        "paths": {"speed": str(speed_path or SPEED_FILE),
                  "alpm": str(alpm_path or ALPM_FILE)},
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="SMR 链路策略（ALPM 与速率上限）")
    parser.add_argument("--root", default="")
    parser.add_argument("--var", default="")
    parser.add_argument("--sysfs", default="")
    parser.add_argument("--apply-alpm", action="store_true")
    parser.add_argument("--wait", type=float, default=0.0)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--install-service", action="store_true")
    parser.add_argument("--uninstall-service", action="store_true")
    parser.add_argument("--status", action="store_true")
    options = parser.parse_args(argv)
    sysfs = Path(options.sysfs) if options.sysfs else None

    if options.install_service:
        try:
            result = install_service(options.root)
        except Exception as error:
            print("ALPM 服务安装失败：{}".format(error), file=sys.stderr)
            return 1
        failed = [item for item in result["commands"] if item["code"]]
        print("已安装并启用 {}（{}）".format(
            result["unit"], "有异常" if failed else "正常"))
        for item in failed:
            print("  {} -> {} {}".format(item["command"], item["code"],
                                         item["output"]), file=sys.stderr)
        print("ALPM 当前值 {}：写入 {} 个端口，跳过 {} 个".format(
            result["alpm"]["value"], len(result["alpm"]["written"]),
            len(result["alpm"]["skipped"])))
        return 0

    if options.uninstall_service:
        try:
            result = uninstall_service()
        except Exception as error:
            print("ALPM 服务移除失败：{}".format(error), file=sys.stderr)
            return 1
        print("已移除 {}".format(result["unit"]))
        return 0

    if options.apply_alpm:
        # Boot path: never fail the unit.  A missing disk, a host that rejects
        # the write and a missing sysfs entry are all normal outcomes.
        try:
            result = apply_alpm(read_alpm(), sysfs, wait=options.wait)
            print("ALPM {}：写入 {} 个端口，已是目标 {} 个，跳过 {} 个".format(
                result["value"], len(result["written"]),
                len(result["unchanged"]), len(result["skipped"])))
            for item in result["skipped"]:
                print("  跳过 {host}：{error}".format(**item), file=sys.stderr)
        except Exception as error:
            print("ALPM 应用失败（忽略）：{}".format(error), file=sys.stderr)
        return 0

    if options.reload:
        try:
            result = reload_module(sysfs=sysfs)
        except Exception as error:
            print("smr_policy 重新加载失败：{}".format(error), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    try:
        state = link_state(sysfs=sysfs)
    except Exception as error:
        print("读取链路策略失败：{}".format(error), file=sys.stderr)
        return 1
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
