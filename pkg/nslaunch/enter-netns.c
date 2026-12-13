#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/capability.h>
#include <pwd.h>
#include <sched.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#define DYNAMIC_REGISTRY_DIR "/run/nslaunch-dynamic"
#define DYNAMIC_REGISTRY_FILE "enter-netns.tsv"
#define MAX_REGISTRY_BYTES 65536
#define MAX_NAMESPACE_LEN 32
#define MAX_USER_LEN 64

struct profile {
    const char *name;
    const char *user;
    const char *path;
};

static const struct profile profiles[] = {
#include "profiles.inc"
    { NULL, NULL, NULL }
};

static int fail(const char *operation) {
    fprintf(stderr, "nslaunch: %s: %s\n", operation, strerror(errno));
    return 1;
}

static bool valid_namespace(const char *name) {
    const size_t len = strlen(name);
    if (len == 0 || len > MAX_NAMESPACE_LEN)
        return false;
    if (!isalnum((unsigned char)name[0]) || isupper((unsigned char)name[0]))
        return false;
    for (size_t i = 0; i < len; ++i) {
        const unsigned char c = (unsigned char)name[i];
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-'))
            return false;
    }
    return true;
}

static bool lookup_dynamic(const char *namespace, char *user_out, size_t user_cap) {
    if (!valid_namespace(namespace))
        return false;
    const int dirfd = open(DYNAMIC_REGISTRY_DIR, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dirfd < 0)
        return false;
    struct stat st;
    if (fstat(dirfd, &st) < 0 || !S_ISDIR(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0022) != 0) {
        close(dirfd);
        return false;
    }
    const int fd = openat(dirfd, DYNAMIC_REGISTRY_FILE, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    close(dirfd);
    if (fd < 0)
        return false;
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0022) != 0 ||
        st.st_size < 0 || st.st_size > MAX_REGISTRY_BYTES) {
        close(fd);
        return false;
    }
    char buffer[MAX_REGISTRY_BYTES + 1];
    size_t total = 0;
    while (total < MAX_REGISTRY_BYTES) {
        const ssize_t n = read(fd, buffer + total, MAX_REGISTRY_BYTES - total);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            close(fd);
            return false;
        }
        if (n == 0)
            break;
        total += (size_t)n;
    }
    close(fd);
    buffer[total] = '\0';

    bool found = false;
    char *cursor = buffer;
    while (*cursor != '\0') {
        char *line = cursor;
        char *nl = strchr(cursor, '\n');
        if (nl != NULL) {
            *nl = '\0';
            cursor = nl + 1;
        } else {
            cursor += strlen(cursor);
        }
        if (line[0] == '\0')
            continue;
        char *tab = strchr(line, '\t');
        if (tab == NULL || strchr(tab + 1, '\t') != NULL)
            continue;
        *tab = '\0';
        const char *entry_ns = line;
        const char *entry_user = tab + 1;
        if (strcmp(entry_ns, namespace) == 0 && entry_user[0] != '\0' && strlen(entry_user) < user_cap) {
            strcpy(user_out, entry_user);
            found = true;
            break;
        }
    }
    return found;
}

int main(int argc, char **argv) {
    const uid_t uid = getuid();
    if (uid == 0 || geteuid() != uid || getegid() != getgid()) {
        fputs("nslaunch: namespace entry requires the unprivileged profile owner\n", stderr);
        return 1;
    }
    if (argc < 3 || argv[2][0] != '/') {
        fputs("Usage: nslaunch-enter-netns NAMESPACE ABSOLUTE_PROGRAM [ARGS...]\n", stderr);
        return 2;
    }
    const char *owner_name = NULL;
    const char *netns_path = NULL;
    char dynamic_user[MAX_USER_LEN + 1];
    char dynamic_path[sizeof("/run/netns/") + MAX_NAMESPACE_LEN + 1];

    for (size_t i = 0; profiles[i].name != NULL; ++i) {
        if (strcmp(profiles[i].name, argv[1]) == 0) {
            owner_name = profiles[i].user;
            netns_path = profiles[i].path;
            break;
        }
    }
    if (owner_name == NULL && lookup_dynamic(argv[1], dynamic_user, sizeof(dynamic_user))) {
        const int written = snprintf(dynamic_path, sizeof(dynamic_path), "/run/netns/%s", argv[1]);
        if (written > 0 && (size_t)written < sizeof(dynamic_path)) {
            owner_name = dynamic_user;
            netns_path = dynamic_path;
        }
    }
    if (owner_name == NULL || netns_path == NULL) {
        fputs("nslaunch: namespace is not configured for app entry\n", stderr);
        return 1;
    }
    const struct passwd *owner = getpwnam(owner_name);
    if (owner == NULL || owner->pw_uid != uid) {
        fputs("nslaunch: namespace entry requires the profile owner\n", stderr);
        return 1;
    }

    const int fd = open(netns_path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        return fail("open configured network namespace");
    if (setns(fd, CLONE_NEWNET) < 0)
        return fail("enter configured network namespace");
    if (close(fd) < 0)
        return fail("close network namespace handle");

    struct __user_cap_header_struct header = {.version = _LINUX_CAPABILITY_VERSION_3, .pid = 0};
    const struct __user_cap_data_struct empty[_LINUX_CAPABILITY_U32S_3] = {0};
    if (syscall(SYS_capset, &header, empty) < 0)
        return fail("drop namespace entry capability");
    if (prctl(PR_SET_NO_NEW_PRIVS, 1L, 0L, 0L, 0L) < 0)
        return fail("prevent privilege gain");

    execv(argv[2], &argv[2]);
    return fail("execute sandbox runner");
}
