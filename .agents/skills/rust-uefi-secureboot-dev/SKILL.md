---
name: rust-uefi-secureboot-dev
description: Modern Rust 2024+ patterns for no_std UEFI bootloaders (such as Sprout), MI_SECURE UEFI memory allocators, Secure Boot PK/KEK/db enrollment, SBAT/UKI signing, and TPM2 PCR verification in headless OVMF + swtpm harnesses.
---

# Rust 2024+ UEFI and Secure Boot Development

Use this skill when developing or auditing `#![no_std]` UEFI bootloaders (`x86_64-unknown-uefi` and `aarch64-unknown-uefi`), PE/COFF / UKI parsers, UEFI memory backends for hardened allocators (`ElyMalloc`), Secure Boot policy enforcement, or TPM2 PCR measurement pipelines.

## 1. Non-Negotiable Safety Boundaries

- **Never touch host bare-metal Secure Boot state**: Keep all work strictly isolated from host Secure Boot directories (such as `/var/lib/sbctl` or `/etc/secureboot`) and any mounted host ESP (`/boot`, `/efi`).
- **Ephemeral test keys only**: All automated tests and CI harnesses must generate fresh ephemeral PK/KEK/db keypairs inside a temporary directory and enroll them into a disposable per-run copy of `OVMF_VARS.fd`.
- **Dual-architecture parity**: Every UEFI crate change must build and pass Clippy cleanly for both `x86_64-unknown-uefi` and `aarch64-unknown-uefi` (plus `cargo fmt --all -- --check`).

## 2. Modern Rust 2024+ UEFI Safety Patterns

### Strict pointer discipline over UEFI ABI tables
UEFI firmware passes C-ABI tables (`EFI_SYSTEM_TABLE`, `EFI_BOOT_SERVICES`, device-path nodes, SMBIOS/ACPI tables, TCG2 event logs) that are frequently packed or unaligned.
- Always use `&raw const` / `&raw mut` and `core::ptr::read_unaligned` / `write_unaligned` when traversing variable-length UEFI device paths or PE/COFF headers. Verify alignment and byte-slice bounds before creating any typed reference.
- Use `extern "efiapi"` for all firmware entry points and protocol callbacks (correct ABI on both `x86_64` MS-ABI and `aarch64` AAPCS64).
- Mark entrypoints with Rust 2024 `#[unsafe(no_mangle)]` and keep `#![deny(unsafe_op_in_unsafe_fn)]` enabled.

### Compile-time ABI layout verification
Guard every UEFI / PE-COFF / UKI / TCG2 struct with `#[repr(C)]` and inline `const` layout assertions:

```rust
use core::mem::{offset_of, size_of};

#[repr(C)]
pub struct PeCoffFileHeader {
    pub machine: u16,
    pub number_of_sections: u16,
    pub time_date_stamp: u32,
    pub pointer_to_symbol_table: u32,
    pub number_of_symbols: u32,
    pub size_of_optional_header: u16,
    pub characteristics: u16,
}

const _: () = {
    assert!(size_of::<PeCoffFileHeader>() == 20);
    assert!(offset_of!(PeCoffFileHeader, size_of_optional_header) == 16);
};
```

### Boot Services lifetime & `ExitBootServices` typestate
UEFI Boot Services memory and protocols become invalid the moment `ExitBootServices` succeeds:
- Model the bootloader phase with a linear typestate (for example, `BootPhase` consuming `BootServices` and returning `(RuntimePhase, MemoryMap)`) so no code path can invoke `AllocatePages`, `LocateProtocol`, or console I/O after exiting boot services.
- Keep `SyncUnsafeCell` / `UnsafeCell` wrappers for the global UEFI system table handle strictly scoped to the active boot phase, clearing or invalidating the pointer before `ExitBootServices`.
- Handle the UEFI `ExitBootServices` retry rule: if the memory-map key changes (`EFI_INVALID_PARAMETER`), re-fetch `GetMemoryMap` into a pre-allocated buffer (zero heap allocations between `GetMemoryMap` and `ExitBootServices`) and retry once.

## 3. Hardened `no_std` Allocator (`MI_SECURE`) on UEFI

Bootloaders parse untrusted or externally stored inputs (FAT32 filesystems, BLS entries, config files, PE/COFF images, initrds, X.509 certificates). Running a hardened allocator (such as `ElyMalloc` with `MI_SECURE` invariants intact) reduces boot-time memory-corruption risk:
- Implement the `no_std` `BackingMemory` / `Platform` trait directly on `EFI_BOOT_SERVICES.AllocatePages` (`AllocateAnyPages`, `EfiLoaderData`) and `FreePages` using 4 KiB page granularity.
- Use `EFI_RNG_PROTOCOL` (when present, falling back to CPU `RDRAND`/`CNTVCT_EL0` mixed with firmware time) to seed the `MI_SECURE` free-list XOR cookie early in `efi_main`.
- Keep encoded free-lists, 8-byte `{canary, delta}` block trailers, and `0xDE` slack fill enabled.
- Where hardware page-table manipulation is unavailable in Boot Services, document guard-page degradation clearly and avoid silently weakening canary/encoding checks.
- Quiesce the allocator and stop allocating before calling `GetMemoryMap` + `ExitBootServices`.

## 4. Secure Boot, UKI, SBAT, and TPM2 PCR Architecture

### Direct custom-key Secure Boot vs Shim
- **Direct custom-key (Lanzaboote / Sprout native model)**: Firmware verifies the bootloader PE image and/or signed UKI directly against enrolled `db` (or `KEK`/`PK` hierarchy) via UEFI `LoadImage` (Security Architectural Protocol). Simpler attack surface, zero Shim dependency, full control over PCR7 authority.
- **Shim + MOK model**: Required when booting under Microsoft 3rd-Party UEFI CA without custom `PK`/`KEK`/`db`. When supporting Shim, embed a valid `.sbat` PE section (generation metadata, comma-separated CSV rows) so revocations work cleanly without burning `dbx` space, and ensure chainloaded kernels verify via Shim Lock Protocol or `LoadImage`.

### UKI and Authenticode verification hygiene
- Validate PE/COFF bounds carefully: section table bounds, `SizeOfImage`, `SizeOfHeaders`, and `OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_SECURITY]` offsets must be checked with checked arithmetic (`checked_add`, `checked_mul`) before slicing.
- For UKI sections (`.linux`, `.initrd`, `.cmdline`, `.osrel`, `.uname`, `.sbat`, `.pcrpkey`), verify that the entire UKI PE image is verified as a single signed artifact so `.cmdline` and `.initrd` cannot be tampered with independently.

### TPM2 (TCG2) PCR measurements
When `EFI_TCG2_PROTOCOL` is available:
- Measure boot configuration, selected BLS entry, kernel command line, and initrd/UKI components before transferring control using `HashLogExtendEvent` with well-defined TCG PC Client event types (`EV_IPL`, `EV_EFI_ACTION`, `EV_COMPACT_HASH`) and consistent PCR indices:
  - **PCR 4**: Boot manager / EFI application images (measured by firmware on `LoadImage`).
  - **PCR 7**: Secure Boot state (`SecureBoot`, `PK`, `KEK`, `db`, `dbx`) and signing authority (measured by firmware).
  - **PCR 8 / 9 / 11 / 12**: Kernel command line, initrd, and UKI sections (depending on policy; keep PCR assignments documented and stable so LUKS/ZFS TPM sealing does not drift).
- Never silently ignore a `HashLogExtendEvent` error when TPM2 measurement is required by policy; surface or fail closed according to the bootloader security mode.

## 5. Rust 1.100+, `Allocator`, `DropGuard`, and Bounded Kani/Miri Verification

- **Scoped `core::alloc::Allocator` & `DropGuard`**: Wire `ElyMalloc` UEFI arenas behind `core::alloc::Allocator` (feature-gated when supporting pre-1.100 toolchains) for fallible PE/UKI/BLS parsing, and use `core::mem::DropGuard` to guarantee temporary UEFI Boot Services buffers (`FreePages`/`CloseProtocol`) and temp ESP staging files in `nixos-tool` are cleaned up on every error path.
- **Cargo hygiene**: Keep workspace crates free of unused dependencies and apply `min-publish-age` policy guidance on host tooling dependencies (`crates/nixos-tool`).
- **Bounded Kani proofs + host unit-test twins**: Target the highest-consequence bootloader and installer invariants with `#[kani::proof]` harnesses plus matching `#[cfg(test)]` twins (run in Tier 2 CI):
  - BLS `+tries-done` boot-counter parsing, decrement state machine, and version comparator total-order / panic-freedom.
  - `.sbat` 512-byte section alignment and PE/COFF header bounds validation.
  - Installer ESP path-traversal rejection and safe GC invariants (never deleting active, currently booted, or foreign ESP files).
- **Miri on host crates**: Run `cargo +nightly miri test` on pure-Rust BLS/config/PE parsers and allocator core logic to verify strict provenance and absence of aliasing UB.

## 6. Headless OVMF + `swtpm` Verification Matrix

Every Secure Boot or TPM2 PR should run an automated headless QEMU + OVMF (Secure Boot build) + `swtpm` test suite verifying both positive and negative cases:

Run the harnesses from the repository's `nix develop` shell, which puts QEMU and `swtpm` on `PATH` and sets `OVMF_CODE_PATH`/`OVMF_VARS_PATH`. Never search `/nix/store` for QEMU or firmware; if a tool or firmware is missing, add it to the dev shell.

1. **Ephemeral setup**: Generate temporary PK, KEK, and db keys; copy `OVMF_VARS.ms.fd` (or empty Secure Boot `OVMF_VARS.fd`) into a temporary directory; enroll keys via `virt-fw-vars` or an ephemeral enrollment EFI utility; start `swtpm socket --tpm2`.
2. **Positive signed boot**: Sign the UEFI bootloader (and test UKI/payload) with the ephemeral `db` key, boot headless QEMU (`-machine q35,smm=on`, `-global driver=cfi.pflash01,property=secure,value=on`, `-chardev socket,id=chrtpm,... -tpmdev emulator,id=tpm0,chardev=chrtpm -device tpm-tis,tpmdev=tpm0`), and assert expected serial output + `SecureBoot == 1` + non-zero expected TPM2 PCR7/PCR4/custom PCR values.
3. **Negative tamper rejection (mandatory)**:
   - Boot an **unsigned** EFI binary: firmware/bootloader MUST refuse execution (`EFI_SECURITY_VIOLATION` / `Access Denied`).
   - Boot a **mutated signed UKI** (flip 1 byte in `.cmdline` or `.linux` after signing): MUST be rejected.
   - Where `dbx` revocation is tested, revoke the image digest in `dbx` and assert rejection even though the signing certificate is in `db`.

## 7. Review Checklist

- [ ] Both `x86_64-unknown-uefi` and `aarch64-unknown-uefi` pass `cargo build` and `cargo clippy`.
- [ ] Zero references to host `/var/lib/sbctl` or real ESP paths.
- [ ] All packed/unaligned UEFI/PE/TCG2 accesses use `&raw const`/`&raw mut` + `read_unaligned` and checked integer arithmetic.
- [ ] `ExitBootServices` prevents subsequent Boot Services calls and performs zero allocations between `GetMemoryMap` and `ExitBootServices`.
- [ ] Positive signed boot, TPM2 PCR assertion, and negative tamper-rejection tests all executed and passing.
