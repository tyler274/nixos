/*
 * Curie DRM/KMS + uinput/evdev Guest Oracle (`curie-gpu-input-oracle-guest`, M6.4c/M6.4d).
 *
 * 100% static musl x86_64 binary that runs inside QEMU q35 + virtio-gpu-pci
 * (both Linux 6.18.67 `--linux-oracle` and Moss) to verify:
 *   1. `/dev/dri/card0`: DRM_IOCTL_VERSION, DRM_IOCTL_GET_CAP(DUMB_BUFFER),
 *      DRM_IOCTL_MODE_GETRESOURCES, DRM_IOCTL_MODE_CREATE_DUMB ->
 *      DRM_IOCTL_MODE_MAP_DUMB -> mmap pixel write/readback ->
 *      DRM_IOCTL_MODE_DESTROY_DUMB.
 *   2. `/dev/uinput` + `/dev/input/event*`: UI_SET_EVBIT(EV_KEY|EV_SYN),
 *      UI_SET_KEYBIT(KEY_A|BTN_SOUTH), UI_DEV_CREATE, emit KEY_A press+syn,
 *      read back `struct input_event` from `/dev/input/event*`, UI_DEV_DESTROY.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <drm/drm.h>
#include <drm/drm_mode.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

struct drm_probe_result {
    int passed;
    int err;
    char driver[64];
    uint32_t connectors;
    uint32_t crtcs;
    uint32_t dumb_handle;
    char detail[128];
};

struct uinput_probe_result {
    int passed;
    int err;
    char event_dev[64];
    int events_read;
    char detail[128];
};

static void probe_drm(struct drm_probe_result *res) {
    memset(res, 0, sizeof(*res));
    snprintf(res->driver, sizeof(res->driver), "unknown");
    snprintf(res->detail, sizeof(res->detail), "unknown");

    int fd = -1;
    for (int i = 0; i < 4; i++) {
        char path[32];
        snprintf(path, sizeof(path), "/dev/dri/card%d", i);
        fd = open(path, O_RDWR | O_CLOEXEC);
        if (fd >= 0) {
            break;
        }
    }
    if (fd < 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "open /dev/dri/card0 failed");
        return;
    }

    struct drm_version ver;
    memset(&ver, 0, sizeof(ver));
    char drv_name[64] = {0};
    ver.name = drv_name;
    ver.name_len = sizeof(drv_name) - 1;
    if (ioctl(fd, DRM_IOCTL_VERSION, &ver) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_IOCTL_VERSION failed");
        close(fd);
        return;
    }
    snprintf(res->driver, sizeof(res->driver), "%s", drv_name[0] ? drv_name : "unknown");

    struct drm_get_cap cap;
    memset(&cap, 0, sizeof(cap));
    cap.capability = DRM_CAP_DUMB_BUFFER;
    if (ioctl(fd, DRM_IOCTL_GET_CAP, &cap) != 0 || cap.value == 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_CAP_DUMB_BUFFER unsupported");
        close(fd);
        return;
    }

    struct drm_mode_card_res mres;
    memset(&mres, 0, sizeof(mres));
    if (ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &mres) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_IOCTL_MODE_GETRESOURCES failed");
        close(fd);
        return;
    }
    res->connectors = mres.count_connectors;
    res->crtcs = mres.count_crtcs;

    struct drm_mode_create_dumb cd;
    memset(&cd, 0, sizeof(cd));
    cd.width = 64;
    cd.height = 64;
    cd.bpp = 32;
    if (ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_IOCTL_MODE_CREATE_DUMB failed");
        close(fd);
        return;
    }
    res->dumb_handle = cd.handle;

    struct drm_mode_map_dumb md;
    memset(&md, 0, sizeof(md));
    md.handle = cd.handle;
    if (ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &md) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_IOCTL_MODE_MAP_DUMB failed");
        struct drm_mode_destroy_dumb dd = {.handle = cd.handle};
        (void)ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        close(fd);
        return;
    }

    uint32_t *fb = mmap(NULL, (size_t)cd.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, (off_t)md.offset);
    if (fb == MAP_FAILED) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "mmap dumb buffer failed");
        struct drm_mode_destroy_dumb dd = {.handle = cd.handle};
        (void)ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        close(fd);
        return;
    }
    fb[0] = 0xDEADBEEFU;
    fb[1] = 0xCAFEBABEU;
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    int pixel_ok = (fb[0] == 0xDEADBEEFU && fb[1] == 0xCAFEBABEU);
    munmap(fb, (size_t)cd.size);

    struct drm_mode_destroy_dumb dd = {.handle = cd.handle};
    if (ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "DRM_IOCTL_MODE_DESTROY_DUMB failed");
        close(fd);
        return;
    }
    close(fd);

    if (!pixel_ok) {
        snprintf(res->detail, sizeof(res->detail), "dumb buffer pixel readback mismatch");
        return;
    }
    res->passed = 1;
    snprintf(res->detail, sizeof(res->detail), "drm version+cap+getresources+dumb mmap rw ok");
}

static int find_curie_event_dev(char *path_out, size_t path_sz) {
    DIR *d = opendir("/dev/input");
    if (!d) {
        return -1;
    }
    struct dirent *ent;
    while ((ent = readdir(d)) != NULL) {
        if (strncmp(ent->d_name, "event", 5) != 0) {
            continue;
        }
        char cand[128];
        snprintf(cand, sizeof(cand), "/dev/input/%s", ent->d_name);
        int efd = open(cand, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (efd < 0) {
            continue;
        }
        char name[128] = {0};
        if (ioctl(efd, EVIOCGNAME(sizeof(name)), name) >= 0 &&
            strcmp(name, "curie-uinput-probe") == 0) {
            snprintf(path_out, path_sz, "%s", cand);
            closedir(d);
            return efd;
        }
        close(efd);
    }
    closedir(d);
    return -1;
}

static void probe_uinput(struct uinput_probe_result *res) {
    memset(res, 0, sizeof(*res));
    snprintf(res->event_dev, sizeof(res->event_dev), "none");
    snprintf(res->detail, sizeof(res->detail), "unknown");

    int ufd = open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    if (ufd < 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "open /dev/uinput failed");
        return;
    }
    if (ioctl(ufd, UI_SET_EVBIT, EV_KEY) != 0 ||
        ioctl(ufd, UI_SET_EVBIT, EV_SYN) != 0 ||
        ioctl(ufd, UI_SET_KEYBIT, KEY_A) != 0 ||
        ioctl(ufd, UI_SET_KEYBIT, BTN_SOUTH) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "uinput UI_SET_*BIT failed");
        close(ufd);
        return;
    }

    struct uinput_user_dev udev;
    memset(&udev, 0, sizeof(udev));
    snprintf(udev.name, UINPUT_MAX_NAME_SIZE, "curie-uinput-probe");
    udev.id.bustype = BUS_USB;
    udev.id.vendor = 0x1234;
    udev.id.product = 0x5678;
    udev.id.version = 1;
    if (write(ufd, &udev, sizeof(udev)) != (ssize_t)sizeof(udev)) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "write uinput_user_dev failed");
        close(ufd);
        return;
    }
    if (ioctl(ufd, UI_DEV_CREATE) != 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "UI_DEV_CREATE failed");
        close(ufd);
        return;
    }

    int efd = -1;
    for (int i = 0; i < 40; i++) {
        efd = find_curie_event_dev(res->event_dev, sizeof(res->event_dev));
        if (efd >= 0) {
            break;
        }
        struct timespec nap = {0, 25 * 1000 * 1000};
        nanosleep(&nap, NULL);
    }
    if (efd < 0) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "created uinput event device not found");
        (void)ioctl(ufd, UI_DEV_DESTROY);
        close(ufd);
        return;
    }

    struct input_event evs[4];
    memset(evs, 0, sizeof(evs));
    evs[0].type = EV_KEY;
    evs[0].code = KEY_A;
    evs[0].value = 1;
    evs[1].type = EV_SYN;
    evs[1].code = SYN_REPORT;
    evs[1].value = 0;
    evs[2].type = EV_KEY;
    evs[2].code = KEY_A;
    evs[2].value = 0;
    evs[3].type = EV_SYN;
    evs[3].code = SYN_REPORT;
    evs[3].value = 0;

    if (write(ufd, evs, sizeof(evs)) != (ssize_t)sizeof(evs)) {
        res->err = errno;
        snprintf(res->detail, sizeof(res->detail), "write input_event to uinput failed");
        close(efd);
        (void)ioctl(ufd, UI_DEV_DESTROY);
        close(ufd);
        return;
    }

    int saw_press = 0;
    int saw_release = 0;
    struct pollfd pfd = {.fd = efd, .events = POLLIN, .revents = 0};
    for (int tries = 0; tries < 10 && !(saw_press && saw_release); tries++) {
        int prc = poll(&pfd, 1, 50);
        if (prc <= 0) {
            continue;
        }
        struct input_event rx[16];
        ssize_t n = read(efd, rx, sizeof(rx));
        if (n > 0) {
            int cnt = (int)(n / (ssize_t)sizeof(struct input_event));
            res->events_read += cnt;
            for (int j = 0; j < cnt; j++) {
                if (rx[j].type == EV_KEY && rx[j].code == KEY_A) {
                    if (rx[j].value == 1) saw_press = 1;
                    if (rx[j].value == 0) saw_release = 1;
                }
            }
        }
    }

    close(efd);
    (void)ioctl(ufd, UI_DEV_DESTROY);
    close(ufd);

    if (!saw_press || !saw_release) {
        snprintf(res->detail, sizeof(res->detail), "missing KEY_A press/release on evdev");
        return;
    }
    res->passed = 1;
    snprintf(res->detail, sizeof(res->detail), "uinput create+emit+evdev readback ok");
}

int main(void) {
    if (getpid() == 1) {
        (void)mkdir("/proc", 0755);
        (void)mount("proc", "/proc", "proc", 0, NULL);
        (void)mkdir("/dev", 0755);
    }

    struct drm_probe_result drm;
    struct uinput_probe_result uinp;
    probe_drm(&drm);
    probe_uinput(&uinp);

    int passed = drm.passed && uinp.passed;
    printf(
        "\nCURIE_GPU_INPUT_ORACLE_JSON={\"passed\":%s,"
        "\"drm\":{\"passed\":%s,\"errno\":%d,\"driver\":\"%s\",\"connectors\":%u,\"crtcs\":%u,\"dumb_handle\":%u,\"detail\":\"%s\"},"
        "\"uinput\":{\"passed\":%s,\"errno\":%d,\"event_dev\":\"%s\",\"events_read\":%d,\"detail\":\"%s\"}}\n",
        passed ? "true" : "false",
        drm.passed ? "true" : "false",
        drm.err,
        drm.driver,
        drm.connectors,
        drm.crtcs,
        drm.dumb_handle,
        drm.detail,
        uinp.passed ? "true" : "false",
        uinp.err,
        uinp.event_dev,
        uinp.events_read,
        uinp.detail
    );
    fflush(stdout);

    if (getpid() == 1) {
        printf("CURIE_FC_EXIT=%d\n", passed ? 0 : 1);
        fflush(stdout);
    }
    return passed ? 0 : 1;
}
