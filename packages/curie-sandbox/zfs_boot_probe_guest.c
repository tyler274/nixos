/*
 * Curie ZFS-M3b Guest Boot Probe (`curie-zfs-boot-probe-guest`).
 *
 * 100% static musl /sbin/init for `--moss-zfs-boot-test`: verifies that
 * `--automount=/zfs,zfs` mounted a real OpenZFS pool at `/zfs`
 * (`ZFS_SUPER_MAGIC = 0x2fc12fc1`), lists `/zfs`, and reads `/zfs/hello.txt`.
 */

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <unistd.h>

#define ZFS_SUPER_MAGIC 0x2fc12fc1L

int main(void) {
    struct statfs sfs;
    memset(&sfs, 0, sizeof(sfs));
    if (statfs("/zfs", &sfs) != 0) {
        fprintf(stderr, "MOSS_ZFS_VFS_FAIL statfs(/zfs) errno=%d\n", errno);
        printf("CURIE_FC_EXIT=1\n");
        fflush(stdout);
        return 1;
    }
    if ((long)sfs.f_type != ZFS_SUPER_MAGIC) {
        fprintf(stderr, "MOSS_ZFS_VFS_FAIL bad f_type=0x%lx (expected 0x%lx)\n",
                (unsigned long)sfs.f_type, (unsigned long)ZFS_SUPER_MAGIC);
        printf("CURIE_FC_EXIT=1\n");
        fflush(stdout);
        return 1;
    }

    DIR *d = opendir("/zfs");
    int count = 0;
    if (d) {
        while (readdir(d) != NULL) {
            count++;
        }
        closedir(d);
    }

    char buf[128] = {0};
    int fd = open("/zfs/hello.txt", O_RDONLY);
    if (fd >= 0) {
        ssize_t n = read(fd, buf, sizeof(buf) - 1);
        if (n > 0) {
            while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) {
                buf[--n] = '\0';
            }
        }
        close(fd);
    }

    printf("MOSS_ZFS_VFS_PASS magic=0x%lx entries=%d hello=%s\n",
           (unsigned long)sfs.f_type, count, buf[0] ? buf : "(missing)");

    int rw_mode = 0;
    mkdir("/proc", 0555);
    mount("proc", "/proc", "proc", 0, NULL);
    FILE *cmdfp = fopen("/proc/cmdline", "r");
    if (cmdfp) {
        char cmdbuf[1024];
        if (fgets(cmdbuf, sizeof(cmdbuf), cmdfp) && strstr(cmdbuf, "curie_zfs_rw=1") != NULL) {
            rw_mode = 1;
        }
        fclose(cmdfp);
    }
    if (rw_mode) {
        int wfd = open("/zfs/curie_rw_probe.txt", O_CREAT | O_WRONLY | O_TRUNC, 0644);
        if (wfd < 0) {
            fprintf(stderr, "MOSS_ZFS_RW_FAIL open errno=%d\n", errno);
            printf("CURIE_FC_EXIT=1\n");
            fflush(stdout);
            return 1;
        }
        const char *msg = "MOSS_ZFS_RW_OK\n";
        ssize_t wn = write(wfd, msg, strlen(msg));
        int fs_rc = fsync(wfd);
        close(wfd);
        if (wn != (ssize_t)strlen(msg) || fs_rc != 0) {
            fprintf(stderr, "MOSS_ZFS_RW_FAIL write/fsync errno=%d\n", errno);
            printf("CURIE_FC_EXIT=1\n");
            fflush(stdout);
            return 1;
        }
        printf("MOSS_ZFS_RW_PASS\n");
    }

    printf("CURIE_FC_EXIT=0\n");
    fflush(stdout);
    return 0;
}
