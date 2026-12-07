#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <mntent.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
#include <unistd.h>
#include <dirent.h>
#include <errno.h>
#include <stdarg.h>

/* Version-resilient interposer for the fnOS storage handler.
 *
 * Earlier revisions matched call sites by hard-coded code offsets plus a
 * storage.hdl build-id.  Both change on every fnOS release, so the interposer
 * silently stopped firing after an upgrade.  This revision keys on things that
 * survive a rebuild:
 *
 *   - which *module* a caller belongs to (dladdr path), not where inside it
 *   - the *shape* of the JSON document being written, not the call site
 *   - a runtime ABI round-trip before trusting the PPJson layout
 *
 * If the ABI probe fails, every hook degrades to a pass-through: the handler
 * keeps working and simply reports what fnOS itself computed.
 */

#define STORAGE_HANDLER "/usr/trim/bin/handlers/storage.hdl"

__attribute__((constructor)) static void main_only(void) {
 const char *p = getenv("LD_PRELOAD");
 if (p && strstr(p, "smr-parser") && program_invocation_short_name &&
     !strcmp(program_invocation_short_name, "trim"))
  unsetenv("LD_PRELOAD");
}

/* Diagnostics stay compiled in but cost nothing unless asked for. */
static void debugf(const char *fmt, ...) {
 static int on = -1;
 if (on < 0) {
  const char *flag = getenv("SMR_PARSER_DEBUG");
  on = flag && *flag && strcmp(flag, "0");
 }
 if (!on) return;
 va_list ap;
 va_start(ap, fmt);
 fputs("smr-parser: ", stderr);
 vfprintf(stderr, fmt, ap);
 fputc('\n', stderr);
 va_end(ap);
}

static int switched_off(void) {
 static int cached = -1;
 if (cached < 0) {
  const char *off = getenv("SMR_PARSER_DISABLE");
  cached = off && *off && strcmp(off, "0");
 }
 return cached;
}

static __thread char physical[64];

static int identity(const char *disk, const char *serial, const char *id) {
 char path[256], line[512], needle[128];
 FILE *f;
 snprintf(path, sizeof(path), "/sys/class/block/%s/device", disk);
 char real[PATH_MAX];
 if (!realpath(path, real)) return 0;
 snprintf(path, sizeof(path), "/sys/class/block/%s/queue/zoned", disk);
 f = fopen(path, "r");
 if (!f) return 0;
 int zoned = fgets(line, sizeof(line), f) && !strcmp(line, "host-managed\n");
 fclose(f);
 if (!zoned) return 0;
 snprintf(path, sizeof(path), "/sys/class/block/%s/dev", disk);
 f = fopen(path, "r");
 if (!f) return 0;
 if (!fgets(line, sizeof(line), f)) { fclose(f); return 0; }
 fclose(f);
 line[strcspn(line, "\n")] = 0;
 if (strlen(line) > 32) return 0;
 snprintf(path, sizeof(path), "/run/udev/data/b%.32s", line);
 f = fopen(path, "r");
 if (!f) return 0;
 int ok = 0;
 snprintf(needle, sizeof(needle), "E:ID_SERIAL_SHORT=%s\n", serial);
 while (fgets(line, sizeof(line), f))
  if (!strcmp(line, needle)) ok = 1;
 fclose(f);
 if (!realpath(id, real) || strcmp(strrchr(real, '/') + 1, disk)) return 0;
 return ok;
}

/* True when the immediate caller lives inside the storage handler.
 * Module membership is stable across rebuilds; offsets inside it are not. */
static int from_storage(void *ret) {
 Dl_info info;
 if (!dladdr(ret, &info) || !info.dli_fname) return 0;
 return !strcmp(info.dli_fname, STORAGE_HANDLER);
}

static const char *registered_disk(const char *p, char *verified_serial) {
 const char *ordinary = NULL;
 char serial[65], dmName[128], vg[128], uuid[64], id[256], line[1024], conf[512];
 const char *var = getenv("SMR_VAR");
 if (!var) var = "/var/apps/com-dawnings-hm-smr-helper/var";
 snprintf(conf, sizeof(conf), "%s/association.enabled", var);
 if (access(conf, F_OK)) return (char *)ordinary;
 snprintf(conf, sizeof(conf), "%s/native.conf", var);
 FILE *cf = fopen(conf, "r");
 if (!cf) return (char *)ordinary;
 int found = 0;
 while (fgets(line, sizeof(line), cf)) {
  if (sscanf(line, "%64s %127s %127s %63s %255s", serial, dmName, vg, uuid, id) != 5)
   continue;
  char expectedPV[256];
  snprintf(expectedPV, sizeof(expectedPV), "/dev/mapper/%s", dmName);
  if (!strcmp(p, expectedPV)) { found = 1; break; }
 }
 fclose(cf);
 if (!found) return (char *)ordinary;

 char real[PATH_MAX], path[256];
 if (!realpath(p, real)) return (char *)ordinary;
 const char *dm = strrchr(real, '/');
 if (!dm || strncmp(++dm, "dm-", 3)) return (char *)ordinary;
 snprintf(path, sizeof(path), "/sys/class/block/%s/slaves", dm);
 DIR *dir = opendir(path);
 if (!dir) return (char *)ordinary;
 struct dirent *entry;
 int count = 0;
 while ((entry = readdir(dir)))
  if (entry->d_name[0] != '.') count++;
 closedir(dir);
 if (count != 1) return (char *)ordinary;

 snprintf(path, sizeof(path), "%s", id);
 if (!realpath(path, real)) return (char *)ordinary;
 const char *disk = strrchr(real, '/');
 if (!disk || strlen(++disk) >= sizeof(physical) || !identity(disk, serial, id))
  return (char *)ordinary;
 char raw[64];
 strcpy(raw, disk);

 char mapped[PATH_MAX];
 if (!realpath(p, mapped)) return (char *)ordinary;
 dm = strrchr(mapped, '/') + 1;
 snprintf(path, sizeof(path), "/sys/class/block/%s/slaves/%s", dm, raw);
 if (access(path, F_OK)) return (char *)ordinary;
 snprintf(path, sizeof(path), "/sys/class/block/%s/dm/name", dm);
 FILE *f = fopen(path, "r");
 if (!f) return (char *)ordinary;
 char name[128], expected[130];
 snprintf(expected, sizeof(expected), "%s\n", dmName);
 int ok = fgets(name, sizeof(name), f) && !strcmp(name, expected);
 fclose(f);
 if (!ok) return (char *)ordinary;

 if (verified_serial) strcpy(verified_serial, serial);
 strcpy(physical, raw);
 return physical;
}

/* fnOS asks for the basename of the mapped device while attributing a volume
 * to a disk.  Returning the raw disk name there is what makes the SMR disk show
 * up as the volume's member.  Scope it to callers inside the storage handler so
 * unrelated basename() users keep seeing the mapper name. */
char *basename(const char *path) {
 if (!*path) return ".";
 const char *slash = strrchr(path, '/');
 if (!switched_off() && !strncmp(path, "/dev/mapper/", 12) &&
     from_storage(__builtin_return_address(0))) {
  const char *disk = registered_disk(path, NULL);
  if (disk) return (char *)disk;
 }
 return (char *)(slash ? slash + 1 : path);
}

static int dm_device(const char *name) {
 return !strncmp(name, "dm-", 3) && name[3] &&
        strspn(name + 3, "0123456789") == strlen(name + 3);
}

static int attribute(const char *device, const char *key, char *value, size_t capacity) {
 char path[256];
 int length = snprintf(path, sizeof(path), "/sys/class/block/%s/%s", device, key);
 if (length < 0 || (size_t)length >= sizeof(path)) return 0;
 FILE *file = fopen(path, "r");
 if (!file) return 0;
 int ok = fgets(value, capacity, file) != NULL;
 fclose(file);
 if (!ok) return 0;
 value[strcspn(value, "\r\n")] = '\0';
 return *value != '\0';
}

static const char *linear_member(const char *device, const char *mapper, char serial[65]) {
 if (!dm_device(device)) return NULL;
 char value[160];
 if (!attribute(device, "dm/uuid", value, sizeof(value)) || strncmp(value, "LVM-", 4))
  return NULL;
 if (!attribute(device, "dm/name", value, sizeof(value)) || strcmp(value, mapper))
  return NULL;

 char path[256], slave[64] = "";
 snprintf(path, sizeof(path), "/sys/class/block/%s/slaves", device);
 DIR *dir = opendir(path);
 if (!dir) return NULL;
 int count = 0;
 struct dirent *entry;
 while ((entry = readdir(dir))) {
  if (entry->d_name[0] == '.') continue;
  ++count;
  if (strlen(entry->d_name) < sizeof(slave)) strcpy(slave, entry->d_name);
 }
 closedir(dir);
 if (count != 1 || !dm_device(slave) ||
     !attribute(slave, "dm/name", value, sizeof(value)) || strncmp(value, "SMR_", 4) ||
     strspn(value, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.+-") != strlen(value))
  return NULL;
 snprintf(path, sizeof(path), "/dev/mapper/%s", value);
 return registered_disk(path, serial);
}

static unsigned long block_number(const char *disk, const char *key) {
 char value[64], *end;
 if (!attribute(disk, key, value, sizeof(value))) return 0;
 errno = 0;
 unsigned long number = strtoul(value, &end, 10);
 return !errno && !*end ? number : 0;
}

struct json_api {
 void *(*key)(void *, const char *);
 void *(*index)(void *, unsigned long);
 size_t (*size)(void *);
 void (*create)(void *, void *);
 void (*destroy)(void *);
 void *(*string)(void *, const char *);
 void *(*number)(void *, unsigned long);
 void (*append)(void *, void *);
};

static const char *json_string(void *value) {
 /* No const string accessor is exported, so this uses PPJson's virtual
  * "as string" slot.  abi_ok() validates that assumption before any use. */
 void **vtable = *(void ***)value;
 const char *(*read_string)(void *, const char *) = vtable[0x98 / sizeof(void *)];
 return read_string(value, "");
}

static struct json_api json_api(void) {
 return (struct json_api) {
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueixEPKc"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueixEm"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValue4sizeEv"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueC1ERNS_11MutDocumentE"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueD1Ev"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueaSEPKc"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValueaSEm"),
  dlsym(RTLD_NEXT, "_ZN6PPJson8MutValue6appendERS0_"),
 };
}

static int json_ready(struct json_api api) {
 return api.key && api.index && api.size && api.create && api.destroy &&
        api.string && api.number && api.append;
}

/* Round-trip a known string through the JSON layer.  A wrong vtable slot would
 * otherwise turn every read into garbage or a crash; here it just disables us. */
static int abi_ok(void *doc) {
 static __thread int state; /* 0 = untested, 1 = usable, -1 = unusable */
 if (state) return state > 0;
 const struct json_api api = json_api();
 if (!json_ready(api)) { state = -1; return 0; }
 _Alignas(16) unsigned char probe[256];
 api.create(probe, doc);
 api.string(api.key(probe, "smrAbiProbe"), "smr-abi-probe");
 const char *back = json_string(api.key(probe, "smrAbiProbe"));
 state = (back && !strcmp(back, "smr-abi-probe")) ? 1 : -1;
 debugf("abi probe %s (read back %s)", state > 0 ? "OK" : "FAILED",
        back ? back : "(null)");
 api.destroy(probe);
 return state > 0;
}

/* Level this interposer reports for a single-member Host-SMR volume.
 * Only the value we write is changed here; the match below still accepts
 * whatever the handler computed, because that is how the volume is found. */
#define SMR_VOLUME_LEVEL "basic"

static int volume_level_matches(const char *level) {
 return level && (!strcmp(level, "linear") || !strcmp(level, "basic"));
}

/* Defined below, next to the damage-state repair: used by both member fillers. */
static int owned_mapping(const char *uuid);
static const char *owned_linear_member(const char *mapper, char serial[65]);

static void populate_members(void *doc, void *root) {
 const struct json_api api = json_api();
 if (!json_ready(api)) return;

 void *volumes = api.key(root, "array");
 for (size_t i = 0; i < api.size(volumes); ++i) {
  void *volume = api.index(volumes, i);
  char serial[65];
  const char *disk = NULL;
  if (volume_level_matches(json_string(api.key(volume, "level"))))
   disk = linear_member(json_string(api.key(volume, "name")),
                        json_string(api.key(volume, "uuid")), serial);
  /* fnos-xfs 空间没有 LVM 元数据，linear_member() 必然返回 NULL；
     这时用 volumes.json + dm 的 slave 反查成员盘。*/
  if (!disk)
   disk = owned_linear_member(json_string(api.key(volume, "uuid")), serial);
  if (!disk) continue;

  void *members = api.key(volume, "disk");
  if (api.size(members)) continue;
  char model[128];
  unsigned long sectors = block_number(disk, "size");
  if (!sectors || sectors > ULONG_MAX / 512 ||
      !attribute(disk, "device/model", model, sizeof(model))) continue;
  size_t length = strlen(model);
  while (length && model[length - 1] == ' ') model[--length] = '\0';

  _Alignas(16) unsigned char member[256];
  api.create(member, doc);
  api.string(api.key(member, "name"), disk);
  api.string(api.key(member, "serialNumber"), serial);
  api.string(api.key(member, "modelName"), model);
  api.string(api.key(member, "type"), "HDD");
  api.string(api.key(member, "protocol"), "SATA");
  api.number(api.key(member, "size"), sectors * 512);
  api.number(api.key(member, "logicalBlockSize"), block_number(disk, "queue/logical_block_size"));
  api.number(api.key(member, "physicalBlockSize"), block_number(disk, "queue/physical_block_size"));
  api.append(members, member);
  api.destroy(member);
  debugf("member filled: %s -> %s (serial %s)",
         json_string(api.key(volume, "uuid")), disk, serial);
 }
}

/* Resource Monitor renders disk[].storage; fill it for SMR-backed volumes. */
static void populate_usage(void *doc, void *root) {
 const struct json_api api = json_api();
 if (!json_ready(api)) return;
 FILE *mounts = setmntent("/proc/self/mounts", "r");
 if (!mounts) return;
 void *disks = api.key(root, "disk");
 struct mntent mount;
 char buffer[8192];
 while (getmntent_r(mounts, &mount, buffer, sizeof(buffer))) {
  const char *dir = mount.mnt_dir, *source = mount.mnt_fsname;
  if (strncmp(dir, "/vol", 4) || dir[4] < '1' || dir[4] > '9' ||
      strspn(dir + 4, "0123456789") != strlen(dir + 4) ||
      strncmp(source, "/dev/mapper/trim_", 17))
   continue;
  /* native 空间挂在 btrfs 上；fnos-xfs 空间挂在 xfs/f2fs 上，同样要把
     disk[].storage 填出来，否则飞牛硬盘页只会显示「未使用」。*/
  int native_fs = !strcmp(mount.mnt_type, "btrfs");
  int owned_fs = !strcmp(mount.mnt_type, "xfs") || !strcmp(mount.mnt_type, "f2fs");
  if (!native_fs && !owned_fs) continue;
  errno = 0;
  unsigned long id = strtoul(dir + 4, NULL, 10);
  if (errno || id > UINT_MAX) continue;
  char resolved[PATH_MAX], serial[65];
  if (!realpath(source, resolved)) continue;
  const char *device = strrchr(resolved, '/');
  if (!device) continue;
  const char *mapper = source + 12;
  const char *disk = linear_member(device + 1, mapper, serial);
  /* 兜底不能只看 owned_fs。
   *
   * fnos-btrfs（dm-linear + btrfs 区带）的文件系统也是 btrfs，于是上面会走
   * native_fs 分支、用 linear_member() 去查 LVM——而它没有 LVM 元数据，必然
   * 返回 NULL。原来这里用 owned_fs 挡住兜底，结果 fnos-btrfs 空间的成员盘
   * 填不出来，飞牛硬盘页显示「未使用」。
   *
   * owned_linear_member() 本身有严格校验（dm 只能有一个 slave，且 slave 必须
   * 是裸盘而不是另一层 dm/md），所以对真正的 LVM 空间不会误判，可以无条件兜底。
   */
  if (!disk) disk = owned_linear_member(mapper, serial);
  if (!disk) continue;

  for (size_t i = 0; i < api.size(disks); ++i) {
   void *record = api.index(disks, i);
   if (strcmp(json_string(api.key(record, "name")), disk)) continue;
   const char *listed_serial = json_string(api.key(record, "serialNumber"));
   if (*listed_serial && strcmp(listed_serial, serial)) continue;
   void *storage = api.key(record, "storage");
   if (api.size(storage)) continue;
   _Alignas(16) unsigned char member[256];
   api.create(member, doc);
   api.number(api.key(member, "storId"), id);
   api.string(api.key(member, "storUuid"), mapper);
   api.string(api.key(member, "storName"), device + 1);
   api.string(api.key(member, "arrState"), "in_sync");
   api.string(api.key(member, "level"), SMR_VOLUME_LEVEL);
   api.append(storage, member);
   api.destroy(member);
  }
 }
 endmntent(mounts);
}

/* Dispatch on document shape instead of on the caller's address.
 * Both builders are idempotent and no-op when their array is absent. */

/* ---------------------------------------------------------------------------
 * Correct the damage badge for fnos-xfs volumes.
 *
 * fnOS decides "broken" in fill_linear_state(): for every array element whose
 * level is linear/basic it runs `pvs` and counts the physical volumes whose
 * vg_name equals the element's uuid up to the first '-'.  A fnOS linear space
 * is an LVM volume group named trim_<uuid>; a fnos-xfs space is a bare
 * dm-linear mapping with no LVM metadata at all, so the count is always zero
 * and the space is reported as broken even though it is mounted and healthy.
 *
 * The pvs filter in bin/pvs_decoy.py fixes the report itself, which is the
 * primary fix.  This is the belt to that braces: after the handler built the
 * document, any array element that volumes.json says belongs to this app gets
 * arrayState "normal" and brokenFix 0.
 *
 * brokenFix is the important half.  It is what enables fnOS's "repair" action,
 * and that action runs LVM/mdadm commands - on a bare XFS volume those write
 * LVM metadata over the filesystem.  Clearing it disables the button.
 *
 * Ownership is decided only by the dm name recorded in volumes.json, never by
 * an id range or by a guess: an element we cannot prove is ours is left alone.
 * ------------------------------------------------------------------------- */

static const char *var_dir(void) {
 const char *env = getenv("SMR_VAR");
 static char chosen[512];

 if (env && *env) return env;
 if (chosen[0]) return chosen;
 const char *candidates[] = {
  "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper",
  "/var/apps/com-dawnings-hm-smr-helper/var",
  NULL,
 };
 for (int i = 0; candidates[i]; ++i)
  if (!access(candidates[i], F_OK)) {
   snprintf(chosen, sizeof(chosen), "%s", candidates[i]);
   return chosen;
  }
 return "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper";
}

/* True when volumes.json holds a record whose dm name is exactly this uuid. */
static int owned_mapping(const char *uuid) {
 if (!uuid || !*uuid) return 0;
 if (strncmp(uuid, "trim_", 5)) return 0;
 char path[600];
 snprintf(path, sizeof(path), "%s/volumes.json", var_dir());
 FILE *handle = fopen(path, "r");
 if (!handle) return 0;

 char needle[300];
 snprintf(needle, sizeof(needle), "\"dm\": \"%s\"", uuid);

 char line[1024];
 int found = 0;
 while (fgets(line, sizeof(line), handle))
  if (strstr(line, needle)) { found = 1; break; }
 fclose(handle);
 return found;
}


/* Resolve the member disk of a fnos-xfs space.
 *
 * linear_member() above matches the dm-zoned + LVM layout a native space uses:
 * the element's dm name carries an LVM-* dm uuid and its slave is the SMR_
 * mapping. A fnos-xfs space is one dm-linear mapping straight onto a bare SMR
 * disk, so there is no LVM metadata, linear_member() returns NULL, and fnOS
 * shows the space with no member disk - its disk page calls the disk unused.
 *
 * This resolves the same facts from the kernel: the mapping's single slave is
 * the physical disk, and that disk's by-id symlink carries the serial. The
 * ownership check keeps it honest: the mapping must be recorded in
 * volumes.json, so a space this app did not create is never touched. It also
 * only runs after linear_member() failed, which rules out every native space.
 */
static const char *owned_linear_member(const char *mapper, char serial[65]) {
 if (!mapper || !*mapper) return NULL;
 if (!owned_mapping(mapper)) return NULL;

 /* volumes.json names the mapping; sysfs only knows the kernel name dm-N. */
 char link[320], real[PATH_MAX];
 snprintf(link, sizeof(link), "/dev/mapper/%s", mapper);
 if (!realpath(link, real)) return NULL;
 const char *kernel = strrchr(real, '/');
 if (!kernel) return NULL;
 ++kernel;
 if (strncmp(kernel, "dm-", 3)) return NULL;

 char path[512];
 snprintf(path, sizeof(path), "/sys/class/block/%s/slaves", kernel);
 DIR *dir = opendir(path);
 if (!dir) return NULL;
 char slave[64] = "";
 int count = 0;
 struct dirent *entry;
 while ((entry = readdir(dir))) {
  if (entry->d_name[0] == '.') continue;
  ++count;
  if (strlen(entry->d_name) < sizeof(slave)) strcpy(slave, entry->d_name);
 }
 closedir(dir);
 if (count != 1 || !slave[0]) return NULL;

 /* The slave must be the disk itself. A dm or md slave means a native space,
    which linear_member() would have matched already; refusing here keeps the
    two paths from ever crossing. */
 snprintf(path, sizeof(path), "/sys/class/block/%s/dm", slave);
 if (!access(path, F_OK)) return NULL;
 snprintf(path, sizeof(path), "/sys/class/block/%s/md", slave);
 if (!access(path, F_OK)) return NULL;

 static char resolved[64];
 snprintf(resolved, sizeof(resolved), "%s", slave);

 snprintf(serial, 65, "%s", "");
 char devpath[80];
 snprintf(devpath, sizeof(devpath), "/dev/%s", slave);
 DIR *ids = opendir("/dev/disk/by-id");
 if (ids) {
  char best[65] = "";
  while ((entry = readdir(ids))) {
   if (strncmp(entry->d_name, "ata-", 4)) continue;
   char idlink[512], idreal[PATH_MAX];
   snprintf(idlink, sizeof(idlink), "/dev/disk/by-id/%s", entry->d_name);
   if (!realpath(idlink, idreal)) continue;
   if (strcmp(idreal, devpath)) continue;
   const char *tail = strrchr(entry->d_name, '_');
   if (!tail || !tail[1]) continue;
   if (strlen(tail + 1) < sizeof(best)) snprintf(best, sizeof(best), "%s", tail + 1);
  }
  closedir(ids);
  if (best[0]) snprintf(serial, 65, "%s", best);
 }
 debugf("owned member: %s -> %s (serial %s)", mapper, resolved, serial);
 return resolved;
}

/* Rewrite the damage state of our own linear volumes in the outgoing document. */
static void repair_linear_state(void *doc, void *root) {
 const struct json_api api = json_api();
 if (!json_ready(api)) return;

 void *volumes = api.key(root, "array");
 size_t total = api.size(volumes);
 for (size_t i = 0; i < total && i < 8; ++i) {
  void *probe = api.index(volumes, i);
  debugf("array[%zu] level=%s uuid=%s state=%s fix=%s", i,
         json_string(api.key(probe, "level")) ? json_string(api.key(probe, "level")) : "-",
         json_string(api.key(probe, "uuid")) ? json_string(api.key(probe, "uuid")) : "-",
         json_string(api.key(probe, "arrayState")) ? json_string(api.key(probe, "arrayState")) : "-",
         json_string(api.key(probe, "brokenFix")) ? json_string(api.key(probe, "brokenFix")) : "-");
 }
 for (size_t i = 0; i < total; ++i) {
  void *volume = api.index(volumes, i);
  const char *uuid = json_string(api.key(volume, "uuid"));
  if (!owned_mapping(uuid)) continue;
  const char *state = json_string(api.key(volume, "arrayState"));
  /* Do NOT gate on "level".  Measured on this box: the document that actually
   * carries arrayState="broken" has an EMPTY level field, while a different
   * document for the same volume has level="linear" and no state at all.  The
   * ownership check below is what keeps this safe; the level is a hint the
   * handler fills in inconsistently. */
  int broken = state && !strcmp(state, "broken");
  if (!broken) continue;
  api.string(api.key(volume, "arrayState"), "normal");
  api.number(api.key(volume, "brokenFix"), 0);
  debugf("repaired damage state for %s (was %s)", uuid, state);
 }
}

static void enrich(void *doc, void *root) {
 if (switched_off() || !abi_ok(doc)) return;
 const struct json_api api = json_api();
 if (!json_ready(api)) return;
 size_t volumes = api.size(api.key(root, "array"));
 size_t disks = api.size(api.key(root, "disk"));
 debugf("write doc: array=%zu disk=%zu", volumes, disks);
 if (volumes) populate_members(doc, root);
 if (volumes) repair_linear_state(doc, root);
 if (disks) populate_usage(doc, root);
}

char *storage_json_write(void *, void *, unsigned long *)
 __asm__("_ZN6PPJson11MutDocument5writeERNS_8MutValueEPm");

char *storage_json_write(void *doc, void *root, unsigned long *length) {
 char *(*original)(void *, void *, unsigned long *) =
  dlsym(RTLD_NEXT, "_ZN6PPJson11MutDocument5writeERNS_8MutValueEPm");
 if (original) enrich(doc, root);
 return original(doc, root, length);
}
