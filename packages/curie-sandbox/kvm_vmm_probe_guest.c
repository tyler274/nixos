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

int main(void) {
    int kvm_fd = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (kvm_fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == ENXIO || errno == EACCES) {
            printf("KVM_VMM_SKIP /dev/kvm unavailable errno=%d (%s)\n", errno, strerror(errno));
            fflush(stdout);
            return 0;
        }
        fprintf(stderr, "KVM_VMM_FAIL open(/dev/kvm) errno=%d (%s)\n", errno, strerror(errno));
        return 1;
    }

    int api = ioctl(kvm_fd, KVM_GET_API_VERSION, 0);
    if (api != KVM_API_VERSION) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_API_VERSION=%d expected=%d errno=%d\n",
                api, KVM_API_VERSION, errno);
        close(kvm_fd);
        return 1;
    }

    int vm_fd = ioctl(kvm_fd, KVM_CREATE_VM, 0);
    if (vm_fd < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_CREATE_VM errno=%d (%s)\n", errno, strerror(errno));
        close(kvm_fd);
        return 1;
    }

    const size_t mem_size = 4096;
    void *mem = mmap(NULL, mem_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mem == MAP_FAILED) {
        fprintf(stderr, "KVM_VMM_FAIL mmap guest mem errno=%d\n", errno);
        close(vm_fd);
        close(kvm_fd);
        return 1;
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
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }

    int vcpu_fd = ioctl(vm_fd, KVM_CREATE_VCPU, 0);
    if (vcpu_fd < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_CREATE_VCPU errno=%d (%s)\n", errno, strerror(errno));
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }

    int mmap_size = ioctl(kvm_fd, KVM_GET_VCPU_MMAP_SIZE, 0);
    if (mmap_size <= 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_VCPU_MMAP_SIZE=%d errno=%d\n", mmap_size, errno);
        close(vcpu_fd);
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }

    struct kvm_run *run = mmap(NULL, (size_t)mmap_size, PROT_READ | PROT_WRITE, MAP_SHARED, vcpu_fd, 0);
    if (run == MAP_FAILED) {
        fprintf(stderr, "KVM_VMM_FAIL mmap kvm_run errno=%d\n", errno);
        close(vcpu_fd);
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }

    struct kvm_sregs sregs;
    if (ioctl(vcpu_fd, KVM_GET_SREGS, &sregs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_GET_SREGS errno=%d\n", errno);
        munmap(run, (size_t)mmap_size);
        close(vcpu_fd);
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }
    sregs.cs.base = 0;
    sregs.cs.selector = 0;
    if (ioctl(vcpu_fd, KVM_SET_SREGS, &sregs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_SET_SREGS errno=%d\n", errno);
        munmap(run, (size_t)mmap_size);
        close(vcpu_fd);
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
    }

    struct kvm_regs regs;
    memset(&regs, 0, sizeof(regs));
    regs.rip = 0x1000;
    regs.rflags = 0x2;
    if (ioctl(vcpu_fd, KVM_SET_REGS, &regs) < 0) {
        fprintf(stderr, "KVM_VMM_FAIL KVM_SET_REGS errno=%d\n", errno);
        munmap(run, (size_t)mmap_size);
        close(vcpu_fd);
        munmap(mem, mem_size);
        close(vm_fd);
        close(kvm_fd);
        return 1;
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
        return 1;
    }

    printf("KVM_VMM_PASS api=%d io_bytes=%zu\n", api, io_len);
    fflush(stdout);
    return 0;
}
