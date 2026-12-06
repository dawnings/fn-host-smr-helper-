/*
 * fnos-trimaclshim.c - store fnOS trimacl attributes on filesystems the kernel
 *                      patch does not cover
 *
 * Why this exists
 * ---------------
 * fnOS keeps its per-volume permission data in two extended attributes:
 *
 *     system.trim_acl     the ACL blob, one per user directory (/vol5/1000)
 *     system.trim_flags   small state flags
 *
 * Linux reserves the "system." namespace: userspace may only use the names the
 * kernel itself knows (system.posix_acl_access and friends).  fnOS's kernel adds
 * system.trim_acl for btrfs and ext4 only, because its own storage spaces are
 * those two filesystems.  A fnos-xfs space is XFS on a dm-linear mapping, so:
 *
 *     setxattr("/vol5/1000", "system.trim_acl", ...) -> EOPNOTSUPP
 *     mount -o trimacl ...                           -> "Unknown parameter"
 *
 * The volume then works for files but has no usable permission data, and fnOS
 * logs "trimacl_get_fd: /vol5/1000: Operation not supported".
 *
 * What this does
 * --------------
 * It interposes the xattr family and, when the kernel refuses a system.trim_*
 * name with EOPNOTSUPP, retries the same call under "user.smr_trim_*".  XFS
 * stores user.* attributes normally, so the data is real and survives reboot.
 *
 * The fallback is deliberately conservative:
 *
 *   - Only names starting with "system.trim_" are considered.
 *   - The real call is always tried first.  On btrfs and ext4 it succeeds and
 *     nothing else happens, so fnOS's own volumes behave exactly as before.
 *   - Only EOPNOTSUPP triggers the fallback on write.  Any other error is
 *     returned unchanged, so a read-only mount still reports EROFS and a bad
 *     descriptor still reports EBADF.
 *   - On read, EOPNOTSUPP and ENODATA both fall back: a file written before
 *     this shim existed has no user.* copy, and ENODATA is the honest answer.
 *   - SMR_TRIMACL_DISABLE=1 turns every hook into a pass-through.
 *
 * Build:  gcc -shared -fPIC -O2 -Wall -Wextra -o fnos-trimaclshim.so \
 *             fnos-trimaclshim.c -ldl
 * Test:   tests/fnos_trimaclshim_test.c
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

/*
 * The prototypes are spelled out instead of including <sys/xattr.h>: that
 * header differs between platforms (Darwin takes position/options arguments),
 * and this file has to pass a syntax check on the development machine while
 * being built for Linux on the NAS.
 */
ssize_t getxattr(const char *path, const char *name, void *value, size_t size);
ssize_t lgetxattr(const char *path, const char *name, void *value, size_t size);
ssize_t fgetxattr(int fd, const char *name, void *value, size_t size);
int setxattr(const char *path, const char *name, const void *value, size_t size,
             int flags);
int lsetxattr(const char *path, const char *name, const void *value, size_t size,
              int flags);
int fsetxattr(int fd, const char *name, const void *value, size_t size,
              int flags);
int removexattr(const char *path, const char *name);
int lremovexattr(const char *path, const char *name);
int fremovexattr(int fd, const char *name);

#ifndef EOPNOTSUPP
#define EOPNOTSUPP 95
#endif

#define SHIM_PREFIX      "system.trim_"
#define SHIM_SUBSTITUTE  "user.smr_trim_"
#define SHIM_LOG_PATH    "SMR_TRIMACL_LOG"
#define SHIM_DISABLE_ENV "SMR_TRIMACL_DISABLE"
#define SHIM_DEBUG_ENV   "SMR_TRIMACL_DEBUG"

/* Translate "system.trim_acl" to "user.smr_trim_acl".  Returns NULL when the
 * name is not ours, so every caller can bail out with a one-line check. */
static const char *shim_map(const char *name, char *buffer, size_t size)
{
    size_t tail;

    if (!name)
        return NULL;
    if (strncmp(name, SHIM_PREFIX, strlen(SHIM_PREFIX)) != 0)
        return NULL;
    tail = strlen(name) - strlen(SHIM_PREFIX);
    if (strlen(SHIM_SUBSTITUTE) + tail + 1 > size)
        return NULL;
    memcpy(buffer, SHIM_SUBSTITUTE, strlen(SHIM_SUBSTITUTE));
    memcpy(buffer + strlen(SHIM_SUBSTITUTE),
           name + strlen(SHIM_PREFIX), tail + 1);
    return buffer;
}

static int shim_disabled(void)
{
    const char *value = getenv(SHIM_DISABLE_ENV);
    return value && *value && strcmp(value, "0") != 0;
}

static void shim_log(const char *action, const char *path, const char *name,
                     const char *substitute)
{
    const char *target = getenv(SHIM_LOG_PATH);
    FILE *handle;

    if (target && *target) {
        handle = fopen(target, "a");
        if (handle) {
            fprintf(handle, "trimaclshim %s path=%s name=%s as=%s\n",
                    action, path ? path : "-", name ? name : "-",
                    substitute ? substitute : "-");
            fclose(handle);
        }
    }
    if (getenv(SHIM_DEBUG_ENV))
        fprintf(stderr, "trimaclshim %s path=%s name=%s as=%s\n",
                action, path ? path : "-", name ? name : "-",
                substitute ? substitute : "-");
}

/* ---------------------------------------------------------------- syscalls */

typedef ssize_t (*xattr_path_get)(const char *, const char *, void *, size_t);
typedef ssize_t (*xattr_link_get)(const char *, const char *, void *, size_t);
typedef ssize_t (*xattr_fd_get)(int, const char *, void *, size_t);
typedef int (*xattr_path_set)(const char *, const char *, const void *,
                              size_t, int);
typedef int (*xattr_fd_set)(int, const char *, const void *, size_t, int);
typedef int (*xattr_path_remove)(const char *, const char *);
typedef int (*xattr_fd_remove)(int, const char *);

static void *shim_symbol(const char *name)
{
    return dlsym(RTLD_NEXT, name);
}

/* ------------------------------------------------------------ get variants */

static ssize_t shim_get_common(const char *path, const char *name, void *value,
                               size_t size, xattr_path_get real, int is_link)
{
    char mapped[256];
    const char *substitute;
    ssize_t result;
    int saved;

    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(path, name, value, size);

    result = real(path, name, value, size);
    if (result >= 0)
        return result;
    if (errno != EOPNOTSUPP && errno != ENODATA)
        return result;

    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    if (is_link)
        result = ((xattr_link_get)real)(path, substitute, value, size);
    else
        result = real(path, substitute, value, size);
    if (result >= 0) {
        shim_log("get-fallback", path, name, substitute);
        return result;
    }
    errno = saved;
    return -1;
}

ssize_t getxattr(const char *path, const char *name, void *value, size_t size)
{
    static xattr_path_get real;
    if (!real)
        real = (xattr_path_get)shim_symbol("getxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_get_common(path, name, value, size, real, 0);
}

ssize_t lgetxattr(const char *path, const char *name, void *value, size_t size)
{
    static xattr_link_get real;
    if (!real)
        real = (xattr_link_get)shim_symbol("lgetxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_get_common(path, name, value, size, (xattr_path_get)real, 1);
}

ssize_t fgetxattr(int fd, const char *name, void *value, size_t size)
{
    static xattr_fd_get real;
    char mapped[256];
    const char *substitute;
    ssize_t result;
    int saved;

    if (!real)
        real = (xattr_fd_get)shim_symbol("fgetxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(fd, name, value, size);

    result = real(fd, name, value, size);
    if (result >= 0)
        return result;
    if (errno != EOPNOTSUPP && errno != ENODATA)
        return result;
    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    result = real(fd, substitute, value, size);
    if (result >= 0) {
        shim_log("fget-fallback", "fd", name, substitute);
        return result;
    }
    errno = saved;
    return -1;
}

/* ------------------------------------------------------------ set variants */

static int shim_set_common(const char *path, const char *name, const void *value,
                           size_t size, int flags, xattr_path_set real)
{
    char mapped[256];
    const char *substitute;
    int result;
    int saved;

    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(path, name, value, size, flags);

    result = real(path, name, value, size, flags);
    if (result == 0)
        return 0;
    if (errno != EOPNOTSUPP)
        return result;

    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    result = real(path, substitute, value, size, flags);
    if (result == 0) {
        shim_log("set-fallback", path, name, substitute);
        return 0;
    }
    errno = saved;
    return -1;
}

int setxattr(const char *path, const char *name, const void *value, size_t size,
             int flags)
{
    static xattr_path_set real;
    if (!real)
        real = (xattr_path_set)shim_symbol("setxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_set_common(path, name, value, size, flags, real);
}

int lsetxattr(const char *path, const char *name, const void *value, size_t size,
              int flags)
{
    static xattr_path_set real;
    if (!real)
        real = (xattr_path_set)shim_symbol("lsetxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_set_common(path, name, value, size, flags, real);
}

int fsetxattr(int fd, const char *name, const void *value, size_t size,
              int flags)
{
    static xattr_fd_set real;
    char mapped[256];
    const char *substitute;
    int result;
    int saved;

    if (!real)
        real = (xattr_fd_set)shim_symbol("fsetxattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(fd, name, value, size, flags);

    result = real(fd, name, value, size, flags);
    if (result == 0)
        return 0;
    if (errno != EOPNOTSUPP)
        return result;
    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    result = real(fd, substitute, value, size, flags);
    if (result == 0) {
        shim_log("fset-fallback", "fd", name, substitute);
        return 0;
    }
    errno = saved;
    return -1;
}

/* --------------------------------------------------------- remove variants */

static int shim_remove_common(const char *path, const char *name,
                              xattr_path_remove real)
{
    char mapped[256];
    const char *substitute;
    int result;
    int saved;

    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(path, name);

    result = real(path, name);
    if (result == 0)
        return 0;
    if (errno != EOPNOTSUPP && errno != ENODATA)
        return result;

    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    result = real(path, substitute);
    if (result == 0) {
        shim_log("remove-fallback", path, name, substitute);
        return 0;
    }
    errno = saved;
    return -1;
}

int removexattr(const char *path, const char *name)
{
    static xattr_path_remove real;
    if (!real)
        real = (xattr_path_remove)shim_symbol("removexattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_remove_common(path, name, real);
}

int lremovexattr(const char *path, const char *name)
{
    static xattr_path_remove real;
    if (!real)
        real = (xattr_path_remove)shim_symbol("lremovexattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    return shim_remove_common(path, name, real);
}

int fremovexattr(int fd, const char *name)
{
    static xattr_fd_remove real;
    char mapped[256];
    const char *substitute;
    int result;
    int saved;

    if (!real)
        real = (xattr_fd_remove)shim_symbol("fremovexattr");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    if (shim_disabled() || strncmp(name ? name : "", SHIM_PREFIX,
                                   strlen(SHIM_PREFIX)) != 0)
        return real(fd, name);

    result = real(fd, name);
    if (result == 0)
        return 0;
    if (errno != EOPNOTSUPP && errno != ENODATA)
        return result;
    substitute = shim_map(name, mapped, sizeof(mapped));
    if (!substitute)
        return result;
    saved = errno;
    result = real(fd, substitute);
    if (result == 0) {
        shim_log("fremove-fallback", "fd", name, substitute);
        return 0;
    }
    errno = saved;
    return -1;
}
