---
name: rust-uefi-secureboot-dev
description: Modern Rust 2024+ patterns for no_std UEFI bootloaders (PhiLia093), hardened UEFI memory allocators (ElyMalloc), Secure Boot PK/KEK/db enrollment, SBAT/UKI signing, and TPM2 PCR verification in headless OVMF + swtpm harnesses.
---

# Rust 2024+ UEFI & Secure Boot Development (`PhiLia093`)

Guidelines for developing and verifying **`tyler274/PhiLia093`** (`x86_64-unknown-uefi` and `aarch64-unknown-uefi`).

## 1. Core Safety Rules

- Keep configuration parsers, BLS sorting, phase planning, and bootmenu state machines inside `#![no_std]` `#![forbid(unsafe_code)]` crates (`philia093-bls`, `philia093-config`, `philia093-parsing`, `philia093-menu-core`).
- Never form unaligned references into variable-length UEFI device paths or PE/COFF headers; verify alignment and bounds first.
- Use `extern "efiapi"` for all firmware entry points and protocol callbacks, `#[unsafe(no_mangle)]`, and `#![deny(unsafe_op_in_unsafe_fn)]`.
- Guard UEFI, PE/COFF, UKI, and TCG2 structs with `#[repr(C)]` and compile-time `size_of` / `offset_of!` assertions.

## 2. Secure Boot, SBAT & Measured Handoff

- Verify signatures against enrolled `PK`/`KEK`/`db` keys and maintain SBAT generation metadata (`sbat.csv`) for clean revocation without exhausting `dbx`.
- Measure kernel, initrd, and command line into TPM2 PCR banks before `ExitBootServices()`.
- Lock the interactive bootmenu command-line editor strictly read-only under `elysian-eac`.
- Zeroize transient passphrase/unseal buffers before transferring control to kernel main.

## 3. Headless Verification Harness

```sh
cargo fmt --all -- --check
cargo build --target x86_64-unknown-uefi
cargo build --target aarch64-unknown-uefi
cargo clippy --target x86_64-unknown-uefi -- -D warnings
cargo clippy --target aarch64-unknown-uefi -- -D warnings
./hack/dev/run/stage0-visual-smoke.sh debug
```

Always test against ephemeral OVMF + `swtpm` state; never touch `/var/lib/sbctl` or bare-metal NVRAM from automated harnesses.
