#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/capability.h>
#include <pwd.h>
#include <sched.h>
#include <stdio.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <unistd.h>

struct profile {
    const char *name;
    const char *user;
    const char *path;
};

static const struct profile profiles[] = {
#include "profiles.inc"
};

static int fail(const char *operation) {
    fprintf(stderr, "nslaunch: %s: %s\n", operation, strerror(errno));
    return 1;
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
    const struct profile *selected = NULL;
    for (size_t i = 0; i < sizeof(profiles) / sizeof(*profiles); ++i) {
        if (strcmp(profiles[i].name, argv[1]) == 0) {
            selected = &profiles[i];
            break;
        }
    }
    if (selected == NULL) {
        fputs("nslaunch: namespace is not configured for app entry\n", stderr);
        return 1;
    }
    const struct passwd *owner = getpwnam(selected->user);
    if (owner == NULL || owner->pw_uid != uid) {
        fputs("nslaunch: namespace entry requires the profile owner\n", stderr);
        return 1;
    }

    const int fd = open(selected->path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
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
