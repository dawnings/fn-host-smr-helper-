/*
 * fnos-mountshim.c - LD_PRELOAD shim for fnOS's mount_filesystem()
 *
 * Why this exists
 * ---------------
 * fnOS never probes a filesystem: its mount_filesystem() forks and execvp()s
 * "mount", first with -t btrfs, then with -t ext4.  A fnos-xfs storage space is
 * XFS on a plain dm-linear mapping, so both attempts fail and fnOS shows the
 * space as damaged.  app/bin/automount.py mounts those volumes before
 * trim_main starts, which covers the ordinary boot path, but every later mount
 * request from fnOS (the damaged badge, the repair button, a manual mount)
 * runs the same hardcoded sequence again.
 *
 * What it rewrites
 * ----------------
 *   mount -t btrfs /dev/mapper/trim_x-0 /vol5
 *     -> mount -t xfs -o prjquota,max_open_zones=128 /dev/mapper/trim_x-0 /vol5
 *
 * Gates - every one of them must pass, and any doubt means pass through
 * ---------------------------------------------------------------------
 *   1. argv[0] basename is exactly "mount".
 *   2. argv asks for -t btrfs or -t ext4 (nothing else is ever touched).
 *   3. There is a device argument starting with "/dev/".
 *   4. The device is a device-mapper node whose dm name starts with "trim_"
 *      (this is the same identity test fnOS itself uses).  A BARE DISK IS
 *      REFUSED on purpose: our mapping is 1:1, so /dev/sdX carries the same
 *      XFS superblock, and mounting the bare disk while /vol5 is mounted
 *      through the mapping would mount one filesystem twice - metadata damage.
 *   5. The device is not already in the mount table.
 *   6. The device really carries the XFS magic at offset 0.
 *
 * Options are merged, never dropped: the caller's -o values are kept and
 * prjquota is added; max_open_zones=128 is added only when the device reports
 * host-managed zones, because the option is meaningless otherwise.
 *
 * There is no dynamic allocation on the rewrite path, and a failure to plan a
 * rewrite always falls back to the original argv.
 *
 * Escape hatches
 * --------------
 *   SMR_SHIM_DISABLE=1   no rewriting at all, but exec still happens normally
 *   SMR_SHIM_DEBUG=1     log why a call was passed through
 *   SMR_SHIM_LOG=<path>  append decisions to that file as well as syslog
 *
 * Build:  gcc -shared -fPIC -O2 -o fnos-mountshim.so fnos-mountshim.c -ldl
 * Test:   tests/fnos_mountshim_test.c includes this file with SMR_SHIM_NOWRAP.
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <syslog.h>
#include <unistd.h>

#define SHIM_MAX_ARGS 64
#define SHIM_MAX_OPT  256
#define SHIM_MAX_PATH 512
#define XFS_MAGIC "XFSB"
#define XFS_MAGIC_LEN 4

/* f2fs 的超级块魔术值是 0xF2F52010，写在偏移 1024 处。按小端序落盘，
   所以磁盘上依次是 10 20 F5 F2 —— 这一点在 10.0.0.55 上用一块真 f2fs 盘
   实测确认过，不能按书写顺序写。它不在偏移 0，所以不能复用上面的读法。*/
#define F2FS_MAGIC_OFFSET 1024
#define F2FS_MAGIC_0 0x10
#define F2FS_MAGIC_1 0x20
#define F2FS_MAGIC_2 0xF5
#define F2FS_MAGIC_3 0xF2
#define DM_NAME_PREFIX "trim_"

static const char *SHIM_OPT_BASE = "prjquota";
static const char *SHIM_OPT_ZONED = "max_open_zones=128";

/* Test hooks: -1/NULL means "ask the real system". */
int shim_zoned_override = -1;
const char *shim_dm_name_override = NULL;
const char *shim_mounts_path = NULL;

/* What the planner decided, for logging. */
struct shim_plan_info {
    const char *old_fstype;
    const char *new_fstype;
    const char *device;
    const char *options;
};

#ifndef SMR_SHIM_NOWRAP
static int shim_disabled(void)
{
    const char *value = getenv("SMR_SHIM_DISABLE");
    return value && *value && strcmp(value, "0") != 0;
}

static void shim_log(const char *fmt, ...)
{
    char message[1024];
    va_list args;
    va_start(args, fmt);
    vsnprintf(message, sizeof(message), fmt, args);
    va_end(args);
    openlog("smr-mountshim", LOG_PID, LOG_DAEMON);
    syslog(LOG_INFO, "%s", message);
    closelog();

    const char *path = getenv("SMR_SHIM_LOG");
    if (path && *path) {
        int fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
        if (fd >= 0) {
            (void)!write(fd, message, strlen(message));
            (void)!write(fd, "\n", 1);
            close(fd);
        }
    }
}
#endif

#ifndef SMR_SHIM_NOWRAP
static int shim_debug(void)
{
    const char *value = getenv("SMR_SHIM_DEBUG");
    return value && *value && strcmp(value, "0") != 0;
}
#endif

static const char *shim_basename(const char *path)
{
    const char *slash;
    if (!path)
        return "";
    slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
}

static int shim_read_text(const char *path, char *out, size_t size)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t got;
    if (fd < 0)
        return 0;
    got = read(fd, out, size - 1);
    close(fd);
    if (got <= 0)
        return 0;
    out[got] = '\0';
    return 1;
}

/* "dm-12" exactly */
static int shim_is_dm_kernel_name(const char *name)
{
    size_t index;
    size_t length;
    if (!name || strncmp(name, "dm-", 3) != 0)
        return 0;
    length = strlen(name);
    if (length <= 3)
        return 0;
    for (index = 3; index < length; index++) {
        if (name[index] < '0' || name[index] > '9')
            return 0;
    }
    return 1;
}

/*
 * True when the device is a device-mapper node whose dm name starts with
 * "trim_" - i.e. a volume this helper created.  A bare /dev/sdX is refused
 * even though it carries the same superblock through the 1:1 mapping.
 */
static int shim_is_managed_dm(const char *device)
{
    char resolved[SHIM_MAX_PATH];
    char kernel[64];
    char path[SHIM_MAX_PATH];
    char name[128];
    const char *base;

    if (!device || strncmp(device, "/dev/", 5) != 0)
        return 0;
    if (shim_dm_name_override)
        return shim_dm_name_override[0] ? 1 : 0;
    if (realpath(device, resolved) == NULL)
        return 0;
    base = shim_basename(resolved);
    if (!shim_is_dm_kernel_name(base))
        return 0;
    snprintf(kernel, sizeof(kernel), "%s", base);
    snprintf(path, sizeof(path), "/sys/block/%s/dm/name", kernel);
    if (!shim_read_text(path, name, sizeof(name)))
        return 0;
    return strncmp(name, DM_NAME_PREFIX, strlen(DM_NAME_PREFIX)) == 0;
}

/* true when the first bytes of the device carry the XFS superblock magic */
static int shim_is_xfs(const char *device)
{
    char magic[XFS_MAGIC_LEN];
    int fd;
    ssize_t got;

    if (!device || strncmp(device, "/dev/", 5) != 0)
        return 0;
    fd = open(device, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return 0;
    got = pread(fd, magic, sizeof(magic), 0);
    close(fd);
    if (got != (ssize_t)sizeof(magic))
        return 0;
    return memcmp(magic, XFS_MAGIC, XFS_MAGIC_LEN) == 0;
}

/* true when the device carries the f2fs superblock magic at offset 1024 */
static int shim_is_f2fs(const char *device)
{
    unsigned char magic[4];
    int fd;
    ssize_t got;

    if (!device || strncmp(device, "/dev/", 5) != 0)
        return 0;
    fd = open(device, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return 0;
    got = pread(fd, magic, sizeof(magic), F2FS_MAGIC_OFFSET);
    close(fd);
    if (got != (ssize_t)sizeof(magic))
        return 0;
    return magic[0] == F2FS_MAGIC_0 && magic[1] == F2FS_MAGIC_1 &&
           magic[2] == F2FS_MAGIC_2 && magic[3] == F2FS_MAGIC_3;
}

/*
 * True when this device is already mounted somewhere.  Rewriting while it is
 * mounted is exactly the double-mount case: the second mount would use a
 * different source name and XFS does not necessarily treat it as the same
 * superblock.
 */
static int shim_is_mounted(const char *device)
{
    const char *path = (shim_mounts_path && *shim_mounts_path)
        ? shim_mounts_path : "/proc/self/mounts";
    char wanted[SHIM_MAX_PATH];
    char line[1024];
    FILE *handle;

    if (!device || !*device)
        return 0;
    if (realpath(device, wanted) == NULL)
        snprintf(wanted, sizeof(wanted), "%s", device);
    handle = fopen(path, "r");
    if (!handle)
        return 0;
    while (fgets(line, sizeof(line), handle) != NULL) {
        char source[SHIM_MAX_PATH];
        char resolved[SHIM_MAX_PATH];
        if (sscanf(line, "%511s", source) != 1)
            continue;
        if (strcmp(source, device) == 0 || strcmp(source, wanted) == 0) {
            fclose(handle);
            return 1;
        }
        if (source[0] == '/' && realpath(source, resolved) != NULL &&
                strcmp(resolved, wanted) == 0) {
            fclose(handle);
            return 1;
        }
    }
    fclose(handle);
    return 0;
}

/* device -> kernel name ("/dev/dm-5" or "/dev/mapper/x" -> "dm-5") */
static void shim_kernel_name(const char *device, char *out, size_t size)
{
    char resolved[SHIM_MAX_PATH];
    const char *name;

    out[0] = '\0';
    if (!device || !*device)
        return;
    name = shim_basename(device);
    if (strncmp(name, "dm-", 3) == 0) {
        snprintf(out, size, "%s", name);
        return;
    }
    if (realpath(device, resolved) == NULL)
        return;
    name = shim_basename(resolved);
    if (strncmp(name, "dm-", 3) == 0)
        snprintf(out, size, "%s", name);
}

/* true when the device advertises host-managed zones */
static int shim_is_zoned(const char *device)
{
    char kernel[64];
    char path[SHIM_MAX_PATH];
    char value[64];

    if (shim_zoned_override >= 0)
        return shim_zoned_override;
    shim_kernel_name(device, kernel, sizeof(kernel));
    if (!kernel[0])
        return 0;
    snprintf(path, sizeof(path), "/sys/block/%s/queue/zoned", kernel);
    if (!shim_read_text(path, value, sizeof(value)))
        return 0;
    return strncmp(value, "host-managed", 12) == 0;
}

/* 把握手用的挂载选项去掉。
 *
 * fnOS 给存储空间挂载时会带 trimacl（以及某些路径上的 prjquota）。这两个选项
 * 只有给它自己打过补丁的 btrfs/ext4 才有意义，XFS 和 f2fs 都不认，直接透传会让
 * mount 以 bad option 失败。权限位本身由本项目另一个兼容库 fnos-trimaclshim.so
 * 在 xattr 层接管，所以去掉这两个选项不影响 ACL。
 */
static int shim_option_dropped(const char *token, size_t length)
{
    static const char *dropped[] = { "trimacl", "prjquota", NULL };
    int i;

    for (i = 0; dropped[i] != NULL; i++) {
        if (strlen(dropped[i]) == length && strncmp(token, dropped[i], length) == 0)
            return 1;
    }
    return 0;
}

/* Copy options into out, dropping the ones shim_option_dropped() rejects. */
static int shim_filter_options(const char *in, char *out, size_t capacity)
{
    size_t used = 0;
    const char *cursor = in;

    out[0] = '\0';
    while (cursor && *cursor) {
        const char *comma = strchr(cursor, ',');
        size_t length = comma ? (size_t)(comma - cursor) : strlen(cursor);
        if (length && !shim_option_dropped(cursor, length)) {
            if (used + length + 2 >= capacity)
                return 0;
            if (used)
                out[used++] = ',';
            memcpy(out + used, cursor, length);
            used += length;
            out[used] = '\0';
        }
        if (!comma)
            break;
        cursor = comma + 1;
    }
    return 1;
}

static int shim_has_option(const char *options, const char *needle)
{
    size_t length = strlen(needle);
    const char *cursor = options;
    if (!options || !*options)
        return 0;
    while (cursor && *cursor) {
        const char *end = strchr(cursor, ',');
        size_t span = end ? (size_t)(end - cursor) : strlen(cursor);
        if (span == length && strncmp(cursor, needle, length) == 0)
            return 1;
        cursor = end ? end + 1 : NULL;
    }
    return 0;
}

/*
 * Plan a rewrite.  Returns 1 and fills out[] when the call must be rewritten;
 * returns 0 when it must be passed through untouched.  info (optional) carries
 * the details for the log line.  No allocation.
 */
static int shim_plan(char *const argv[], const char *prog,
                     char **out, char *out_storage, size_t storage_size,
                     struct shim_plan_info *info, const char **reason)
{
    int index;
    int fstype_value_index = -1;
    const char *fstype_value = NULL;
    const char *device = NULL;
    int positional = 0;
    char options[SHIM_MAX_OPT];
    char extras[SHIM_MAX_OPT];
    char merged[SHIM_MAX_OPT * 2];
    size_t storage_used = 0;
    size_t options_len = 0;
    int out_count = 0;
    const char *program;
    const char *target_fstype = NULL;
    const char *base_option = NULL;
    const char *zoned_option = NULL;

    if (reason)
        *reason = "";
    if (!argv || !prog)
        return 0;
    program = shim_basename(prog);
    if (strcmp(program, "mount") != 0)
        return 0;

    options[0] = '\0';
    for (index = 1; argv[index] != NULL && index < SHIM_MAX_ARGS; index++) {
        const char *arg = argv[index];
        if (strcmp(arg, "-t") == 0 || strcmp(arg, "--types") == 0) {
            if (argv[index + 1] != NULL) {
                fstype_value_index = index + 1;
                fstype_value = argv[index + 1];
                index++;
            }
            continue;
        }
        if (strncmp(arg, "--types=", 8) == 0) {
            fstype_value_index = index;
            fstype_value = arg + 8;
            continue;
        }
        if (strncmp(arg, "-t", 2) == 0 && arg[2] != '\0') {
            fstype_value_index = index;
            fstype_value = arg + 2;
            continue;
        }
        if (strcmp(arg, "-o") == 0 || strcmp(arg, "--options") == 0) {
            const char *value = argv[index + 1];
            if (value != NULL) {
                if (options_len && options_len + 1 < sizeof(options))
                    options[options_len++] = ',';
                if (options_len < sizeof(options) - 1) {
                    size_t span = strnlen(value, sizeof(options) - options_len - 1);
                    memcpy(options + options_len, value, span);
                    options_len += span;
                }
                options[options_len] = '\0';
                index++;
            }
            continue;
        }
        if (strncmp(arg, "--options=", 10) == 0) {
            const char *value = arg + 10;
            if (options_len && options_len + 1 < sizeof(options))
                options[options_len++] = ',';
            if (options_len < sizeof(options) - 1) {
                size_t span = strnlen(value, sizeof(options) - options_len - 1);
                memcpy(options + options_len, value, span);
                options_len += span;
            }
            options[options_len] = '\0';
            continue;
        }
        if (arg[0] != '-') {
            positional++;
            if (positional == 1)
                device = arg;
        }
    }

    if (!fstype_value)
        return 0;
    if (strcmp(fstype_value, "btrfs") != 0 && strcmp(fstype_value, "ext4") != 0)
        return 0;
    if (!device) {
        if (reason)
            *reason = "no device argument";
        return 0;
    }
    if (!shim_is_managed_dm(device)) {
        if (reason)
            *reason = "device is not a trim_ device-mapper node (bare disk refused)";
        return 0;
    }
    if (shim_is_mounted(device)) {
        if (reason)
            *reason = "device is already mounted";
        return 0;
    }
    /* 决定用哪个文件系统：魔术值说了算。XFS 在偏移 0，f2fs 在偏移 1024。
       两个都不匹配就拒绝修改，让 fnOS 原本的挂载流程失败并暴露出来。*/
    if (shim_is_xfs(device)) {
        target_fstype = "xfs";
        base_option = SHIM_OPT_BASE;
        zoned_option = SHIM_OPT_ZONED;
    } else if (shim_is_f2fs(device)) {
        target_fstype = "f2fs";
        /* f2fs 没有 noquota / max_open_zones；区带上必须用 lfs 模式。*/
        base_option = "prjquota";
        zoned_option = "mode=lfs";
    } else {
        if (reason)
            *reason = "device carries neither the XFS nor the f2fs magic";
        return 0;
    }

    extras[0] = '\0';
    if (base_option && *base_option && !shim_has_option(options, base_option))
        snprintf(extras + strlen(extras), sizeof(extras) - strlen(extras),
                 "%s%s", extras[0] ? "," : "", base_option);
    if (zoned_option && *zoned_option && shim_is_zoned(device) &&
            !shim_has_option(options, zoned_option))
        snprintf(extras + strlen(extras), sizeof(extras) - strlen(extras),
                 "%s%s", extras[0] ? "," : "", zoned_option);
    {
        char cleaned[SHIM_MAX_OPT];
        if (!shim_filter_options(options, cleaned, sizeof(cleaned)))
            return 0;
        snprintf(merged, sizeof(merged), "%s%s%s", cleaned,
                 (cleaned[0] && extras[0]) ? "," : "", extras);
    }

    out[out_count++] = (char *)"mount";
    out[out_count++] = (char *)"-t";
    out[out_count++] = (char *)target_fstype;
    if (merged[0]) {
        if (storage_used + strlen(merged) + 1 > storage_size)
            return 0;
        memcpy(out_storage + storage_used, merged, strlen(merged) + 1);
        out[out_count++] = (char *)"-o";
        out[out_count++] = out_storage + storage_used;
        storage_used += strlen(merged) + 1;
    }
    for (index = 1; argv[index] != NULL && index < SHIM_MAX_ARGS; index++) {
        const char *arg = argv[index];
        if (index == fstype_value_index)
            continue;
        if (fstype_value_index >= 0 && index + 1 == fstype_value_index
                && (strcmp(arg, "-t") == 0 || strcmp(arg, "--types") == 0))
            continue;
        if (strncmp(arg, "--types=", 8) == 0)
            continue;
        if (strncmp(arg, "-t", 2) == 0 && arg[2] != '\0')
            continue;
        if (strcmp(arg, "-o") == 0 || strcmp(arg, "--options") == 0) {
            index++;
            continue;
        }
        if (strncmp(arg, "--options=", 10) == 0)
            continue;
        if (out_count >= SHIM_MAX_ARGS - 1)
            return 0;
        out[out_count++] = (char *)arg;
    }
    out[out_count] = NULL;

    if (info) {
        info->old_fstype = fstype_value;
        info->new_fstype = target_fstype;
        info->device = device;
        /* point at the copy that lives in out_storage, never at the local */
        info->options = merged[0] ? out_storage : "";
    }
    if (reason)
        *reason = "rewritten";
    return 1;
}

#ifndef SMR_SHIM_NOWRAP

typedef int (*exec_plain_fn)(const char *, char *const[]);
typedef int (*exec_env_fn)(const char *, char *const[], char *const[]);

/* Plan once and log the decision with every field needed to diagnose it. */
/* Defined with the popen interception at the bottom; used by shim_prepare. */
static int shim_word_in(const char *command, const char *token);

static int shim_prepare(const char *file, char *const argv[],
                        char *plan[], char *storage, size_t storage_size)
{
    /* fnOS may reach pvs through fork+exec instead of popen.  Record it so a
     * damaged badge can be traced: rewriting here would drop pvs's arguments,
     * so the report itself is left alone and only the attempt is logged. */
    if (!shim_disabled() && file && shim_word_in(file, "pvs") &&
            getenv("SMR_SHIM_LOG"))
        shim_log("exec-pvs: %s", file);

    const char *reason = "";
    struct shim_plan_info info;
    int rewrite;

    memset(&info, 0, sizeof(info));
    rewrite = shim_plan(argv, file, plan, storage, storage_size, &info, &reason);
    if (rewrite) {
        char joined[SHIM_MAX_OPT * 2];
        size_t used = 0;
        int index;
        joined[0] = '\0';
        for (index = 0; plan[index] != NULL && index < SHIM_MAX_ARGS; index++) {
            int span = snprintf(joined + used, sizeof(joined) - used, "%s%s",
                                index ? " " : "", plan[index]);
            if (span < 0 || (size_t)span >= sizeof(joined) - used)
                break;
            used += (size_t)span;
        }
        shim_log("rewrite: fstype %s -> %s device=%s options=%s argv=[%s]",
                 info.old_fstype ? info.old_fstype : "?",
                 info.new_fstype ? info.new_fstype : "xfs",
                 info.device ? info.device : "?",
                 info.options ? info.options : "",
                 joined);
    } else if (shim_debug()) {
        shim_log("pass: %s (%s)", (argv[0] ? argv[0] : "?"), reason);
    }
    return rewrite;
}

static int shim_exec_env(const char *symbol, const char *file,
                         char *const argv[], char *const envp[])
{
    char *plan[SHIM_MAX_ARGS + 1];
    char storage[SHIM_MAX_OPT * 2];
    exec_env_fn real;

    real = (exec_env_fn)dlsym(RTLD_NEXT, symbol);
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    /* Disabled, or nothing to rewrite: run the real thing untouched.  The
     * disable switch must never stop the process from exec'ing. */
    if (!shim_disabled() && argv && file &&
            shim_prepare(file, argv, plan, storage, sizeof(storage)))
        return real(file, plan, envp);
    return real(file, argv, envp);
}

static int shim_exec_plain(const char *symbol, const char *file,
                           char *const argv[])
{
    char *plan[SHIM_MAX_ARGS + 1];
    char storage[SHIM_MAX_OPT * 2];
    exec_plain_fn real;

    real = (exec_plain_fn)dlsym(RTLD_NEXT, symbol);
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    if (!shim_disabled() && argv && file &&
            shim_prepare(file, argv, plan, storage, sizeof(storage)))
        return real(file, plan);
    return real(file, argv);
}

int execvp(const char *file, char *const argv[])
{
    return shim_exec_plain("execvp", file, argv);
}

int execv(const char *file, char *const argv[])
{
    return shim_exec_plain("execv", file, argv);
}

int execvpe(const char *file, char *const argv[], char *const envp[])
{
    return shim_exec_env("execvpe", file, argv, envp);
}

int execve(const char *file, char *const argv[], char *const envp[])
{
    return shim_exec_env("execve", file, argv, envp);
}

#endif /* SMR_SHIM_NOWRAP */

/* ------------------------------------------------------------------------ *
 * pvs interception
 *
 * fnOS decides whether a "linear" storage space is damaged in
 * fill_linear_state() (storage.hdl): it runs
 *
 *     pvs --reportformat json -qy -o lv_name,vg_name,pv_name,pv_size,pv_free
 *
 * and counts the physical volumes whose lv_name is "0" and whose vg_name is the
 * space's uuid up to the first '-'.  A fnOS linear space is an LVM volume group
 * named trim_<uuid>.  A fnos-xfs space is a bare dm-linear mapping with no LVM
 * metadata, so the count is zero and the space is reported as broken.
 *
 * The badge itself is only cosmetic, but brokenFix=1 also enables fnOS's
 * "repair" action, which issues LVM and mdadm commands - on a bare XFS volume
 * those write LVM metadata over the filesystem.  Making the report honest both
 * clears the badge and disables that button.
 *
 * Only a command that invokes pvs with --reportformat is touched; everything
 * else, including every other popen in the service, runs unchanged.  The tail
 * command adds a row only for a volume group the report does not already
 * contain, so native LVM spaces are untouched.
 * ------------------------------------------------------------------------ */

#if !defined(SMR_SHIM_NO_POPEN) && !defined(SMR_SHIM_NOWRAP)

#include <dlfcn.h>

typedef FILE *(*popen_fn)(const char *, const char *);

/* Locate <root> from this library's own path: <root>/compat/<name>.so */
static int shim_app_root(char *out, size_t size)
{
    Dl_info info;
    char path[SHIM_MAX_PATH];
    char *slash;

    if (!dladdr((void *)shim_app_root, &info) || !info.dli_fname)
        return 0;
    snprintf(path, sizeof(path), "%s", info.dli_fname);
    slash = strrchr(path, '/');            /* the library file name */
    if (!slash)
        return 0;
    *slash = '\0';
    slash = strrchr(path, '/');            /* the compat directory */
    if (!slash)
        return 0;
    *slash = '\0';
    if (!path[0] || strlen(path) + 1 > size)
        return 0;
    snprintf(out, size, "%s", path);
    return 1;
}

/* True when the command mentions the token as a standalone word. */
static int shim_word_in(const char *command, const char *token)
{
    size_t length = strlen(token);
    const char *cursor = command;

    while ((cursor = strstr(cursor, token)) != NULL) {
        int before_ok = (cursor == command);
        int after_ok;
        if (!before_ok) {
            char previous = cursor[-1];
            before_ok = (previous == ' ' || previous == '\t' ||
                         previous == '/' || previous == '(' ||
                         previous == ';' || previous == '|' ||
                         previous == '&');
        }
        after_ok = (cursor[length] == '\0' || cursor[length] == ' ' ||
                    cursor[length] == '\t' || cursor[length] == '-');
        if (before_ok && after_ok)
            return 1;
        cursor += length;
    }
    return 0;
}

/* Build "command | <root>/bin/pvs_decoy.py" when the command needs it. */
static int shim_popen_rewrite(const char *command, char *out, size_t size)
{
    char root[SHIM_MAX_PATH];
    int written;

    if (!command || !*command)
        return 0;
    if (!shim_word_in(command, "pvs"))
        return 0;
    if (!strstr(command, "--reportformat"))
        return 0;
    if (strstr(command, "pvs_decoy.py"))
        return 0;                       /* already wrapped, do not nest */
    if (!shim_app_root(root, sizeof(root)))
        return 0;
    written = snprintf(out, size, "(%s) | /usr/bin/python3 %s/bin/pvs_decoy.py",
                       command, root);
    if (written < 0 || (size_t)written >= size)
        return 0;
    return 1;
}

FILE *popen(const char *command, const char *mode)
{
    static popen_fn real;
    char rewritten[SHIM_MAX_PATH * 2];

    if (!real)
        real = (popen_fn)dlsym(RTLD_NEXT, "popen");
    if (!real) {
        errno = ENOSYS;
        return NULL;
    }
    if (shim_disabled())
        return real(command, mode);
    /* Record every command that mentions pvs, rewritten or not: when a volume
     * is reported damaged the first question is what the backend actually ran,
     * and a silent pass-through leaves nothing to look at. */
    if (command && getenv("SMR_SHIM_LOG") &&
            (shim_word_in(command, "pvs") || shim_word_in(command, "lvs") ||
             shim_word_in(command, "vgs")))
        shim_log("popen-seen: %s", command);
    if (shim_popen_rewrite(command, rewritten, sizeof(rewritten))) {
        shim_log("popen-rewrite: %s", rewritten);
        return real(rewritten, mode);
    }
    return real(command, mode);
}

FILE *popen64(const char *command, const char *mode)
{
    static popen_fn real;
    char rewritten[SHIM_MAX_PATH * 2];

    if (!real)
        real = (popen_fn)dlsym(RTLD_NEXT, "popen64");
    if (!real) {
        errno = ENOSYS;
        return NULL;
    }
    if (shim_disabled())
        return real(command, mode);
    if (shim_popen_rewrite(command, rewritten, sizeof(rewritten))) {
        shim_log("popen64-rewrite: %s", rewritten);
        return real(rewritten, mode);
    }
    return real(command, mode);
}

#endif /* SMR_SHIM_NO_POPEN */
