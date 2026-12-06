/*
 * fnos_mountshim_test.c - unit tests for app/compat/fnos-mountshim.c
 *
 * The shim's whole value is that it rewrites very little and passes everything
 * else through, so these tests are biased towards proving the no-op cases: a
 * wrong rewrite would mount the wrong filesystem, or mount one filesystem
 * twice, which is far worse than a failed mount.
 *
 * Build and run on the target (needs gcc):
 *   gcc -O1 -Wall -Wextra -o mountshim_test tests/fnos_mountshim_test.c
 *   ./mountshim_test
 *
 * SMR_SHIM_NOWRAP keeps the libc wrappers out, so this is a plain program
 * calling the same planning function the wrappers call.
 */

#define SMR_SHIM_NOWRAP 1
#include "../app/compat/fnos-mountshim.c"

static int passed = 0;
static int total = 0;

static void check(const char *name, int condition, const char *detail)
{
    total++;
    if (condition) {
        printf("PASS %s\n", name);
        passed++;
    } else {
        printf("FAIL %s :: %s\n", name, detail ? detail : "");
    }
}

static void join(char *out, size_t size, char **argv)
{
    size_t used = 0;
    int index;
    out[0] = '\0';
    for (index = 0; argv[index] != NULL && index < SHIM_MAX_ARGS; index++) {
        int span = snprintf(out + used, size - used, "%s%s",
                            index ? " " : "", argv[index]);
        if (span < 0 || (size_t)span >= size - used)
            break;
        used += (size_t)span;
    }
}

static int plan(char **argv, const char *prog, char *joined, size_t size,
                const char **reason)
{
    char *out[SHIM_MAX_ARGS + 1];
    char storage[SHIM_MAX_OPT * 2];
    int rewrite = shim_plan(argv, prog, out, storage, sizeof(storage), NULL, reason);
    if (rewrite && joined)
        join(joined, size, out);
    return rewrite;
}

/* A temp file carrying the XFS magic, standing in for a block device.  It must
 * live under /dev because the shim only considers /dev paths. */
static int make_device(const char *path, const char *magic)
{
    int fd;
    char buffer[1024];
    fd = open(path, O_CREAT | O_TRUNC | O_RDWR, 0644);
    if (fd < 0)
        return 0;
    memset(buffer, 0, sizeof(buffer));
    if (magic && *magic)
        memcpy(buffer, magic, strlen(magic));
    (void)!write(fd, buffer, sizeof(buffer));
    close(fd);
    return 1;
}

int main(void)
{
    char dm_xfs[] = "/dev/dm-991";
    char dm_plain[] = "/dev/dm-992";
    char bare[] = "/dev/fnos-shimtest-bare";
    char mapper[] = "/dev/mapper/fnos-shimtest-trim_x-0";
    char mounts_path[] = "/dev/fnos-shimtest-mounts";
    char joined[1024];
    const char *reason = "";
    FILE *handle;

    if (!make_device(dm_xfs, "XFSB") ||
        !make_device(dm_plain, "PLAIN") ||
        !make_device(bare, "XFSB") ||
        !make_device(mapper, "XFSB")) {
        printf("FAIL setup: cannot create temp devices\n");
        return 1;
    }

    /* Default: the device looks like one of our trim_ mappings, host-managed,
     * and the mount table is ours to describe. */
    shim_dm_name_override = "trim_x-0";
    shim_zoned_override = 1;
    handle = fopen(mounts_path, "w");
    if (handle) {
        fprintf(handle, "/dev/dm-900 / ext4 rw 0 0\n");
        fclose(handle);
    }
    shim_mounts_path = mounts_path;

    {
        char *argv[] = {"mount", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("btrfs on trim_ dm -> rewritten", rewrite == 1, joined);
        check("rewritten to -t xfs", rewrite && strstr(joined, "-t xfs") != NULL, joined);
        check("device and mountpoint preserved",
              rewrite && strstr(joined, dm_xfs) != NULL && strstr(joined, "/vol5") != NULL, joined);
        check("noquota added", rewrite && strstr(joined, "noquota") != NULL, joined);
        check("max_open_zones added for host-managed",
              rewrite && strstr(joined, "max_open_zones=128") != NULL, joined);
        check("original -t btrfs removed", rewrite && strstr(joined, "btrfs") == NULL, joined);
    }

    {
        char *argv[] = {"mount", "-t", "ext4", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("ext4 on trim_ dm -> rewritten", rewrite == 1, joined);
        check("ext4 removed", rewrite && strstr(joined, "ext4") == NULL, joined);
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", dm_plain, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("dm without XFS magic -> passed through", rewrite == 0, reason);
    }

    {
        char *argv[] = {"mount", "-t", "xfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("already xfs -> passed through", rewrite == 0, reason);
    }

    {
        char *argv[] = {"mount", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("no -t at all -> passed through", rewrite == 0, reason);
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "/bin/umount", joined, sizeof(joined), &reason);
        check("other programs are never touched", rewrite == 0, reason);
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "/usr/bin/mount", joined, sizeof(joined), &reason);
        check("absolute path to mount still counts", rewrite == 1, joined);
    }

    {
        char *argv[] = {"mount", "-o", "ro", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("existing -o ro kept", rewrite && strstr(joined, "ro") != NULL, joined);
        check("noquota appended to ro", rewrite && strstr(joined, "noquota") != NULL, joined);
    }

    {
        char *argv[] = {"mount", "-o", "ro", "-t", "ext4", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("ext4 with -o ro: rewritten", rewrite == 1, joined);
        check("ext4 with -o ro: ro preserved", rewrite && strstr(joined, "ro") != NULL, joined);
        check("ext4 with -o ro: no ext4 left", rewrite && strstr(joined, "ext4") == NULL, joined);
    }

    {
        char *argv[] = {"mount", "-tbtrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("attached -tbtrfs form rewritten", rewrite == 1, joined);
        check("attached form leaves no btrfs", rewrite && strstr(joined, "btrfs") == NULL, joined);
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", "none", "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("non-/dev device -> passed through", rewrite == 0, reason);
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("no device argument -> passed through", rewrite == 0, reason);
    }

    shim_zoned_override = 0;
    {
        char *argv[] = {"mount", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("non-zoned device: still rewritten", rewrite == 1, joined);
        check("non-zoned device: no max_open_zones",
              rewrite && strstr(joined, "max_open_zones") == NULL, joined);
        check("non-zoned device: noquota still added",
              rewrite && strstr(joined, "noquota") != NULL, joined);
    }
    shim_zoned_override = 1;

    /* ---- the double-mount guards ---- */

    {
        /* A bare disk carries the same superblock through the 1:1 mapping. */
        shim_dm_name_override = NULL;
        char *argv[] = {"mount", "-t", "btrfs", bare, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("BARE DISK with XFS magic -> passed through (no double mount)",
              rewrite == 0, joined);
        check("bare disk refusal names the reason", strstr(reason, "device-mapper") != NULL, reason);
        shim_dm_name_override = "trim_x-0";
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", "/dev/dm-993", "/vol5", NULL};
        if (make_device("/dev/dm-993", "XFSB")) {
            int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
            check("/dev/dm-N form -> rewritten", rewrite == 1, joined);
            unlink("/dev/dm-993");
        } else {
            check("/dev/dm-N form -> rewritten", 0, "setup failed");
        }
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", mapper, "/vol5", NULL};
        int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
        check("/dev/mapper/trim_* form -> rewritten", rewrite == 1, joined);
    }

    {
        /* The device is already in the mount table: mounting it again through
         * any name would be a second mount of one filesystem. */
        char already[] = "/dev/fnos-shimtest-mounted";
        char mounts2[] = "/dev/fnos-shimtest-mounts2";
        if (make_device(already, "XFSB")) {
            FILE *second = fopen(mounts2, "w");
            if (second) {
                fprintf(second, "%s /vol5 xfs rw 0 0\n", already);
                fclose(second);
            }
            shim_mounts_path = mounts2;
            char *argv[] = {"mount", "-t", "btrfs", already, "/vol5", NULL};
            int rewrite = plan(argv, "mount", joined, sizeof(joined), &reason);
            check("already mounted device -> passed through", rewrite == 0, joined);
            check("mounted refusal names the reason",
                  strstr(reason, "already mounted") != NULL, reason);
            shim_mounts_path = mounts_path;
            unlink(already);
            unlink(mounts2);
        } else {
            check("already mounted device -> passed through", 0, "setup failed");
        }
    }

    {
        char *argv[] = {"mount", "-t", "btrfs", dm_xfs, "/vol5", NULL};
        setenv("SMR_SHIM_DISABLE", "1", 1);
        char *out[SHIM_MAX_ARGS + 1];
        char storage[SHIM_MAX_OPT * 2];
        int rewrite = shim_plan(argv, "mount", out, storage, sizeof(storage), NULL, &reason);
        check("plan unaffected by the disable switch (wrappers check it)",
              rewrite == 1, reason);
        unsetenv("SMR_SHIM_DISABLE");
    }

    shim_dm_name_override = NULL;
    shim_mounts_path = NULL;
    unlink(dm_xfs);
    unlink(dm_plain);
    unlink(bare);
    unlink(mapper);
    unlink(mounts_path);

    printf("\n%d/%d passed\n", passed, total);
    return passed == total ? 0 : 1;
}
