---
name: elysian-swarm-driver
description: Multi-repo swarm orchestration playbook for the ElyOS (Elysian-Realm) stack covering all 5 standalone repos and downstream nixos, Linear DAB-NNN traceability, the 4-tool formal verification gate (Verus, Loom, Kani, Lean 4), Miri leak-free checks, and strict signing/hygiene rules.
---

# Elysian-Realm (ElyOS) Swarm Driver

Playbook for coordinating parallel agent swarms across the **ElyOS (Elysian-Realm Operating System)** stack without duplicating PRs, dropping follow-ups, or regressing formal invariants.

## 1. Stack Repository Inventory

| Repository | Default Branch | Role |
| --- | --- | --- |
| `tyler274/elysian-realm` | `main` | Umbrella OS stack CLI, NixOS modules/packages, Book (`docs/book`), unified formal toolchain (`?dir=nix/formal-toolchain`), `elynix`, `elysian-cuda-vk`, `elysian-ai-copilot`, `elysian-proof-referee` |
| `tyler274/Elysia` | `master` | Pure-Rust kernel virtual workspace (`crates/kernel`, `crates/fs/*`, `crates/net/*`, `crates/drivers/*`, `crates/zfs/elysia-zfs`, `formal/{verus,lean}`) |
| `tyler274/PhiLia093` | `main` | `#![no_std]` UEFI bootloader (`x86_64-unknown-uefi`, `aarch64-unknown-uefi`), BLS/UKI/Secure Boot/TPM2, `memtest`, `formal/{verus,lean}` |
| `tyler274/ElyLD` | `main` | Parallel linker derived from Wild (`elyld`, `libelyld`, `elyld-hardening`, differential linker bench) |
| `tyler274/ElyMalloc` | `main3` | Hardened `MI_SECURE` allocator (`elymalloc-core`, `elymalloc-c`, `vma-core`, `vma-c`) |
| `tyler274/nixos` | `main` | Thin downstream host configuration (`cyrene.boot.usePhiLia093 = false` default) |

Always clone fresh ephemeral workspaces under `/tmp/...` over **HTTPS** (`https://github.com/tyler274/<repo>.git`). Never modify protected host working copies under the user's code directory.

## 2. Tracking, Signing & PR Governance

- **Linear**: Team `DabneyMoe` (`DAB-NNN`, project `P-DAB-15`), GitHub Project V2 `#1`. Every branch and PR maps to a real `DAB-NNN` ticket before coding begins.
- **Branches & Titles**: Lowercase `dab-<nnn>-<slug>` branch names; `[DAB-<nnn>] <type>(<scope>): <subject>` PR titles.
- **Signatures & DCO**: Every commit must be SSH-signed with the Bitwarden ED25519 key (`git verify-commit HEAD` -> `Good "git" signature`) and carry DCO 1.1 `Signed-off-by: Tyler Port <4147075+tyler274@users.noreply.github.com>`.
- **Zero AI attribution**: Never add `Co-Authored-By:` AI trailers or "Generated with" lines in commits, code, or PR descriptions.
- **6 Canonical PR Sections**: `## Traceability`, `## Summary`, `## Verification`, `## Unverified`, `## Impact`, `## Safety` (plus unchecked `## Author readiness` checkbox for the human owner).
- **Closing Gate (`linear-pr-traceability` Section 6 - No Orphaned Follow-Ups)**: Before marking any `DAB-NNN` ticket `Done`, every gap listed under `## Unverified` must be owned by a distinct **open** Linear ticket `DAB-MMM != DAB-NNN` (no self-referential `[followup-required: DAB-NNN]` tags on closing PRs).

## 3. Mandatory 4-Tool Formal Verification & Concurrency Gate

Follow the `elysia-formal-concurrency` playbook whenever touching concurrency, lock-free state machines, unbounded invariants, parsers, or mathematical specifications:

1. **Verus** (unbounded `forall N` inductive invariants): `formal/verus/*.rs`, `snake_case` module names, zero `assume`/`admit`/`unsafe`. Run `./scripts/run-verus.sh` (or `./hack/run-verus.sh` in `PhiLia093`).
2. **Loom DPOR** (required on any new/modified `Atomic*`, `Ordering::*`, lock-free queue/ring, IRQ-to-waker bridge, or concurrent refcount): `RUSTFLAGS="--cfg loom" LOOM_MAX_PREEMPTIONS=2 cargo test --release --target x86_64-unknown-linux-gnu -p <crate> --lib loom_tests`.
3. **Kani** (bounded bit-exact Rust model checking): `--solver cadical`, **zero `kani::assume`** in harnesses.
4. **Miri** (strict-provenance Tree Borrows **with leak detection enabled**): `MIRIFLAGS="-Zmiri-tree-borrows -Zmiri-strict-provenance" cargo +nightly miri test` (do not pass `-Zmiri-ignore-leaks`).
5. **Lean 4 `4.35.0` + `lean4export` NDJSON `3.1.0`**: Consume the unified flake `github:tyler274/elysian-realm?dir=nix/formal-toolchain` (zero `pkgs.elan`). Core Lean 4 only (no Mathlib, no `sorry`/`admit`/`axiom`/`unsafe`/`implemented_by`/`extern`; allowed axioms: `Classical.choice`, `Quot.sound`, `propext`). Never invoke `leanexport --version` (it blocks on stdin).

Also run `cargo fmt --all -- --check`, `cargo clippy --all-targets -- -D warnings`, `RUSTDOCFLAGS="-D warnings -D rustdoc::broken_intra_doc_links" cargo doc --no-deps`, TCB audit, and proof ratchet scripts wherever present.

## 4. Standing Repository Rules

- **Crates.io READMEs (`DAB-740`)**: Every publishable crate (`publish != false`) requires a crisp, accurate, zero-em-dash `README.md` and `readme = "README.md"` in its `Cargo.toml`.
- **Clean Naming (`DAB-741`)**: Zero stale legacy project names in docs, comments, code, or book chapters (preserve explicit upstream license/origin attribution only).
- **Formatting**: Zero Unicode em dashes (`U+2014`) in new/modified READMEs, docs, PRs, and skill files.
- **License**: Clean-room `MIT OR Apache-2.0` unless an upstream crate explicitly preserves a compatible license.
- **Book & Papers Sync**: Update the relevant chapter under `docs/book/src/` in `elysian-realm` (and run `mdbook build docs/book`) whenever a wave lands a major user-visible subsystem or architectural change.
- **Protected Paths & Defaults**: Never touch protected host checkouts, `/boot`, `/efi`, `/var/lib/sbctl`, physical block devices/pools/NVRAM, or `hosts/cyrene/default.nix`. Keep `cyrene.boot.usePhiLia093 = false` as the safe default until explicit bare-metal cutover.
- **Model Stability**: Respect user-chosen worker models (do not unilaterally switch models unless quota/error recovery requires it) and never ping canceled workers.
- **Merge Gate**: Independent verifier `VERIFIED PASS` + 100% green CI required before `@shepherd` squash-merges.
- **Performance Security Gate**: Every performance PR must satisfy the **Security-Invariant Preservation Gate for Performance Work** in `elysia-perf-profiling/SKILL.md` (Section 3) before verifier sign-off or merge (guard equivalence, happens-before + Loom DPOR proof for concurrent fast paths, bounded cache/pool eviction and ABA safety, complete overwrite/zeroization on buffer reuse, and targeted purple-team fast-path testing).

## 5. Parallel Swarm Loop

### Mandatory Quad-Pillar Wave Composition Rule

Every wave going forward must include all four pillars before dispatch (no pillar may be omitted):

1. **Feature / Linear Backlog tracks:** Roadmap and implementation deliverables tied to real `DAB-NNN` Linear tickets.
2. **Dedicated Purple-Team Audit track:** Safe, non-destructive verification inside authorized local sandboxes covering both core security surfaces and newly introduced fast paths, backed by 4-tool non-regression proofs (Verus, Loom DPOR, Kani, Miri Tree Borrows; see `elysia-kernel-redteam`).
3. **Independent Performance Profiling & Optimization track:** Real measured before/after benchmarks on representative workloads (with hardware vs virtualized context stated explicitly), strictly gated by the **Security-Invariant Preservation Gate for Performance Work** (`elysia-perf-profiling/SKILL.md`, Section 3) and 4-tool formal proofs.
4. **Dedicated Docs, Benchmarks, READMEs & Book Sync track (`DAB-586`):** Keep `docs/book/` chapters, `metrics-snapshot.md`, appendices, `README.md`, `ROADMAP.md`, and published benchmark tables current on every wave so documentation and published metrics never drift (run `mdbook build docs/book` when book sources change).

### Execution Cycle

1. **Discover** open PRs, default branch SHAs, active `/tmp/` clones, and Linear milestones before assigning work.
2. **Partition** all four pillars into tracks with strictly disjoint file scopes (avoid concurrent edits to root `Cargo.{toml,lock}`, `flake.{nix,lock}`, `SUMMARY.md`, and `scripts/tcb-unsafe-audit.sh` unless sequenced).
3. **Verify** every PR across all four pillars through an independent verifier agent who re-runs checks on the exact PR `HEAD`.
4. **Land** via `@shepherd` once verified and all CI checks pass, clean up ephemeral `/tmp/` workspaces, and transition Linear tickets only after the Section 6 closing gate passes.
