"""Persist ATA/AHCI evidence so a link wedge can be diagnosed after the fact.

A wedge leaves almost nothing behind: dmesg is a ring buffer, the register state
is gone after reboot, and by the time anyone looks the disks are back.  This
tracer keeps three artefacts under <var>/trace:

  ata-events.log     filtered kernel messages (ata/ahci/scsi/block/dm), rotated
  ata-state.jsonl    periodic link + disk snapshot, rotated
  ata-incident-*.json full register dump taken the moment a link degrades

It only reads sysfs and the kernel log; it never writes to a device, never
issues a reset, and never touches a mapping.
"""

import argparse
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

ATA_COMPONENT = re.compile(r"ata\d+$")

INTEREST = re.compile(
    r"\bata\d+\b|ahci|libata|SATA link|hard reset|softreset|SError|"
    r"I/O error|blk_update_request|dm-zoned|dmz|zone|NCQ|timeout|reset",
    re.IGNORECASE)

ROTATE_BYTES = 2 * 1024 * 1024
KEEP = 3
UNIT = Path("/etc/systemd/system/smr-manager-trace.service")


def read_text(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def read_int(path):
    value = read_text(path)
    try:
        return int(value, 0)
    except ValueError:
        return None


def rotate(path):
    try:
        if path.stat().st_size < ROTATE_BYTES:
            return
    except OSError:
        return
    for index in range(KEEP - 1, 0, -1):
        older = path.with_name(path.name + "." + str(index))
        newer = path.with_name(path.name + "." + str(index + 1))
        if older.exists():
            os.replace(older, newer)
    os.replace(path, path.with_name(path.name + ".1"))


def append(path, text):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate(path)
        with path.open("a") as stream:
            stream.write(text)
            if not text.endswith("\n"):
                stream.write("\n")
    except OSError:
        pass


def ata_ports(sysfs):
    """Map ataN -> port register + link state, read only."""
    ports = {}
    for port in sorted((sysfs / "class/ata_port").glob("ata[0-9]*")):
        name = port.name
        link = sysfs / "class/ata_link" / ("link" + name[3:])
        entry = {
            "port_no": read_int(port / "port_no"),
            "sata_spd": read_text(link / "sata_spd"),
            "sata_spd_limit": read_int(link / "sata_spd_limit"),
            "hw_sata_spd_limit": read_int(link / "hw_sata_spd_limit"),
        }
        for key in ("idle_irq", "nr_active_links"):
            value = read_int(port / key)
            if value is not None:
                entry[key] = value
        ports[name] = entry
    return ports


def disks(sysfs):
    """Map block device -> model/serial/zoned, only for ATA backed disks."""
    result = {}
    for disk in sorted((sysfs / "class/block").glob("*")):
        try:
            parts = str(disk.resolve()).split(os.sep)
        except OSError:
            continue
        # Match a real ataN path component; a substring test would also accept
        # unrelated paths such as a directory that merely contains "ata".
        if not any(ATA_COMPONENT.fullmatch(part) for part in parts):
            continue
        result[disk.name] = {
            "model": read_text(disk / "device/model"),
            "serial": read_text(disk / "device/serial"),
            "zoned": read_text(disk / "queue/zoned"),
            "state": read_text(disk / "device/state"),
            "size": read_int(disk / "size"),
        }
    return result


def ata_devices(sysfs):
    """libata per-device counters: spdn_cnt is the speed-down count and ering
    is libata's own error ring, the closest thing to a register dump that sysfs
    exposes without loading a module."""
    result = {}
    for dev in sorted((sysfs / "class/ata_device").glob("dev[0-9]*")):
        entry = {}
        for key in ("class", "spdn_cnt", "ering", "xfer_mode", "id"):
            value = read_text(dev / key)
            if value:
                entry[key] = value
        if entry:
            result[dev.name] = entry
    return result


def mappings(sysfs):
    """dm devices, so an incident can be tied to a volume."""
    result = []
    for entry in sorted((sysfs / "class/block").glob("dm-*")):
        name = read_text(entry / "dm/name")
        if name:
            result.append({"dev": entry.name, "name": name,
                           "uuid": read_text(entry / "dm/uuid")})
    return result


def mounts():
    """Only the mounts this project cares about: /vol* and btrfs."""
    result = []
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return result
    for line in lines:
        parts = line.split()
        if len(parts) >= 3 and (parts[1].startswith("/vol") or parts[2] == "btrfs"):
            result.append({"source": parts[0], "target": parts[1], "fstype": parts[2]})
    return result


def snapshot(sysfs):
    return {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "monotonic": round(time.monotonic(), 3),
        "ports": ata_ports(sysfs),
        "disks": disks(sysfs),
        "ata_devices": ata_devices(sysfs),
        "mappings": mappings(sysfs),
        "mounts": mounts(),
    }


def degraded(previous, current):
    """Return a reason string when a link got worse, else empty."""
    reasons = []
    for name, port in current["ports"].items():
        was = (previous.get("ports") or {}).get(name) or {}
        old, new = was.get("sata_spd"), port.get("sata_spd")
        if old and new and old != new:
            reasons.append("{} speed {} -> {}".format(name, old, new))
        if was.get("sata_spd") and not new:
            reasons.append("{} lost link".format(name))
    for name in (previous.get("disks") or {}):
        if name not in current["disks"]:
            reasons.append("{} disappeared".format(name))
    return "; ".join(reasons)


def write_incident(logdir, reason, sysfs, tail):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = logdir / ("ata-incident-" + stamp + ".json")
    payload = snapshot(sysfs)
    payload["reason"] = reason
    payload["kernel_tail"] = tail[-200:]
    try:
        logdir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        return path
    except OSError:
        return None


def follow_kernel(messages):
    """Feed filtered kernel lines into a queue; prefers journald when present."""
    command = None
    if shutil.which("journalctl"):
        command = ["journalctl", "-k", "-f", "-o", "cat", "--no-pager"]
    elif shutil.which("dmesg"):
        command = ["dmesg", "--follow"]
    if command is None:
        return None
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, bufsize=1)
    except OSError:
        return None

    def pump():
        for line in process.stdout:
            line = line.rstrip()
            if INTEREST.search(line):
                messages.put(line)

    threading.Thread(target=pump, daemon=True).start()
    return process


def run(var, sysfs, logdir, interval, stop):
    logdir.mkdir(parents=True, exist_ok=True)
    events = logdir / "ata-events.log"
    states = logdir / "ata-state.jsonl"
    messages = queue.Queue()
    follow_kernel(messages)
    tail = []
    previous = {"ports": {}, "disks": {}}
    last_sample = 0.0

    append(events, "# tracer started pid={} interval={}s".format(os.getpid(), interval))
    while not stop.is_set():
        try:
            while True:
                line = messages.get_nowait()
                tail.append(line)
                del tail[:-400]
                append(events, line)
                lowered = line.lower()
                if "link down" in lowered or "hard reset" in lowered or "serror" in lowered:
                    current = snapshot(sysfs)
                    path = write_incident(logdir, "kernel: " + line[:160], sysfs, tail)
                    if path:
                        append(events, "# incident captured -> {}".format(path.name))
        except queue.Empty:
            pass

        now = time.monotonic()
        if now - last_sample >= interval:
            last_sample = now
            current = snapshot(sysfs)
            reason = degraded(previous, current)
            append(states, json.dumps(current, ensure_ascii=False))
            if reason:
                path = write_incident(logdir, reason, sysfs, tail)
                append(events, "# degraded: {} -> {}".format(
                    reason, path.name if path else "dump failed"))
            previous = current
        # Wake often enough to honour --interval, but stay cheap when it is large.
        stop.wait(min(1.0, max(0.05, interval)))
    append(events, "# tracer stopped")


def report(var, logdir):
    states = logdir / "ata-state.jsonl"
    incidents = sorted(logdir.glob("ata-incident-*.json"))
    print("trace dir:", logdir)
    for name in ("ata-events.log", "ata-state.jsonl"):
        path = logdir / name
        size = path.stat().st_size if path.exists() else 0
        print("  {:18} {:>10} bytes".format(name, size))
    print("  incidents         ", len(incidents))
    if states.exists():
        last = None
        with states.open() as stream:
            for line in stream:
                last = line
        if last:
            data = json.loads(last)
            print("last sample:", data.get("at"))
            for name, port in sorted((data.get("ports") or {}).items()):
                print("  {} spd={} limit={} hw={}".format(
                    name, port.get("sata_spd") or "-",
                    port.get("sata_spd_limit"), port.get("hw_sata_spd_limit")))
            for name, disk in sorted((data.get("disks") or {}).items()):
                print("  {} {} {} zoned={}".format(
                    name, disk.get("model"), disk.get("serial"), disk.get("zoned")))
            for name, dev in sorted((data.get("ata_devices") or {}).items()):
                print("  {} class={} spdn_cnt={} xfer={}".format(
                    name, dev.get("class"), dev.get("spdn_cnt"), dev.get("xfer_mode")))
            for item in data.get("mappings") or []:
                print("  {} -> {}".format(item.get("dev"), item.get("name")))
            for item in data.get("mounts") or []:
                print("  mount {} on {} ({})".format(
                    item.get("source"), item.get("target"), item.get("fstype")))
    for path in incidents[-5:]:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        print("incident", path.name, "->", data.get("reason"))


def app_root():
    """Directory containing bin/, derived from this file's own location.

    The state directory (--var) lives under @appdata while this script lives
    under @appcenter; deriving the app root from __file__ keeps ExecStart
    correct without the caller having to pass both paths.
    """
    return Path(__file__).resolve().parents[1]


def unit_text(var):
    return ("[Unit]\n"
            "Description=SMR Manager ATA link tracer\n"
            "After=local-fs.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "ExecStart=/usr/bin/python3 {}/bin/ata_trace.py --var {} --foreground\n"
            "Restart=always\n"
            "RestartSec=5\n"
            "Nice=10\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n").format(app_root(), var)


def install_service(var):
    try:
        UNIT.write_text(unit_text(var))
    except OSError as error:
        print("无法写入 {}：{}".format(UNIT, error), file=sys.stderr)
        return 1
    for args in (["daemon-reload"], ["enable", "--now", UNIT.stem]):
        subprocess.run(["systemctl"] + args, check=False)
    print("已安装并启动", UNIT)
    return 0


def uninstall_service():
    subprocess.run(["systemctl", "disable", "--now", UNIT.stem], check=False)
    try:
        UNIT.unlink()
    except OSError:
        pass
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("已移除追踪服务")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="记录 ATA/AHCI 链路证据以便事后诊断")
    parser.add_argument("--var", default="/usr/local/apps/@appdata/com-dawnings-hm-smr-helper")
    parser.add_argument("--sysfs", default="/sys")
    parser.add_argument("--logdir", default="")
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--install-service", action="store_true")
    parser.add_argument("--uninstall-service", action="store_true")
    options = parser.parse_args(argv)

    logdir = Path(options.logdir) if options.logdir else Path(options.var) / "trace"

    if options.install_service:
        return install_service(options.var)
    if options.uninstall_service:
        return uninstall_service()
    if options.report:
        report(options.var, logdir)
        return 0
    if options.foreground:
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        run(Path(options.var), Path(options.sysfs), logdir, options.interval, stop)
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
