
import sys, types, json, tempfile, os
sys.path.insert(0, "app/bin")
import force_initialize as f

# --- fake database ---------------------------------------------------------
class FakeDB:
    def __init__(self, rows):
        self.rows = dict(rows)          # id -> uuid
        self.log = []
        self.delete_affects = None      # override for failure injection
    def psql(self, sql, check=True, timeout=120):
        self.log.append(sql)
        s = " ".join(sql.split())
        low = s.lower()
        if low.startswith("select id, coalesce(uuid"):
            return "\n".join("{}|{}".format(i, self.rows[i]) for i in sorted(self.rows))
        if low.startswith("select 1"):
            return "1"
        if low.startswith("with deleted as"):
            # psql -tA prints RETURNING rows plus the command tag, so the real
            # code asks a CTE for one count.  Mirror that shape here.
            import re
            m = re.search(r"id = (\d+) and uuid = '([^']*)'", s)
            if not m:
                raise AssertionError("delete without id+uuid guard: " + s)
            rid, uuid = int(m.group(1)), m.group(2)
            if self.rows.get(rid) == uuid:
                if self.delete_affects == 0:
                    return "0"
                del self.rows[rid]
                return "1"
            return "0"
        if low.startswith("delete from mount"):
            # parse id = N and uuid = 'X'
            import re
            m = re.search(r"id = (\d+) and uuid = '([^']*)'", s)
            if not m:
                raise AssertionError("delete without id+uuid guard: " + s)
            rid, uuid = int(m.group(1)), m.group(2)
            if self.rows.get(rid) == uuid:
                if self.delete_affects == 0:
                    return ""
                del self.rows[rid]
                return str(rid)
            return ""
        if low.startswith("insert into mount"):
            import re
            m = re.search(r"values \((\d+), '([^']*)'", s)
            rid, uuid = int(m.group(1)), m.group(2)
            self.rows[rid] = uuid
            return "INSERT 0 1"
        raise AssertionError("unexpected sql: " + s)

def install(db):
    f._psql = lambda sql, check=True, timeout=120: db.psql(sql)
    f._mount_backup = lambda: "/tmp/fake-backup.sql"

def vols(tmpdir, data):
    p = os.path.join(tmpdir, "volumes.json")
    with open(p, "w") as h:
        json.dump(data, h)
    return tmpdir

ok = 0
def check(name, fn):
    global ok
    try:
        fn()
        print("PASS " + name); ok += 1
    except AssertionError as e:
        print("FAIL " + name + " :: " + str(e))
    except Exception as e:
        print("ERROR " + name + " :: " + repr(e))

DM = "trim_11111111_2222_3333_4444_555555555555-0"
OTHER = "trim_99999999_8888_7777_6666_555555555555-0"

# 1. normal: row matches record
def t1():
    d = tempfile.mkdtemp()
    db = FakeDB({1: OTHER, 5: DM})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    c = f._claim_mount_row(d, "SER", entry)
    assert c["id"] == 5 and not c["drift"], c
check("claim: exact row is ours", t1)

# 2. id taken by someone else -> refuse
def t2():
    # The recorded id was reused by another storage space, so our row is gone.
    # The claim must answer "nothing of ours" (cleanup may proceed without
    # touching the table) instead of refusing forever, which would deadlock the
    # disk: the id is exactly what fnOS reuses after it purges a dead row.
    d = tempfile.mkdtemp()
    db = FakeDB({5: OTHER})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    c = f._claim_mount_row(d, "SER", entry)
    assert c["id"] is None, c
    assert "另一个存储空间" in c["message"], c["message"]
    assert db.rows == {5: OTHER}, "must not touch the table"
check("claim: reused id -> nothing of ours, table untouched", t2)

def t2b():
    # Our uuid is still in the table but on another id: claim it, do not guess.
    d = tempfile.mkdtemp()
    db = FakeDB({5: OTHER, 8: DM})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    c = f._claim_mount_row(d, "SER", entry)
    assert c["id"] == 8 and c["drift"], c
check("claim: reused id but our uuid elsewhere -> drift", t2b)

# 3. id drifted, our uuid elsewhere -> claim by uuid
def t3():
    d = tempfile.mkdtemp()
    db = FakeDB({7: DM})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    c = f._claim_mount_row(d, "SER", entry)
    assert c["id"] == 7 and c["drift"], c
check("claim: id drift resolved by uuid", t3)

# 4. row gone entirely -> no row, no drift
def t4():
    d = tempfile.mkdtemp()
    db = FakeDB({1: OTHER})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    c = f._claim_mount_row(d, "SER", entry)
    assert c["id"] is None, c
check("claim: manual deletion tolerated", t4)

# 5. invalid dm name -> refuse
def t5():
    d = tempfile.mkdtemp()
    db = FakeDB({5: DM})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": "trim_bad", "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    try:
        f._claim_mount_row(d, "SER", entry)
    except RuntimeError:
        return
    raise AssertionError("expected refusal")
check("claim: invalid dm name refused", t5)

# 6. insert refuses a taken id
def t6():
    db = FakeDB({5: OTHER}); install(db)
    try:
        f._insert_mount_row(5, DM, "SMR-X")
    except RuntimeError as e:
        assert "已被占用" in str(e), str(e)
        assert db.rows == {5: OTHER}
        return
    raise AssertionError("expected refusal")
check("insert: taken id refused", t6)

# 7. insert refuses a duplicate uuid
def t7():
    db = FakeDB({3: DM}); install(db)
    try:
        f._insert_mount_row(9, DM, "SMR-X")
    except RuntimeError as e:
        assert "已有 uuid" in str(e), str(e)
        assert db.rows == {3: DM}
        return
    raise AssertionError("expected refusal")
check("insert: duplicate uuid refused", t7)

# 8. delete with zero affected rows -> hard error
def t8():
    d = tempfile.mkdtemp()
    db = FakeDB({5: DM}); db.delete_affects = 0
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    try:
        f._delete_mount_row(d, "SER", entry)
    except RuntimeError as e:
        assert "影响 0 行" in str(e), str(e)
        return
    raise AssertionError("expected failure")
check("delete: zero affected rows is an error", t8)

# 9. delete is always id+uuid guarded
def t9():
    d = tempfile.mkdtemp()
    db = FakeDB({1: OTHER, 5: DM})
    install(db); vols(d, {"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}})
    entry = f.volumes(d)["SER"]
    f._delete_mount_row(d, "SER", entry)
    dels = [s for s in db.log if "delete from mount" in s.lower()]
    assert len(dels) == 1, dels
    assert "id = 5" in dels[0] and DM in dels[0], dels[0]
    assert db.rows == {1: OTHER}, db.rows
check("delete: guarded, leaves other rows", t9)

# 10. next id skips used ids
def t10():
    assert f._next_vol_id({}) == 1
    assert f._next_vol_id({1: "a", 2: "b"}) == 3
    assert f._next_vol_id({1: "a", 3: "b"}) == 4
check("next id: max+1, no id assumptions", t10)

# 11. no id-range assumptions anywhere in the source
def t11():
    text = open("app/bin/force_initialize.py").read()
    for bad in ("BETWEEN", "id <= 4", "id<=4", "id in (1", "id IN (1"):
        assert bad not in text, "found id-range assumption: " + bad
check("source: no id-range assumptions", t11)

# --- strict volumes.json ---------------------------------------------------
def t12():
    d = tempfile.mkdtemp()
    records, error = f.volumes_strict(d)
    assert records == {} and error == "", (records, error)
check("volumes_strict: missing file -> ({}, '')", t12)

def t13():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "volumes.json"), "w") as h:
        h.write("{not json")
    records, error = f.volumes_strict(d)
    assert records == {} and "无法解析" in error, (records, error)
    assert f.volumes(d) == {}, "lossy read stays available for display"
check("volumes_strict: corrupt file -> ({}, error)", t13)

def t14():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "volumes.json"), "w") as h:
        h.write("[1,2,3]")
    records, error = f.volumes_strict(d)
    assert records == {} and "不是对象" in error, (records, error)
check("volumes_strict: non-object -> ({}, error)", t14)

def t18():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "volumes.json"), "w") as h:
        json.dump({"SER": {"mode": "fnos-xfs", "dm": DM, "mount_id": 5}}, h)
    records, error = f.volumes_strict(d)
    assert error == "" and "SER" in records, (records, error)
check("volumes_strict: good file -> (records, '')", t18)

def t15():
    # corrupt volumes.json must make ownership checks fail loudly, not silently
    # decide that nothing belongs to us
    d = tempfile.mkdtemp()
    db = FakeDB({5: DM}); install(db)
    with open(os.path.join(d, "volumes.json"), "w") as h:
        h.write("{broken")
    try:
        f._claim_mount_row(d, "SER", {"mode": "fnos-xfs", "dm": DM, "mount_id": 5})
    except f.VolumeRecordError:
        return
    raise AssertionError("claim must refuse on corrupt volumes.json")
check("claim: corrupt volumes.json refuses instead of guessing", t15)

def t16():
    db = FakeDB({5: OTHER}); install(db)
    try:
        f._insert_mount_row(5, DM, "SMR-X")
    except f.MountRowConflict as e:
        assert "已被占用" in str(e), str(e)
        return
    raise AssertionError("id conflict must be a retryable MountRowConflict")
check("insert: id conflict is MountRowConflict (retryable)", t16)

def t17():
    text = open("app/bin/force_initialize.py").read() + open("app/bin/automount.py").read()
    for bad in ("/vol1", "/vol2", "/vol3", "/vol4"):
        assert bad not in text, "hardcoded volume check: " + bad
check("source: no hardcoded /vol1-/vol4 checks", t17)

print("\n%d/19 passed" % ok)
sys.exit(0 if ok == 19 else 1)
