---
name: elyos-stack-driver
description: ElyOS (Elysian-Realm Operating System) Layer 2 specialization covering the 6-repo OS inventory, /agents/elysian/host ZFS layout, L1 sub-host MCP bridge policy, Shadow Dogfood Protocol (DAB-1484), blocking 5-tool formal proof gates (Verus, Loom, Kani, Miri, Lean 4), Elysia dual-target ktest, and OS release/docs invariants.
---

# ElyOS Stack Driver (Layer 2)

Operating-system domain overlay for the **ElyOS (Elysian-Realm Operating System)** stack. Always pair with the Layer 1 orchestration core (`elysian-swarm-driver`) and shared tooling guide (`elysian-cli-mcp-architecture`).

---

## 1. Stack Repository Inventory

| Repository | Default Branch | Role |
| --- | --- | --- |
| `tyler274/elysian-realm` | `main` | Umbrella OS stack CLI, NixOS modules/packages, Book (`docs/book`), unified formal toolchain (`?dir=nix/formal-toolchain`), `elynix`, `elysian-cuda-vk`, `elysian-ai-copilot`, `elysian-proof-referee` |
| `tyler274/Elysia` | `master` | Pure-Rust kernel virtual workspace (`crates/kernel`, `crates/fs/*`, `crates/net/*`, `crates/drivers/*`, `crates/zfs/elysia-zfs`, `formal/{verus,lean}`) |
| `tyler274/PhiLia093` | `main` | `#![no_std]` UEFI bootloader (`x86_64-unknown-uefi`, `aarch64-unknown-uefi`), BLS/UKI/Secure Boot/TPM2, `memtest`, `formal/{verus,lean}` |
| `tyler274/ElyLD` | `main` | Parallel linker derived from Wild (`elyld`, `libelyld`, `elyld-hardening`, differential linker bench) |
| `tyler274/ElyMalloc` | `main3` | Hardened `MI_SECURE` allocator (`elymalloc-core`, `elymalloc-c`, `vma-core`, `vma-c`) |
| `tyler274/nixos` | `main` | Thin downstream host configuration (`cyrene.boot.usePhiLia093 = false` default) |

Always clone fresh ephemeral workspaces over **HTTPS** (`https://github.com/tyler274/<repo>.git`) onto the dedicated `agents` ZFS pool whenever `/agents/elysian/host` is mounted:

- **Clones:** `/agents/elysian/host/work/<track>` (fallback: `/tmp/<track>` only when `/agents/elysian/host` is absent).
- **Temp files:** `TMPDIR=/agents/elysian/host/tmp` (verifiers use `/agents/elysian/host/tmp/<verifier>-*`).
- **Cargo build cache:** `CARGO_TARGET_DIR=/agents/elysian/host/cache/target` (keep builds off `rpool/nixos/tmp`).
- **Nested sub-host VM disks:** `/agents/elysian/vms/` (`agents/elysian/vms` ZFS CoW clones; see `elysia-subhost-lab/SKILL.md`).
- **Shadow forge state:** `/agents/elysian/forge/` (`agents/elysian/forge` ZFS dataset with snapshot-on-push and fail-closed `findmnt` mount guard; see `irontomb-forge/SKILL.md`).

Never modify protected host working copies, `/boot`, `/efi`, `/var/lib/sbctl`, physical block devices/pools/NVRAM, or `hosts/cyrene/default.nix`.

---

## 2. L1 Sub-Host `elysian-subhost-mcp` Policy

Use the capability-scoped `elysian-subhost-mcp` bridge (`stdio`, `vsock`, or `/run/elysian-subhost/*.sock`) for host and CI runner access into the L1 sub-host:

- Never grant `CAP_HOST_STORAGE_MUTATE` across the bridge.
- Never pass `/boot`, `/efi`, `/etc/nixos`, `/var/lib/sbctl`, `/dev/*`, or `/tmp/*` paths across the bridge.
- Validate and canonicalize every remote command target inside the guest workspace root before execution.

---

## 3. Shadow Dogfood Protocol (`DAB-1484` / `M29.4`)

While IronTomb and `elygit` run in shadow dogfood mode:

1. **Authoritative sources remain unchanged:** Linear, GitHub, and upstream C `git` are 100% authoritative.
2. **Hard-blocked outbound writes:** `shadow_mode = true` unconditionally blocks outbound writes back to Linear, GitHub, or upstream remotes at **both** the policy layer and the transport layer (even if a caller misconfigures `transport_outbound_enabled = true` or presents a valid HITL token).
3. **Dual-protocol MCP routing:** `elysian-acp-agent::dual_mcp` wires `irontomb-mcp` alongside `linear-mcp`. Reads are permitted on both; `ShadowWrite` is strictly confined to `irontomb-mcp`; cross-server tool spoofing is rejected fail closed.
4. **Redacted telemetry only:** Record latency, parity, and outbound-block counters through `elysian-dogfood-telemetry` (`MAX_TELEMETRY_EVENTS = 256`, `MAX_TELEMETRY_TEXT_BYTES = 4096`), which strips credentials, bearer tokens, API keys, sensitive `key=value` assignments, emails, NUL bytes, and control characters before storage.
5. **No `elygit-shadow` mutation:** `elygit-shadow` performs differential parity checks against upstream C `git` and never mutates authoritative refs.

---

## 4. Mandatory Blocking 5-Tool Formal Verification & OS Concurrency Gate

Follow `elysia-formal-concurrency` whenever touching atomics, concurrency, drivers/IRQ-to-waker bridges, network/storage protocols, syscalls, parsers, security invariants, unbounded invariants, or mathematical specifications. All **five tools** are **BLOCKING** for PR submission and verifier sign-off:

1. **Verus** (unbounded `forall N` inductive invariants): `formal/verus/*.rs`, `snake_case` module names, zero `assume`/`admit`/`unsafe`, standalone **`fn main() {}`** (verify directly **without** `--crate-type=lib`). Register every new proof via a drop-in **`formal/proof-manifest.d/*.toml`** (`unbound=0`; do not edit shared `formal/proof-manifest.toml` concurrently). Always report results strictly as **`N verified (0 errors)`** plus the cumulative repo total (never legacy slash-zero notation).
2. **Loom DPOR** (required on any new/modified `Atomic*`, `Ordering::*`, lock-free queue/ring, IRQ-to-waker bridge, or concurrent refcount): `RUSTFLAGS="--cfg loom" LOOM_MAX_PREEMPTIONS=2 cargo test --release --target x86_64-unknown-linux-gnu -p <crate> --lib loom_tests`.
3. **Kani** (bounded bit-exact Rust model checking): `--solver cadical`, **zero `kani::assume`** in harnesses.
4. **Miri** (strict-provenance Tree Borrows **with leak detection enabled**): `MIRIFLAGS="-Zmiri-tree-borrows -Zmiri-strict-provenance" cargo +nightly miri test` (do not pass `-Zmiri-ignore-leaks`).
5. **Lean 4 `4.35.0` + `lean4export` NDJSON `3.1.0`**: Consume the unified flake `github:tyler274/elysian-realm?dir=nix/formal-toolchain` (zero `pkgs.elan`). Core Lean 4 only (no Mathlib, no `sorry`/`admit`/`axiom`/`unsafe`/`implemented_by`/`extern`; allowed axioms: `Classical.choice`, `Quot.sound`, `propext`). Never invoke `leanexport --version` (it blocks on stdin).
6. **Dual-target kernel unit tests (`Elysia`)**: Use `#[cfg_attr(target_os = "none", elysia_macros::ktest)]` and `#[cfg_attr(not(target_os = "none"), test)]` instead of bare `#[test]` so `aarch64-unknown-none-softfloat` and host `usertest` both stay green.

- **No `crates/kernel/` evasion or headroom-filling:** `crates/kernel/` is strictly the public-facing composition and re-export API used to assemble kernel binaries (never implementation space or "headroom" to fill back up). Never leave new `Atomic*`, state-machine, subsystem, driver, or architecture code inside non-host-testable `crates/kernel/` modules to evade Loom, Kani, or Miri, and never line-golf helpers inside `crates/kernel/src/`; extract every reusable contract into a standalone `#![no_std]`/`#![forbid(unsafe_code)]` workspace crate under `crates/<domain>/<subsystem>/` so all five tools verify production code.
- **Explicit pass-count gate:** PR `## Verification` and independent verifier sign-offs must list executed pass counts for every applicable tool (`Verus`, `Loom`, `Kani`, `Miri`, `Lean 4`). Block `VERIFIED PASS` if any applicable tool is missing without an explicit `[followup-required: DAB-NNN]` waiver referencing a distinct open Linear ticket.

Also run `cargo fmt --all -- --check`, `cargo clippy --all-targets -- -D warnings`, `RUSTDOCFLAGS="-D warnings -D rustdoc::broken_intra_doc_links" cargo doc --no-deps`, TCB audit, and proof ratchet scripts wherever present.

---

## 5. Standing OS Repository Rules

- **Safe boot default:** Keep `cyrene.boot.usePhiLia093 = false` as the safe default until explicit bare-metal cutover.
- **`crates/kernel/` Pure Public-Facing Binary-Composition Facade Rule:** `crates/kernel/` is strictly the public-facing composition and re-export API used to assemble the kernel binaries (`x86_64`, `aarch64`, `riscv64`), never "headroom" to fill back up. All reusable subsystem, driver, and architecture code belongs in standalone `#![no_std]` workspace crates under `crates/<domain>/<subsystem>/` with their tests and 5-tool proofs; `crates/kernel/` only imports, composes, and re-exports them, shrinking monotonically over time. Security reviewers and verifiers reject PRs that treat `crates/kernel/src/` as implementation space or headroom.
- **Crates.io READMEs (`DAB-740`):** Every publishable crate (`publish != false`) requires a crisp, accurate, zero-em-dash `README.md` and `readme = "README.md"` in its `Cargo.toml`.
- **Clean Naming (`DAB-741`):** Zero stale legacy project names in docs, comments, code, or book chapters (preserve explicit upstream license/origin attribution only).
- **Proof manifest drop-ins:** Register new formal obligations in `formal/proof-manifest.d/*.toml` rather than editing shared `formal/proof-manifest.toml` concurrently.
- **Book & Papers Sync (`DAB-586`):** Update the relevant chapter under `docs/book/src/` in `elysian-realm` (and run `mdbook build docs/book`) whenever a wave lands a major user-visible subsystem or architectural change.
- **License:** Clean-room `MIT OR Apache-2.0` unless an upstream crate explicitly preserves a compatible license.
- **Performance Security Gate:** Pair every OS optimization PR with the **Security-Invariant Preservation Gate for Performance Work** in `elysia-perf-profiling/SKILL.md` (Section 3) and differential benchmarks.
- **Release Discipline:** Cut GitHub Releases via `elysian-release-guard` and OIDC Trusted Publishing (`elysian-semver-release`); never run manual `cargo publish`.
- **Linear Project:** Team `DabneyMoe` (`DAB-NNN`, project `P-DAB-15`), GitHub Project V2 `#1`.
