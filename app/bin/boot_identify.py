"""Full: augment the existing identify oneshot, before mapping and automount."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from automount import PLAIN_TYPES, resolve_device
from port_identify import identify, ports, MIN_INTERVAL

UNIT = "smr-manager-identify.service"
SYSTEM = Path("/etc/systemd/system")
SYS = Path("/sys")
ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def read(path):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 格式错误")
    return data


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
    os.replace(tmp.name, path)


def enabled(var):
    return read(var / "config.json").get("services", {}).get("identify", True) is True


def snapshot(var, sysfs=SYS, by_id=None):
    # The compiled backend discards unknown fields in config.json on save.
    with (var / "registered-ports.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = read(var / "config.json")
        serials = {d["serial"] for d in config.get("disks", [])
                   if isinstance(d, dict) and isinstance(d.get("serial"), str) and d["serial"]}
        serials.update(s for s, v in read(var / "volumes.json").items()
                       if s and isinstance(v, dict) and v.get("mode") not in PLAIN_TYPES)
        path = var / "registered-ports.json"
        previous = read(path)
        known = {s: previous[s] for s in serials if s in previous}
        current = ports(sysfs)
        online = set()
        for serial in serials:
            disk = resolve_device(serial, by_id)
            if not disk["present"]:
                continue
            online.add(serial)
            block = sysfs / "class/block" / Path(disk["device"]).name
            try:
                parts = block.resolve(strict=True).parts
                if (block / "queue/zoned").read_text().strip() != "host-managed":
                    known.pop(serial, None)
                    continue
            except OSError:
                continue
            matches = [p for p in current if p["controller"] in parts and p["ata"] in parts]
            if len(matches) == 1:
                p = matches[0]
                known[serial] = [p["controller"], p["index"]]
        if known != previous:
            save(path, known)
        return serials, online, known, current


def remember(var, sysfs=SYS):
    try:
        snapshot(var, sysfs)
    except ERRORS as error:
        print(f"未能更新登记端口：{error}", flush=True)


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def report(var, message, running=False):
    print(message, flush=True)
    save(var / "identify-boot.json", {"boot": boot_id(), "message": message, "running": running})


def status(var):
    try:
        result = read(var / "identify-boot.json")
        current = result.get("boot") == boot_id()
        if current and not result.get("running"):
            return result["message"]
        if not enabled(var):
            return "自动识别已关闭"
        # An early boot failure (e.g. the app volume is not mounted yet)
        # may leave no report, or only the last progress message.
        state = subprocess.run(["systemctl", "show", UNIT, "-p", "ActiveState",
                                "-p", "Result", "-p", "UnitFileState"],
                               capture_output=True, text=True, timeout=2, check=True)
        props = dict(line.split("=", 1) for line in state.stdout.splitlines() if "=" in line)
        if props.get("ActiveState") == "failed":
            return "本次开机识别服务失败，" + props.get("Result", "未知原因")
        if current:
            return result["message"]
        return "本次开机尚无识别记录 · " + props.get("UnitFileState", "未注册")
    except ERRORS as error:
        return str(error)


def recover(root, var, sysfs=SYS, by_id=None):
    serials, online, known, _ = snapshot(var, sysfs, by_id)
    details = [f"常规识别后在线 {len(online)}/{len(serials)} 块登记盘"]
    attempted = 0
    last = {}
    for serial in sorted(serials - online):
        key = known.get(serial)
        if not key:
            details.append(f"{serial} 未记录端口，请先手动识别一次")
            continue
        controller = key[0]
        delay = last.get(controller, 0) + MIN_INTERVAL - time.monotonic()
        if controller in last and delay > 0:
            time.sleep(delay)
        registered, present, bindings, current = snapshot(var, sysfs, by_id)
        if serial not in registered:
            continue
        if serial in present:
            details.append(f"{serial} 已自行上线，跳过")
            continue
        candidates = [p for p in current if [p["controller"], p["index"]] == key]
        if len(candidates) != 1 or bindings.get(serial) != key or list(bindings.values()).count(key) != 1:
            details.append(f"{serial} 无法唯一定位登记端口")
            continue
        port = candidates[0]
        if port["occupied"]:
            details.append(f"{serial} 的登记端口已有设备，跳过")
            continue
        target = f"{serial} · {port['id']}"
        try:
            attempted += 1
            report(var, "；".join(details + [f"正在强制识别 {target}"]), running=True)
            identify(root, var, sysfs, port["id"])
            _, found, updated, _ = snapshot(var, sysfs, by_id)
            ok = serial in found and updated.get(serial) == key
            details.append(f"{target} " + ("已恢复" if ok else "未找到匹配的序列号"))
        except ERRORS as error:
            details.append(f"{target} 探测失败，{error}")
        finally:
            last[controller] = time.monotonic()
    details.insert(1, f"按登记端口强制探测 {attempted} 块")
    return "；".join(details)


def run(root, var, sysfs=SYS, by_id=None):
    if not enabled(var):
        return 0
    report(var, "正在执行开机自动识别", running=True)
    # Reserve time in the existing oneshot for registered ports even if
    # the legacy task stalls. Its lock is released when the child exits.
    try:
        result = subprocess.run([str(root / "bin/smr-manager"), "--root", str(root),
                                 "--var", str(var), "--task", "identify"], timeout=300)
        code = result.returncode
        prefix = "常规识别完成" if not code else f"常规识别退出码 {code}"
    except (OSError, subprocess.SubprocessError) as error:
        code, prefix = 1, f"常规识别失败，{error}"
    report(var, prefix + "；" + recover(root, var, sysfs, by_id))
    return code


def control(*args):
    subprocess.run(["systemctl", *args], check=True, timeout=20)


def install(root, var, system=SYSTEM):
    # A drop-in survives the production backend regenerating the base unit.
    folder = system / (UNIT + ".d")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "40-registered-ports.conf").write_text(
        "[Service]\nTimeoutStartSec=600\nExecStart=\n"
        f'ExecStart=/usr/bin/python3 "{root}/bin/boot_identify.py" run "{root}" "{var}"\n')
    control("daemon-reload")
    if enabled(var):
        control("enable", UNIT)
    remember(var)


def startup(root, var, system=SYSTEM):
    remember(var)
    if not enabled(var):
        return
    already_run = read(var / "identify-boot.json").get("boot") == boot_id()
    if not (system / UNIT).is_file():
        subprocess.run([str(root / "bin/smr-manager"), "--root", str(root), "--var", str(var),
                        "--task", "reconcile-services"], check=True, timeout=30)
    if not (system / (UNIT + ".d") / "40-registered-ports.conf").is_file():
        install(root, var, system)
    elif not (system / "multi-user.target.wants" / UNIT).exists():
        control("enable", UNIT)
    if already_run:
        return
    # Idempotent for an already active/activating oneshot. Never restart it.
    # Submit enabled downstream jobs together, preserving their After= order.
    following = [name for name in ("smr-manager-mapping.service", "smr-manager-automount.service")
                 if (system / "multi-user.target.wants" / name).exists()]
    control("start", "--no-block", UNIT, *following)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "run", "startup"))
    parser.add_argument("root", type=Path)
    parser.add_argument("var", type=Path)
    args = parser.parse_args()
    try:
        return {"install": install, "run": run, "startup": startup}[args.action](args.root, args.var)
    except ERRORS as error:
        message = f"自动识别 {args.action} 失败，{error}"
        if args.action == "run":
            report(args.var, message)
        else:
            print(message, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
