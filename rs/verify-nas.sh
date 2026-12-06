#!/bin/bash
# smr-manager 重建版验证：全部隔离（bind-mount 覆盖 /etc 与 var），不写生产路径、不重启服务
BIN=/tmp/smr-rs/target/release/smr-manager
REALROOT=/usr/local/apps/@appcenter/smr-manager
REALVAR=/usr/local/apps/@appdata/smr-manager
export BIN REALROOT REALVAR

prepare() {
  rm -rf /tmp/v && mkdir -p /tmp/v/sysd /tmp/v/etc /tmp/v/expected /tmp/v/realvar
  cp -a /etc/systemd/system/smr-manager-identify.service /tmp/v/expected/ 2>/dev/null
  cp -a /etc/systemd/system/smr-manager-mapping.service /tmp/v/expected/ 2>/dev/null
  cp -a "$REALVAR/." /tmp/v/realvar/ 2>/dev/null
  printf '%s\n' '[Service]' "Environment=LD_PRELOAD=$REALROOT/compat/smr-parser.so" "Environment=SMR_ROOT=$REALROOT" "Environment=SMR_VAR=$REALVAR" > /tmp/v/expected/dropin.expected
  printf '%s\n' '#!/bin/sh' 'echo "CALL $*" >> /tmp/v/calls.log' 'case "$1" in' '  is-active) echo active; exit 0;;' '  is-enabled) echo enabled; exit 0;;' '  show) echo "Environment="; exit 0;;' '  *) exit 0;;' 'esac' > /tmp/v/stub
  chmod +x /tmp/v/stub
  : > /tmp/v/calls.log
}

# 让隔离副本进入「归属已开启 + 三块已登记原生盘」的状态（等同出厂/历史状态）
seed_on() {
python3 - <<'PYEOF'
import json
p = "/tmp/v/realvar/config.json"
c = json.load(open(p))
c["services"] = {"association": True, "identify": True, "mapping": True}
c["disks"] = [
 {"serial":"VEGB6D7Y","id":"/dev/disk/by-id/ata-HGST_HSH721414ALE6M0_VEGB6D7Y","dm":"SMR_VEGB6D7Y","vg":"trim_b489d07b_ddd5_425c_8b23_a06bfc6da1d9","uuid":"decc708c-d3c9-413f-8a4d-e0296add15c4","mode":"native"},
 {"serial":"VEGDW3MY","id":"/dev/disk/by-id/ata-HGST_HSH721414ALN6M0_VEGDW3MY","dm":"SMR_VEGDW3MY","vg":"trim_03312fde_5b3e_433b_886d_ef76816115c5","uuid":"aedb1ab8-941e-4b30-95af-35d97bb8c4b2","mode":"native"},
 {"serial":"VEGBH9EY","id":"/dev/disk/by-id/ata-HGST_HSH721414ALE6M0_VEGBH9EY","dm":"SMR_VEGBH9EY","vg":"trim_6689a368_bb9b_444e_aedc_c5ec6e2814e3","uuid":"afbcfcd3-d1b8-4b80-a43e-921e77683a27","mode":"native"}
]
json.dump(c, open(p, "w"), indent=2, ensure_ascii=False)
PYEOF
  printf 'enabled\n' > /tmp/v/realvar/association.enabled
}

ns() {
  unshare -m --propagation private bash -c '
    mount --bind /tmp/v/sysd /etc/systemd/system
    mount --bind /tmp/v/etc /etc/smr-manager
    mount --bind /tmp/v/realvar "$REALVAR"
    mount --bind /tmp/v/stub /usr/bin/systemctl
    mount --bind /tmp/v/stub /usr/bin/systemd-run
    "$@"
  ' -- "$@"
}

case "${1:-}" in
  units)
    prepare
    echo "=== A1) reconcile-services（真 root/var，隔离 /etc）单元比对 ==="
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services
    echo "rc=$?"
    diff /tmp/v/expected/smr-manager-identify.service /tmp/v/sysd/smr-manager-identify.service && echo "IDENTIFY_UNIT_EXACT"
    diff /tmp/v/expected/smr-manager-mapping.service /tmp/v/sysd/smr-manager-mapping.service && echo "MAPPING_UNIT_EXACT"
    echo "--- systemctl 调用:"; cat /tmp/v/calls.log
    ;;
  dropin-on)
    prepare; seed_on
    echo "=== A2) 归属开启 → 写 drop-in（真路径，隔离 /etc + var 副本）==="
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services
    echo "rc=$?"
    P=/tmp/v/sysd/trim_main.service.d/70-smr-manager.conf
    ls -l "$P" 2>&1
    echo "--- 内容 (cat -A):"; cat -A "$P" 2>&1
    echo "--- 字节数:"; wc -c < "$P" 2>&1
    echo "--- md5:"; md5sum "$P" 2>&1
    echo "--- 与生产版实测字节比对:"; diff /tmp/v/expected/dropin.expected "$P" && echo "DROPIN_EXACT"
    echo "--- 幂等（第二次应无变化）:"; ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services; echo "rc=$?"
    ;;
  dropin-off)
    prepare; seed_on
    mkdir -p /tmp/v/sysd/trim_main.service.d
    cp /tmp/v/expected/dropin.expected /tmp/v/sysd/trim_main.service.d/70-smr-manager.conf
    rm -f /tmp/v/realvar/association.enabled
    echo "=== A3) 归属关闭 → 删除 drop-in ==="
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services
    echo "rc=$?"
    echo "--- drop-in 目录:"; ls -la /tmp/v/sysd/trim_main.service.d/ 2>&1
    if [ -e /tmp/v/sysd/trim_main.service.d/70-smr-manager.conf ]; then echo "STILL_PRESENT_BAD"; else echo "DROPIN_REMOVED"; fi
    ;;
  gate)
    prepare
    echo "=== A4) 门控逐项（归属开但条件不满足）==="
    seed_on
    mkdir -p /tmp/v/empty
    echo "--- (a) 缺原生盘:"
    python3 -c "import json;p='/tmp/v/realvar/config.json';c=json.load(open(p));c['disks']=[];json.dump(c,open(p,'w'),indent=2)"
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services | grep -E "归属|rc"
    echo "--- (b) 缺 storage.hdl:"
    prepare; seed_on; mkdir -p /tmp/v/empty
    unshare -m --propagation private bash -c '
      mount --bind /tmp/v/sysd /etc/systemd/system
      mount --bind /tmp/v/etc /etc/smr-manager
      mount --bind /tmp/v/realvar "$REALVAR"
      mount --bind /tmp/v/empty /usr/trim/bin/handlers
      mount --bind /tmp/v/stub /usr/bin/systemctl
      mount --bind /tmp/v/stub /usr/bin/systemd-run
      "$BIN" --root "$REALROOT" --var "$REALVAR" --task reconcile-services
    ' | grep -E "归属"
    ;;
  identify)
    prepare; seed_on
    echo "=== A5) --task identify（三块盘已登记，不应产生任何映射动作）==="
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task identify
    echo "rc=$?"
    echo "--- 隔离 var 的 journal/config 变化:"
    ls /tmp/v/realvar/journal 2>&1 | tail -3
    grep -c native /tmp/v/realvar/native.conf 2>&1 || true
    ;;
  http)
    prepare; seed_on
    echo "=== A6) HTTP /api/state + /api/action（隔离 root/var）==="
    rm -rf /tmp/v/approot /tmp/v/appvar && mkdir -p /tmp/v/approot /tmp/v/appvar
    cp -a "$REALROOT/compat" /tmp/v/approot/ 2>/dev/null
    mkdir -p /tmp/v/approot/bin && cp "$BIN" /tmp/v/approot/bin/smr-manager
    "$BIN" --root /tmp/v/approot --var /tmp/v/appvar --sysfs /sys &
    DPID=$!
    for i in $(seq 1 40); do [ -S /tmp/v/approot/app.sock ] && break; sleep 0.2; done
    python3 - "$DPID" <<'PYEOF'
import socket, json, sys
CR, LF = chr(13), chr(10)
def call(method, path, body=None, headers=None):
    hdr = headers or {}
    req = method + " " + path + " HTTP/1.1" + CR+LF + "Host: localhost" + CR+LF
    for k, v in hdr.items():
        req += k + ": " + v + CR+LF
    data = body.encode() if body else b""
    if body is not None:
        req += "Content-Length: " + str(len(data)) + CR+LF
    req += "Connection: close" + CR+LF+CR+LF
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect("/tmp/v/approot/app.sock")
    s.sendall(req.encode() + data)
    buf = b""
    while True:
        b = s.recv(65536)
        if not b: break
        buf += b
    head, _, body2 = buf.partition(b"\r\n\r\n")
    return head.split(b"\r\n")[0].decode(), body2
st, body = call("GET", "/api/state")
print("GET /api/state ->", st)
state = json.loads(body)
print("  version =", state.get("version"))
print("  services =", state.get("services"))
print("  association_supported =", state.get("association_supported"))
print("  disks =", len(state.get("disks") or []))
print("  csrf[:8] =", (state.get("csrf") or "")[:8])
tok = state.get("csrf")
st2, body2 = call("POST", "/api/action", json.dumps({"action": "identify"}), {"Content-Type": "application/json", "X-CSRF-Token": tok})
print("POST /api/action identify ->", st2, body2[:80].decode("utf-8", "replace"))
st3, body3 = call("POST", "/api/action", json.dumps({"action": "identify"}))
print("POST without CSRF ->", st3)
PYEOF
    kill $DPID 2>/dev/null
    sleep 0.3
    kill -9 $DPID 2>/dev/null
    ;;
  gateway)
    prepare
    echo "=== A7) 现有 Python 网关代理到重建后端（网关代码未改）==="
    rm -rf /tmp/v/gw && mkdir -p /tmp/v/gw/bin /tmp/v/gw/var /tmp/v/gw/compat
    cp -a "$REALROOT/bin/." /tmp/v/gw/bin/ 2>/dev/null
    rm -f /tmp/v/gw/bin/smr-manager
    cp "$BIN" /tmp/v/gw/bin/smr-manager
    chmod +x /tmp/v/gw/bin/smr-manager
    cp -a "$REALROOT/compat/smr-parser.so" /tmp/v/gw/compat/ 2>/dev/null
    cp -a "$REALROOT/compat/dmzadm" /tmp/v/gw/compat/ 2>/dev/null
    cp -a "$REALROOT/www" /tmp/v/gw/www 2>/dev/null
    SMR_SKIP_STARTUP_IDENTIFY=1 python3 /tmp/v/gw/bin/usb-gateway.py --root /tmp/v/gw --var /tmp/v/gw/var > /tmp/v/gw.log 2>&1 &
    GPID=$!
    for i in $(seq 1 60); do [ -S /tmp/v/gw/usb-gateway.sock ] && break; sleep 0.25; done
    ls -la /tmp/v/gw/*.sock 2>&1
    python3 - <<'PYEOF'
import socket, json
CR, LF = chr(13), chr(10)
def call(method, path, body=None, headers=None):
    req = method + " " + path + " HTTP/1.1" + CR+LF + "Host: 127.0.0.1" + CR+LF
    for k, v in (headers or {}).items():
        req += k + ": " + v + CR+LF
    data = body.encode() if body else b""
    if body is not None:
        req += "Content-Length: " + str(len(data)) + CR+LF
    req += "Connection: close" + CR+LF+CR+LF
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(20)
    s.connect("/tmp/v/gw/usb-gateway.sock")
    s.sendall(req.encode() + data)
    buf = b""
    while True:
        b = s.recv(65536)
        if not b: break
        buf += b
    head, _, body2 = buf.partition(b"\r\n\r\n")
    return head.split(b"\r\n")[0].decode(), body2
st, body = call("GET", "/app/smr-manager/api/state")
print("gateway GET /app/smr-manager/api/state ->", st)
try:
    state = json.loads(body)
    print("  version =", state.get("version"), " services =", state.get("services"),
          " disks =", len(state.get("disks") or []), " csrf_len =", len(state.get("csrf") or ""))
    tok = state.get("csrf")
except Exception as e:
    print("  body:", body[:300], e); tok = None
if tok:
    st2, body2 = call("POST", "/app/smr-manager/api/action",
                      json.dumps({"action": "identify"}),
                      {"Content-Type": "application/json", "X-CSRF-Token": tok})
    print("gateway POST /api/action ->", st2, body2[:120].decode("utf-8", "replace"))
    st3, _ = call("POST", "/app/smr-manager/api/action", json.dumps({"action": "identify"}))
    print("gateway POST without CSRF ->", st3)
PYEOF
    echo "--- 网关日志:"; tail -5 /tmp/v/gw.log
    kill $GPID 2>/dev/null; sleep 0.5; kill -9 $GPID 2>/dev/null
    pkill -f "/tmp/v/gw/bin/smr-manager" 2>/dev/null
    ;;
  unregister)
    prepare; seed_on
    mkdir -p /tmp/v/sysd /tmp/v/etc
    cp /tmp/v/expected/smr-manager-identify.service /tmp/v/sysd/
    cp /tmp/v/expected/smr-manager-mapping.service /tmp/v/sysd/
    mkdir -p /tmp/v/sysd/trim_main.service.d
    cp /tmp/v/expected/dropin.expected /tmp/v/sysd/trim_main.service.d/70-smr-manager.conf
    printf '0x197b|0x0585|0x197b|0x0000|pci0000:00/1d.0/00.0 1 0\n' > /tmp/v/etc/controllers
    printf 'off\n' > /tmp/v/etc/alpm
    echo "=== A8) --task unregister（全隔离：/etc/systemd/system + /etc/smr-manager + var）==="
    ns "$BIN" --root "$REALROOT" --var "$REALVAR" --task unregister
    echo "rc=$?"
    echo "--- 剩余 systemd 单元:"; ls /tmp/v/sysd/
    echo "--- 剩余 drop-in:"; ls -la /tmp/v/sysd/trim_main.service.d/
    echo "--- 剩余 /etc/smr-manager:"; ls -la /tmp/v/etc/
    echo "--- systemctl:"; cat /tmp/v/calls.log
    ;;
  *)
    echo "usage: $0 units|dropin-on|dropin-off|gate|identify|http|gateway|unregister"
    ;;
esac
