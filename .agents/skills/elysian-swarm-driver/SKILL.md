---
name: elysian-swarm-driver
description: Stack-agnostic multi-agent swarm orchestration playbook covering Quad-Pillar waves, Turn-0 discovery, RAM/Nix build guards, Rust-first tooling, zero missing-tool skips, CI fast-lane batching, Cargo.lock union merges, author-vs-auditor separation, DCO/SSH signing, and No-Orphaned-Follow-Ups closing gates.
---

# Universal Multi-Agent Swarm Driver (Layer 1)

Stack-agnostic playbook for coordinating parallel agent swarms across large multi-crate or multi-repository engineering programs without duplicating PRs, dropping follow-ups, thrashing host RAM, or regressing security and verification invariants.

Pair this Layer 1 core with the matching domain overlay skill(s):

- **OS Development (Layer 2):** `elyos-stack-driver`
- **Game Development (Layer 3):** `ef-asset-pipeline-cleanroom`, `ef-bevy-ux-and-visual-qa`, `ef-mtg-rules-and-purple-team`
- **Shared CLI / MCP Tooling (Layer 1):** `elysian-cli-mcp-architecture`

---

## 1. Single Source of Truth (`tyler274/agent-skills`)

All `.agents/skills/*` files across consumer repositories are vendored from
**`https://github.com/tyler274/agent-skills`** and pinned in
`.agents/agent-skills.lock`.

- **Never edit `.agents/skills/*` directly inside a consumer repository**
  (`nixos`, `Elysia`, `elysian-realm`, `PhiLia093`, `ElyLD`, `ElyMalloc`).
- Land every skill edit in `tyler274/agent-skills` first, then fan out the
  merged 40-char commit SHA across all consumers via `sync.py` (enforced in CI
  by `.github/workflows/agent-skills-drift.yml` / `skills-drift.yml`).

---

## 2. Turn-0 Dynamic Discovery

Never rely on stale chat summaries or remembered branch heads. Before assigning wave tracks, inspect live workspace and CI state in parallel:

```sh
git worktree list
gh pr list --state open --limit 50
free -h
```

Also query active Linear milestones / project tickets, default branch SHAs, and existing build caches. Confirm each target branch maps to an active ticket (`DAB-NNN`) before dispatching execution lanes.

---

## 3. Parallelism, Model Stability & Quota Discipline

- **Parallel lane floor:** Maintain **4 to 6 concurrent lanes** when independent disjoint scopes exist so throughput stays high without stalling on serial bottlenecks.
- **Reusable idle subagents:** Reuse idle `@verifier`, `@purple-team`, `@perf`, and `browser` / QA subagents across waves rather than spawning duplicate cold sessions with redundant context cost.
- **Model stability:** Respect user-chosen worker models. Do not unilaterally switch a worker's model unless quota exhaustion, capacity errors, or an explicit user request requires it.
- **Strict model-quota adherence:** Honor assigned tier boundaries and never ping canceled or retired workers.
- **Disjoint file scopes:** Partition every lane onto strictly non-overlapping files and drop-in manifests before dispatch. Avoid concurrent edits to root `Cargo.toml`, `Cargo.lock`, `flake.nix`, `flake.lock`, or shared registries unless sequenced through a dedicated integration lane.

---

## 4. Host RAM, Nix Store & Build Guards

Heavy Rust/WASM/Nix fan-out can OOM workstations rapidly if left unguarded:

- **Parallel job cap:** Export `CARGO_BUILD_JOBS=2` and pass `-j 2` on heavy workspace builds or procedural-macro compiles.
- **Compile lane cap:** Keep at most **2 concurrent heavy compile lanes** running simultaneously on a single host; schedule docs, design, review, and targeted unit-test lanes alongside them.
- **Instant `/nix/store` lookups:** Never run `find /nix/store` (it stalls scanning millions of paths). Use instant bash `nullglob` globs over `/nix/store/*<pattern>*` or direct flake outputs (`nix eval --raw`) instead.
- **Shared target hygiene:** Route ephemeral worktrees, temporary files (`TMPDIR`), and `CARGO_TARGET_DIR` to dedicated scratch storage rather than filling root tmpfs, and clean finished ephemeral directories after landing.

### Rust-First Tooling & Zero Missing-Tool Skips

- **Rust-First Tooling & Scripts:** All new CI guards, ratchets, build/verification helpers, and repository tooling **MUST** be written in pure-safe Rust (`#![forbid(unsafe_code)]`, e.g. `elysia-xtask` / workspace tooling crates) rather than new Bash, Python, or `awk` scripts. Port legacy scripts incrementally into Rust `xtask` subcommands, keeping thin compatibility shims only until CI callers migrate.
- **Zero Missing-Tool Skips:** Never skip `lean`, `verus`, `jq`, or `proof-ratchet` because of a bare subshell `PATH`. Use the installed `elysian-dev-env` formal toolchain (`lean4`, `jq`, `jaq`, `z3`) or invoke `nix develop` / `nix shell` before treating any verification tool as unavailable.

---

## 5. Scoped Fast-Lane CI, `Cargo.lock` Merges & Dirty Checkout Hygiene

- **Scoped fast-lane CI splitting:** Split PR CI into a fast scoped lane (changed crates/packages only: `fmt`, `clippy -D warnings`, targeted unit tests) and full/nightly lanes for exhaustive builds, proofs, or cross-targets.
- **Zero-external-`Cargo.lock`-churn batching:** Group unrelated dependency bumps separately from feature PRs. Avoid touching external crate versions inside feature branches so parallel PRs stay cleanly rebaseable.
- **Deterministic `Cargo.lock` union-merge pattern:** When two parallel workspace PRs collide solely on `Cargo.lock`:
  1. Resolve with `git checkout --ours Cargo.lock`.
  2. Insert new local/workspace `[[package]]` stanzas in strict alphabetical order by `name` (then `version`).
  3. Re-normalize offline with `cargo metadata --offline --format-version 1 > /dev/null` and verify `git diff Cargo.lock` contains only expected stanzas.
- **Temp-branch cherry-pick over dirty checkouts:** Never run `git stash` or destructively reset a user's dirty working copy. Create a clean temporary worktree or detached branch from target `main`, cherry-pick the exact commit(s), verify locally, and push/submit from the clean checkout.
- **Pre-push local PR-traceability & clean-room scans:** Before pushing any branch, run local PR-traceability, DCO, zero-em-dash, zero-AI-attribution, and clean-room secret/path checks. Remember that stale `on: pull_request` workflow reruns execute the old workflow YAML from the merge ref; push a fresh commit (or rebase) after editing workflow files instead of clicking "Re-run jobs" blindly.

---

## 6. Tracking, Signing & PR Governance

- **Linear & GitHub Traceability:** Every branch and PR maps to a real `DAB-NNN` ticket before coding begins (`dab-<nnn>-<slug>` branch names; `[DAB-<nnn>] <type>(<scope>): <subject>` PR titles).
- **Conventional Commits:** Use `feat(scope): ...`, `fix(scope): ...`, `perf(scope): ...`, `docs(scope): ...`, `refactor(scope): ...`, `test(scope): ...`, `ci(scope): ...`.
- **Signatures & DCO 1.1:** Sign commits with SSH (`git commit -S -s` when SSH signing agent is configured; always `git commit -s`) carrying a valid DCO 1.1 `Signed-off-by: Name <email>` trailer.
- **Zero AI attribution:** Never include `Co-Authored-By:` AI trailers or "Generated by" / "Generated with" lines in commits, code, docs, or PR bodies.
- **Zero Unicode em dashes:** Use ASCII `--` or `-` (never `U+2014`) across new/modified skills, READMEs, docs, PRs, and commit messages.
- **6 Canonical PR Sections:** `## Summary`, `## Traceability`, `## Verification`, `## Unverified`, `## Impact`, `## Safety` (plus unchecked `## Author readiness` checkbox for the human owner).
- **No-Orphaned-Follow-Ups Closing Gate (`linear-pr-traceability` Section 6):** Before marking any `DAB-NNN` ticket `Done`, every item under `## Unverified` across its merged PRs must be owned by a distinct **open** Linear ticket `DAB-MMM != DAB-NNN`. Self-referential `[followup-required: DAB-NNN]` tags on closing PRs are banned.

---

## 7. Mandatory Quad-Pillar Wave Composition Rule

Every wave must include all four pillars before dispatch (no pillar may be omitted):

1. **Feature / Linear Backlog tracks:** Planned implementation deliverables tied to real `DAB-NNN` tickets.
2. **Dedicated Purple-Team Audit track:** Safe, non-destructive adversarial verification inside authorized local sandboxes covering core trust boundaries, wire/input parsing, and newly introduced fast paths, backed by formal non-regression proofs.
3. **Independent Performance Profiling & Optimization track:** Measured before/after baselines on representative workloads (with hardware vs virtualized/emulated execution class stated explicitly), gated by the **Security-Invariant Preservation Gate**.
4. **Dedicated Docs, Benchmarks, READMEs & Reference Sync track:** Keep READMEs, architecture docs, reference guides, roadmaps, and published metric tables synchronized on every wave so documentation never drifts from shipped code.

---

## 8. Author-vs-Auditor Separation of Duties

Never allow the author of a PR to act as its sole security, performance, or formal-proof auditor:

- **Independent Purple-Team agent:** Audits core subsystems and pre-merge PR sweeps (negative inputs, boundary values, concurrency races, redaction/injection vectors) in disjoint test files or audit reports.
- **Independent Perf agent:** Measures before/after baselines on representative workloads and enforces the Security-Invariant Preservation Gate (optimization authors never self-grade their own gains).
- **Independent Verifier agent:** Re-runs tests, linters, clean-room checks, and formal gates on the exact PR `HEAD` before merge. For repositories using the 5-tool formal gate (`Verus`, `Loom`, `Kani`, `Miri`, `Lean 4`; see `elysia-formal-concurrency` and `elyos-stack-driver`), require executed pass counts for every applicable tool (Verus strictly as `N verified (0 errors)`, zero `kani::assume`, Miri leak detection ON) and block `VERIFIED PASS` if any applicable tool is missing without an explicit `[followup-required: DAB-NNN]` waiver referencing a distinct open Linear ticket. Never leave new `Atomic*` or state-machine code solely inside non-host-testable `crates/kernel/` modules to evade Loom, Kani, or Miri.
- **Wave-end Release discipline:** Cut releases through automated release workflows and OIDC Trusted Publishing where configured; never run manual ad-hoc publishes from agent shells.

---

## 9. Security-Invariant Preservation Gate for Performance Work

Every performance PR must include an explicit **Security-Invariant Preservation Audit** verified on the exact PR `HEAD`. Missing or unverified items block merge:

- [ ] **(a) Check, bounds, and zeroization equivalence:** Zero skipped, reordered, or weakened bounds checks, overflow guards, authorization checks, canaries, or zeroization paths.
- [ ] **(b) Memory-ordering and concurrency proof:** Every added or modified atomic operation on a concurrent fast path has an explicit happens-before argument and exhaustive interleaving verification (e.g., Loom DPOR) so readers never observe torn or stale state.
- [ ] **(c) Bounded caches and handle pools:** Every new cache or pool enforces bounded capacity, eviction/growth caps, invalidation on free/destroy, and generation/ABA safety.
- [ ] **(d) Complete overwrite or zeroization on reuse:** Reused buffers and pooled slots are fully overwritten before exposure or explicitly zeroized on release/drop.
- [ ] **(e) Targeted adversarial testing:** Newly introduced fast paths, index/offset math, and allocation fallbacks pass negative-input tests authored independently of the optimization.

---

## 10. Universal Execution Loop

1. **Discover** live worktrees, open PRs, target SHAs, host RAM headroom, and Linear milestones (Section 2).
2. **Partition** all four Quad-Pillar tracks onto strictly disjoint file scopes respecting the 4-6 lane floor and `<= 2` heavy compile lane cap.
3. **Verify** every PR on its exact `HEAD` via independent verifier, purple-team, and perf agents; run local traceability and clean-room scans before push.
4. **Land & Close** once verified and CI is green, clean ephemeral worktrees/caches, and transition Linear tickets to `Done` only after the No-Orphaned-Follow-Ups closing gate passes.
