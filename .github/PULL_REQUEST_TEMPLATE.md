## Summary & Architecture Rationale

<!-- Describe what this PR changes, why this design was chosen, and any trade-offs or invariants preserved. -->

- **Linear Issue(s):** `TYL-` <!-- e.g. TYL-139, TYL-140, TYL-142, TYL-143 -->
- **Project:** Curie (`P-TYL-15`)

## Layered CI & Test Matrix

Check every tier actually executed (leave unexecuted tiers unchecked and explain why):

- [ ] **Tier 0 — Static / Syntax / Unit (< 2 min)**
  - [ ] Nix syntax check (`nix-instantiate --parse`) / `cargo fmt --check` / `cargo clippy`
  - [ ] Offline unit tests (`unittest` / `cargo test`)
  - [ ] SkillSpector static agent-instruction scan (`.github/skillspector/skillscan.sh`)
- [ ] **Tier 1 — Fast MicroVM / Firmware Boot (< 30 s)**
  - [ ] Firecracker x86_64 kernel microVM smoke test (`curie-firecracker`, serial sentinel verified)
  - [ ] Headless QEMU + OVMF (Secure Boot) + `swtpm` positive & negative tamper tests (if bootloader/UEFI touched)
- [ ] **Tier 2 — Heavy Integration / Full NixOS VM (opt-in / gated)**
  - [ ] `nix eval` toplevel drvPath & storage assertions (`tests/cyrene-storage.py`)
  - [ ] Full NixOS QEMU boot / KDE login VM (when host modules or overlays changed)

## Evidence & Verification Commands

```text
# Paste exact commands run and observed exit codes / boot timings / key log lines.
```

## Safety & Hygiene Checklist

- [ ] Clean feature branch / worktree with zero accidental edits to unrelated host configs or uncommitted local work.
- [ ] Zero secrets, private keys, or host `/var/lib/sbctl` / bare-metal bootloader material touched or committed.
- [ ] Destructive/storage scripts enforce fail-closed boundaries and were verified with `--dry-run` and unit tests.
- [ ] Documentation updated alongside code/config changes.
