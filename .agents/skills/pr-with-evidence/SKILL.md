---
name: pr-with-evidence
description: Prepares focused pull requests with Linear traceability and commit-specific proof. Use before opening, updating, reviewing or merging a PR.
---

# Review and publish one change

- Read the target repository's instructions, local skills and PR template. Keep their required sections, checks and stricter rules. Inspect the base, all commits, complete diff and worktree. Separate unrelated changes. State any stack dependency.
- **Single Source of Truth (`tyler274/agent-skills`):** Never edit `.agents/skills/*` directly in a consumer repository. Land skill changes in `https://github.com/tyler274/agent-skills` first, then update consumers solely via `sync.py` so `.agents/agent-skills.lock` stays pinned to the merged 40-char upstream SHA and drift CI stays green.
- Verify the authenticated account, remote owner, push URL and base. In tyler274 projects, write only to tyler274 repositories. Check for an existing PR on the head branch. Never push directly to a protected branch.
- Reference the focused issue with `Refs` and its link. Explain the observable result, design tradeoffs, impact and recovery steps. Do not include credentials, private records or local profiles.
- Include `## Proof of Functionality` with the full head SHA, exact checks and observed results. Exercise the changed behavior and a failure case where applicable. Identify skipped checks, CI still pending and remaining risks. Repeat proof after head changes.
- For concurrency, driver/IRQ-waker, network, storage, syscall, parser, or security changes, include executed pass counts in `## Verification` (and verifier sign-offs) for every applicable formal verification tool (**Verus, Loom, Kani, Miri, Lean 4**; Verus strictly as `N verified (0 errors)`, zero `kani::assume`, Miri leak detection ON). Do not leave new `Atomic*` or state-machine code solely in non-host-testable `crates/kernel/` modules to evade Loom, Kani, or Miri. Block `VERIFIED PASS` and merge on any missing applicable tool unless explicitly waived in `## Unverified` with `[followup-required: DAB-NNN]` pointing to a distinct open Linear ticket.
- Publish only when authorized. Read back the PR URL, base and head SHA. Update the Linear issue using `linear-delivery`. Preserve reviewer notes on updates.
- Merge only with separate authorization. Recheck the tested head, required CI, review decisions and unresolved threads. Do not bypass protections. Verify the resulting merge commit before reporting completion.
