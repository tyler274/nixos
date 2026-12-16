---
name: moss-nested-vmm-debug
description: KVM and nested SVM virtualization bring-up and debugging with curie-qemu-debug (--kvm-vmm-test, --nested-vmm-test) and libkernel-vmm (VMCB, NPT, VMEXIT).
---

# Moss KVM & Nested Virtualization Debugging

## 1. L1 KVM Guest Oracle (`--kvm-vmm-test`)

```sh
nix run .#curie-qemu-debug -- --kvm-vmm-test
```

Boots QEMU `q35` with `-enable-kvm -cpu host,+svm` (or `-accel tcg -cpu max,+svm` with `--no-kvm`), loads `kvm` / `kvm_amd` / `kvm_intel`, and runs `curie-kvm-vmm-probe-guest` (`KVM_GET_API_VERSION == 12`, `KVM_CREATE_VM`, `KVM_SET_USER_MEMORY_REGION`, `KVM_CREATE_VCPU`, `KVM_RUN` `OUT 0x3f8` + `HLT` -> `KVM_VMM_PASS`, or `KVM_VMM_SKIP` if `/dev/kvm` is absent).

## 2. L0 -> L1 -> L2 Nested SVM Oracle (`--nested-vmm-test`)

```sh
nix run .#curie-qemu-debug -- --nested-vmm-test
nix run .#curie-qemu-debug -- --nested-vmm-test --kernel /path/to/moss
```

- Boots L0 QEMU with `+svm` and `kvm_amd.nested=1 kvm_intel.nested=1` (`curie_kvm_nested=1`).
- Emits `KVM_NESTED_VMM_PASS` (or `KVM_NESTED_VMM_SKIP` when L0/L1 lacks nested KVM).
- Can also be gated via `curie-cyrene-readiness --include-nested-vmm`.

## 3. `libkernel-vmm` Invariants

- AMD APM Vol. 2 `Vmcb` (`4096 B`, `save @ 0x400`, `INTERCEPT_IOIO_PROT = 1<<27`, `INTERCEPT_MSR_PROT = 1<<28`, `INTERCEPT_SHUTDOWN = 1<<31`, `INTERCEPT_VMRUN` required).
- `NptSpace`: 48-bit GPA (`1<<48`), 52-bit HPA (`1<<52`), strict GPA & HPA slot disjointness, and `W^X`.
- `VcpuRunCoordinator`: packed atomic `(VcpuState, npt_gen)` CAS preventing halt-vs-NPT-kick lost wakeups.
