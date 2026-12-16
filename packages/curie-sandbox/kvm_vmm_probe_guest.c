/*
 * Curie M8 KVM-VMM Guest Probe (`curie-kvm-vmm-probe-guest`).
 *
 * 100% static musl binary for `curie-qemu-debug --kvm-vmm-test`.
 * Exercises the Linux `/dev/kvm` VMM ioctl contract (`KVM_GET_API_VERSION`,
 * `KVM_CREATE_VM`, `KVM_SET_USER_MEMORY_REGION`, `KVM_CREATE_VCPU`, `KVM_RUN`)
 * with a tiny 16-bit real-mode payload emitting `K\n` to COM1 (`0x3f8`) + `HLT`.
 * Exits 0 with `KVM_VMM_SKIP` if `/dev/kvm` is unavailable in the guest.
 */

#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

static int is_nested_mode(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--nested") == 0) {
            return 1;
        }
    }
    FILE *fp = fopen("/proc/cmdline", "r");
    if (fp) {
        char buf[1024];
        int found = (fgets(buf, sizeof(buf), fp) && strstr(buf, "curie_kvm_nested=1") != NULL);
        fclose(fp);
        if (found) return 1;
    }
    return 0;
}

static int check_sys_nested(const char *path) {
    FILE *fp = fopen(path, "r");
    if (!fp) return -1;
    char buf[16] = {0};
    int ok = (fgets(buf, sizeof(buf), fp) && (buf[0] == '1' || buf[0] == 'Y' || buf[0] == 'y'));
    fclose(fp);
    return ok ? 1 : 0;
}

int main(int argc, char **argv) {
    int nested = is_nested_mode(argc, argv);
    const char *skip_tag = nested ? "KVM_NESTED_VMM_SKIP" : "KVM_VMM_SKIP";
    const char *pass_tag = nested ? "KVM_NESTED_VMM_PASS" : "KVM_VMM_PASS";

    int kvm_fd = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (kvm_fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == ENXIO || errno == EACCES) {
            printf("%s /dev/kvm unavailable errno=%d (%s)\n", skip_tag, errno, strerror(errno));
            printf("CURIE_FC_EXIT=0\n");
            fflush(stdout);
            return 0;
        }
        fprintf(stderr, "KVM_VMM_FAIL open(/dev/kvm) errno=%d (%s)\n", errno, strerror(errno));
        printf("CURIE_FC_EXIT=1\n");
        fflush(stdout);
        return 1;
    }

    if (nested) {
        int amd_n = check_sys_nested("/sys/module/kvm_amd/parameters/nested");
        int intel_n = check_sys_nested("/sys/module/kvm_intel/parameters/nested");
        if ((amd_n == 0 && intel_n <= 0) || (intel_n == 0 && amd_n <= 0)) {
            printf("%s nested virtualization disabled in L1 KVM\n", skip_tag);
            printf("CURIE_FC_EXIT=0\n");
            fflush(stdout);
            close(kvm_fd);
            return 0;
        }
    }

    int vm_fd = -1, vcpu_fd = -1, mmap_size = 0;
    const size_t mem_size = 4096;
    void *mem = MAP_FAILED;
    struct kvm_run *run = MAP_FAILED;

    int api = ioctl(kvm_fd, KVM_GET_API_VERSION, 0);
    if (api != KVM_API_VERSION) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_API_VERSION=%d expected=%d errno=%d\n",
                api, KVM_API_VERSION, errno);
        goto fail;
    }

    vm_fd = ioctl(kvm_fd, KVM_CREATE_VM, 0);
    if (vm_fd < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_CREATE_VM errno=%d (%s)\n", errno, strerror(errno));
        goto fail;
    }

    mem = mmap(NULL, mem_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mem == MAP_FAILED) {
        fprintf(stderr, "KVM_VMM_FAIL mmap guest mem errno=%d\n", errno);
        goto fail;
    }

    /* mov dx, 0x3f8; mov al, 'K'; out dx, al; mov al, '\n'; out dx, al; hlt */
    static const uint8_t code[] = {
        0xBA, 0xF8, 0x03,
        0xB0, 0x4B,
        0xEE,
        0xB0, 0x0A,
        0xEE,
        0xF4,
    };
    memcpy(mem, code, sizeof(code));

    struct kvm_userspace_memory_region region = {
        .slot = 0,
        .flags = 0,
        .guest_phys_addr = 0x1000,
        .memory_size = mem_size,
        .userspace_addr = (uint64_t)(uintptr_t)mem,
    };
    if (ioctl(vm_fd, KVM_SET_USER_MEMORY_REGION, &region) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_SET_USER_MEMORY_REGION errno=%d (%s)\n", errno, strerror(errno));
        goto fail;
    }

    vcpu_fd = ioctl(vm_fd, KVM_CREATE_VCPU, 0);
    if (vcpu_fd < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_CREATE_VCPU errno=%d (%s)\n", errno, strerror(errno));
        goto fail;
    }

    mmap_size = ioctl(kvm_fd, KVM_GET_VCPU_MMAP_SIZE, 0);
    if (mmap_size <= 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_VCPU_MMAP_SIZE=%d errno=%d\n", mmap_size, errno);
        goto fail;
    }

    run = mmap(NULL, (size_t)mmap_size, PROT_READ | PROT_WRITE, MAP_SHARED, vcpu_fd, 0);
    if (run == MAP_FAILED) {
        fprintf(stderr, "KVM_VMM_FAIL mmap kvm_run errno=%d\n", errno);
        goto fail;
    }

    struct kvm_sregs sregs;
    if (ioctl(vcpu_fd, KVM_GET_SREGS, &sregs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_SREGS errno=%d\n", errno);
        goto fail;
    }
    sregs.cs.base = 0;
    sregs.cs.selector = 0;
    if (ioctl(vcpu_fd, KVM_SET_SREGS, &sregs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_SET_SREGS errno=%d\n", errno);
        goto fail;
    }

    struct kvm_regs regs;
    memset(&regs, 0, sizeof(regs));
    regs.rip = 0x1000;
    regs.rflags = 0x2;
    if (ioctl(vcpu_fd, KVM_SET_REGS, &regs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_SET_REGS errno=%d\n", errno);
        goto fail;
    }

    char io_buf[32] = {0};
    size_t io_len = 0;
    int halted = 0;
    for (int step = 0; step < 32; step++) {
        if (ioctl(vcpu_fd, KVM_RUN, 0) < 0) {
            fprintf(stderr, "KVM_VMM_FAIL KVM_RUN errno=%d (%s)\n", errno, strerror(errno));
            break;
        }
        if (run->exit_reason == KVM_EXIT_IO) {
            if (run->io.direction == KVM_EXIT_IO_OUT && run->io.port == 0x3f8 && run->io.size == 1) {
                const uint8_t *p = (const uint8_t *)run + run->io.data_offset;
                for (uint32_t i = 0; i < run->io.count && io_len + 1 < sizeof(io_buf); i++) {
                    io_buf[io_len++] = (char)p[i];
                }
            }
        } else if (run->exit_reason == KVM_EXIT_HLT) {
            halted = 1;
            break;
        } else {
            fprintf(stderr, "KVM_VMM_FAIL unexpected exit_reason=%u\n", run->exit_reason);
            break;
        }
    }

    munmap(run, (size_t)mmap_size);
    close(vcpu_fd);
    munmap(mem, mem_size);
    close(vm_fd);
    close(kvm_fd);

    if (!halted || io_len != 2 || io_buf[0] != 'K' || io_buf[1] != '\n') {
        fprintf(stderr, "KVM_VMM_FAIL halted=%d io_len=%zu\n", halted, io_len);
        printf("CURIE_FC_EXIT=1\n");
        fflush(stdout);
        return 1;
    }

    printf("%s api=%d io_bytes=%zu\n", pass_tag, api, io_len);
    printf("CURIE_FC_EXIT=0\n");
    fflush(stdout);
    return 0;

fail:
    if (run != MAP_FAILED && mmap_size > 0) munmap(run, (size_t)mmap_size);
    if (vcpu_fd >= 0) close(vcpu_fd);
    if (mem != MAP_FAILED) munmap(mem, mem_size);
    if (vm_fd >= 0) close(vm_fd);
    if (kvm_fd >= 0) close(kvm_fd);
    printf("CURIE_FC_EXIT=1\n");
    fflush(stdout);
    return 1;
}
