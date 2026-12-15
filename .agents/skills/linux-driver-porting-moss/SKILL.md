---
name: linux-driver-porting-moss
description: Clean-room Linux-to-Moss Rust 2024+ driver porting guide covering PCIe ECAM, BAR/PAT WC/UC mapping, MSI/MSI-X async IRQ-to-waker bridges, DMA sg_table, request_firmware, cdev/ioctl/mmap/dma-buf, NVMe, xHCI/HID/uinput, and NVIDIA open-gpu-kernel-modules GSP-RM + nvidia-drm for Cyrene.
---

# Clean-Room Linux-to-Moss Driver Porting (Cyrene Hardware)

Use this skill when designing or porting hardware drivers to `moss-kernel` (`x86_64` / `aarch64`, Rust 2024+ `#![no_std]`) targeting Cyrene's workstation hardware, including Steam/Proton and NVIDIA RTX 4090 GPU support guided by the MIT/GPLv2 `NVIDIA/open-gpu-kernel-modules` reference.

## 1. Clean-Room Porting Principles

- **Idiomatic Moss architecture, not line-by-line C translation**: Express Linux driver state machines using Rust 2024 typestates, `Pin` / `pin-init` for DMA descriptors, `core::alloc::Allocator` (scoped `ElyMalloc` / DMA arenas), `core::mem::DropGuard` for rollback on partial probe failure, `arbitrary_self_types` (`self: Arc<Self>`), and Moss's async kernel executor.
- **Strict provenance & volatile MMIO**: Never form `&mut` references to MMIO BARs or DMA descriptor rings. Use typed `MmioRegion` wrappers built on `core::ptr::read_volatile` / `write_volatile` and `&raw const` / `&raw mut` with `const { assert!(...) }` + `core::mem::offset_of!` layout checks.
- **License hygiene**: Keep Moss kernel drivers clean-room Rust aligned with Moss's license, referencing hardware specifications, Linux UAPI contracts, and MIT/GPLv2 `NVIDIA/open-gpu-kernel-modules` protocol structures cleanly.

## 2. Cyrene Workstation Hardware Matrix & Bring-Up Order

Bring up drivers in staged QEMU-verifiable tiers before bare-metal testing:

| Stage | Cyrene Device (PCI ID) | QEMU / Virtual Stand-In | Key Kernel Primitives Needed |
| --- | --- | --- | --- |
| **1. Bus & Storage** | PCIe root + ACPI MCFG; Samsung 980 PRO (`144d:a80a`), 990 PRO (`144d:a80c`), Crucial P310 (`c0a9:5426`) | `curie-qemu-debug --nvme-size 64M` (`q35` + `nvme`) | PCIe ECAM, BAR0 `UC-`, MSI/MSI-X, 4 KiB PRP/SGL DMA, async SQ/CQ ring |
| **2. Display Baseline** | Early framebuffer / `virtio-gpu` | `curie-qemu-debug --virtio-gpu` (`virtio-gpu-pci`) | KMS/DRM `/dev/dri/card0`, GEM buffers, `mmap`, `dma-buf`, atomic modeset |
| **3. Input & USB** | AMD 800-series & Granite Ridge xHCI (`1022:43fd`, `1022:15b6..15b8`), ASMedia ASM4242 (`1b21:2426`) | `curie-qemu-debug --xhci` (`qemu-xhci` + `usb-kbd`/`usb-tablet`) | xHCI TRB rings, Event Ring MSI-X, HID report parser, `/dev/input/event*`, `/dev/uinput` |
| **4. Networking & Audio** | Realtek RTL8126 5GbE (`10ec:8126`), MediaTek MT7925 Wi-Fi 7 (`14c3:0717`), AMD Ryzen HDA (`1022:15e3`) + NVIDIA HDMI HDA (`10de:22ba`) | `virtio-net-pci` / `e1000e` / `intel-hda` | RX/TX DMA ring pools, NAPI-like async poll, `request_firmware`, ALSA/PipeWire PCM |
| **5. NVIDIA RTX 4090 (Ada AD102)** | NVIDIA AD102 (`10de:2684`) + AMD Granite Ridge iGPU (`1002:13c0`) | QEMU PCIe BAR/MMIO/PAT unit + stub RPC harness, then bare-metal trial | `PAT` `WC` (BAR1 VRAM) + `UC` (BAR0 regs), `request_firmware` (`gsp_ad10x.bin`), GSP-RM RPC queues, `nvidia-drm` / `drm_syncobj` / Vulkan WSI for Steam + Proton |

## 3. Core Driver Building Blocks in Moss

### PCIe ECAM & BAR Mapping with `PAT` (`WC` / `UC`)
1. Discover ECAM base addresses from ACPI `MCFG` (falling back to QEMU `q35` `0xb000_0000` only when testing without ACPI).
2. Map each ECAM bus window as `UC` (uncacheable); size 64-bit BARs by writing `0xFFFF_FFFF` while decoding is disabled, reading back the mask, restoring the original BAR value, and enabling `PCI_COMMAND_MEMORY | PCI_COMMAND_MASTER` + `PCI_COMMAND_INTX_DISABLE` when MSI/MSI-X is active.
3. Configure x86_64 `IA32_PAT` MSR consistently across BSP and all APs so page-table entries cleanly select:
   - **`UC` / `UC-`** for control registers (BAR0 MMIO, NVMe doorbells, xHCI operational registers, NVIDIA BAR0).
   - **`WC` (Write-Combining)** for prefetchable VRAM apertures (NVIDIA BAR1 framebuffer/VRAM) to prevent catastrophic CPU-to-VRAM write stalls.
   - Verify `PAT` PTE bit encodings (`PWT`, `PCD`, `PAT`) with bounded Kani proofs and host unit tests in `libkernel`.

### MSI / MSI-X & Async IRQ-to-Waker Bridge
- Program the PCIe MSI-X table (in the BAR indicated by the MSI-X capability) with LAPIC destination APIC ID + dedicated IDT vector (`0x40..0xEF`), unmasked per-vector.
- Keep the top-half interrupt handler strictly lock-free and non-allocating:
  1. Acknowledge device interrupt / record pending bit in an `AtomicU64` mask (`Ordering::Release`).
  2. Call `Waker::wake_by_ref()` (or push onto a lock-free wake ring) and send LAPIC EOI.
- Never hold a spinlock or IRQ guard across `.await` in the bottom-half async driver task; drain the atomic completion queue in a loop before re-registering the waker to avoid lost wakeups.

### Coherent & Streaming DMA (`sg_table`)
- Allocate coherent DMA descriptors (NVMe SQ/CQ, xHCI DCBAA/TRB rings, GSP-RM RPC command/status queues) from physically contiguous page-aligned frames (`PAGE_ALLOC`), zeroed before publishing physical addresses to the device.
- Wrap DMA rings in `Pin` (`PhantomPinned`) so virtual and physical addresses stay fixed for the lifetime of the hardware registration.
- Model multi-page user/kernel I/O buffers with a scatter-gather list (`SgTable` / `SgEntry { phys_addr, len }`) backed by pinned physical pages, ensuring DMA completion before unpinning or freeing pages (use `DropGuard` on submission error paths).
- Emit explicit memory barriers (`core::sync::atomic::fence(Ordering::SeqCst)` / `Release`) before writing hardware MMIO doorbells.

### `request_firmware`
- Load firmware images (such as NVIDIA GSP firmware blobs under `/lib/firmware/nvidia/<ver>/gsp_ad10x.bin` or Wi-Fi firmware) asynchronously via Moss's VFS from `/lib/firmware` (or mounted SquashFS `/nix/store` firmware trees) into DMA-mapped pages.
- Validate header magic, ELF/signature lengths, and checked arithmetic bounds before handing physical addresses to device bootloaders (such as NVIDIA Falcon / RISC-V GSP boot).

### Userspace Interfaces: `cdev`, `ioctl`, `mmap`, and `dma-buf`
- **`cdev` & `ioctl`**: Register character devices under `/dev` (`/dev/nvme0n1`, `/dev/dri/card0`, `/dev/dri/renderD128`, `/dev/nvidia0`, `/dev/nvidiactl`, `/dev/nvidia-uvm`, `/dev/input/event*`, `/dev/uinput`). Define every `ioctl` struct with `#[repr(C)]` and compile-time `size_of` / `offset_of!` assertions matching Linux x86_64 UAPI; copy via fault-catching `copy_from_user` / `copy_to_user`.
- **`mmap`**: Implement device VMA fault/map handlers supporting both `WC` VRAM mappings (`VM_IO | VM_PFNMAP`) and cached/coherent GEM shmem buffers, honoring `PAT` flags and refcounting backing pages safely on `munmap` / process exit.
- **`dma-buf`**: Expose shareable GPU/display buffers as anonymous file descriptors supporting `DMA_BUF_IOCTL_SYNC`, `poll`, and cross-driver import/export (`PRIME` for Wayland compositors, Mesa/Vulkan WSI, and Proton/DXVK).

## 4. NVIDIA GSP-RM + `nvidia-drm` Bring-Up Roadmap (AD102 / RTX 4090)

Guided by `NVIDIA/open-gpu-kernel-modules`:
1. **BAR0 + BAR1 + MSI-X + `PAT` WC**: Verify PCIe enumeration (`10de:2684`), BAR0 register reads (`NV_PMC_BOOT_0` / `NV_PMC_BOOT_42` identifying AD102), and BAR1 WC mapping.
2. **GSP-RM Firmware Boot**: Load `gsp_ad10x.bin` via `request_firmware`, build the GSP boot-args & libos memory map, bootstrap the RISC-V GSP processor, and wait for the `GSP_INIT_DONE` RPC message over the shared sysmem command/message ring.
3. **Resource-Manager Control & Channel Plumbing**: Expose `/dev/nvidiactl`, `/dev/nvidia0`, `/dev/nvidia-modeset`, and `/dev/nvidia-uvm` ioctl surfaces forwarding GPU resource allocations/controls to GSP-RM and mapping GPU channels/doorbells into userspace.
4. **`nvidia-drm` KMS + Syncobj**: Expose `/dev/dri/card0` + `/dev/dri/renderD128` with atomic KMS modesetting, GEM/PRIME `dma-buf`, and timeline `drm_syncobj` required by KDE Wayland, Vulkan ICD, and Steam/Proton (`DXVK`/`vkd3d-proton`).

## 5. Verification Checklist

- [ ] PCIe/BAR/PAT/DMA bitfield math has bounded Kani proofs + `#[cfg(test)]` host twins in `libkernel`.
- [ ] All MMIO and DMA descriptor accesses use volatile ops + `&raw const`/`&raw mut` + `fence` before doorbell writes.
- [ ] Driver bring-up verified first in `curie-qemu-debug` (NVMe / `virtio-gpu` / `xhci`) with GDB and symbolized logs before bare-metal testing.
- [ ] Zero spinlocks or IRQ-disabled guards held across `.await` points.
