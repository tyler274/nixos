---
name: elysian-cli-mcp-architecture
description: Shared Layer 1 pure-Rust architecture for building library cores with #![forbid(unsafe_code)], thin declarative clap 4.6 derive CLIs, and thin stdio JSON-RPC 2.0 MCP servers sharing identical serde DTOs, offline-by-default errors, and mandatory framing tests.
---

# Pure-Rust Library, CLI & MCP Architecture (Layer 1)

Standard architecture for every CLI tool and Model Context Protocol (MCP) server across both OS and game-development workspaces. Build one verified Rust library core and expose two ultra-thin adapters over identical `serde` data transfer objects (DTOs).

---

## 1. Three-Crate / Three-Layer Shape

```text
<tool>-core   (pure Rust library, #![forbid(unsafe_code)], wasm32-clean where applicable)
   ├── <tool>-cli   (thin declarative clap 4.6 derive binary; --json output)
   └── <tool>-mcp   (thin stdio JSON-RPC 2.0 MCP server; tools/list + tools/call)
```

Keep domain logic, validation, sorting, redaction, and error definitions strictly inside `<tool>-core`. Adapters only parse transport inputs, invoke core functions, and serialize identical DTOs.

- **Headless boundary:** Neither `<tool>-core`, `<tool>-cli`, nor `<tool>-mcp` may pull in GUI toolkits, windowing layers, GPU drivers, or platform-specific runtime wrappers unless strictly gated behind an optional adapter crate.
- **`#![forbid(unsafe_code)]`:** Enable at the crate root for core, CLI, and MCP crates.
- **`wasm32`-clean core:** Where the domain core can run without filesystem or process APIs, keep it compiling cleanly for `wasm32-unknown-unknown` by isolating I/O behind explicit traits or feature flags.

---

## 2. Shared Serde DTOs & Typed Domain Contracts

- Define request structs, response structs, pagination envelopes, and summary enums **once** in `<tool>-core` with `#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]`.
- Reject unknown fields where strict schema parity matters (`#[serde(deny_unknown_fields)]`).
- Replace raw strings and sentinel integers with **typed enums and newtypes** (for example, `AssetId`, `BookSlug`, `OutputFormat`, `NonZeroUsize`).
- Preserve deterministic output ordering (sort maps/sets by stable keys) so repeated CLI and MCP calls produce byte-identical JSON.

---

## 3. Declarative `clap 4.6` Derive CLI Rules

- **Zero hand-rolled argument parsing:** Never manually iterate `std::env::args()` or split `--flag=value` strings. Use `clap 4.6` derive (`#[derive(Parser)]`, `#[derive(Subcommand)]`, `#[derive(Args)]`, `#[derive(ValueEnum)]`).
- **Machine-readable output:** Provide a consistent `--json` flag emitting the exact shared DTO JSON to `stdout`. Send human diagnostics, progress, and errors exclusively to `stderr`.
- **Dry-run support:** Every mutating subcommand must expose `--dry-run` returning the exact planned delta DTO without modifying files, state, or external services.
- **Explicit error causes:** Define structured errors with `thiserror::Error` preserving `#[source]` / `#[from]` error chains. Never flatten errors with `.to_string()` or swallow causes with bare `anyhow!`.
- **Stable exit codes:** Return `0` on success, non-zero on failure, and distinct codes where CI distinguishes drift vs invalid usage vs missing local input.

---

## 4. Thin Stdio JSON-RPC 2.0 MCP Server Rules

- **Transport discipline:** Read newline-delimited JSON-RPC 2.0 requests from `stdin` and write responses strictly to `stdout`. Log diagnostics only to `stderr` so framing is never corrupted.
- **Idempotent schemas:**
  - `tools/list` returns deterministic tool metadata with stable names, descriptions, and JSON Schemas derived directly from the shared request DTOs (for example via `schemars`).
  - `tools/call` deserializes arguments into the exact same request DTO used by the CLI, executes `<tool>-core`, and serializes the exact same response DTO.
- **Bounded outputs:** Cap returned payload byte length, line counts, and result-list lengths (`limit` / `offset` with explicit hard maxima and `truncated: bool` metadata) so no tool call can exhaust agent context windows or host RAM.
- **Safe read vs write separation:** Mark read-only tools explicitly; support dry-run preview arguments on mutating tools; validate and canonicalize all paths against an allowlisted workspace root before touching disk.
- **Fail-closed JSON-RPC errors:** Return proper JSON-RPC error codes (`-32700` parse error, `-32600` invalid request, `-32601` unknown method/tool, `-32602` invalid params) and never crash the server loop on malformed input.

---

## 5. Offline-By-Default Fail-Fast Contract

- Core libraries, CLIs, and MCP servers operate **offline by default**.
- Never perform implicit network fetches, mirror downloads, or silent HTTP fallbacks during normal queries, builds, or checks.
- When a required local mirror, index, manifest, or fixture is missing, **fail fast** with a structured `thiserror` variant naming the exact missing environment variable, key, or path and the explicit operator command required to populate it.

---

## 6. Mandatory Test Checklist

Every CLI + MCP crate pair must ship tests covering all four areas offline:

1. **CLI grammar assertion:** Call `Cli::command().debug_assert()` (via `clap::CommandFactory`) to catch duplicate short flags, invalid defaults, and broken subcommand definitions.
2. **Flag round-trips:** Test `Cli::try_parse_from(...)` across every subcommand, enum variant, `--json`, and `--dry-run` flag, verifying mapped request DTO equality.
3. **MCP stdio framing:** Feed raw JSON-RPC 2.0 sequences (`initialize`, `tools/list`, `tools/call`, malformed JSON, unknown tool, oversized limit clamping) over an in-memory `BufRead` / `Write` pipe and assert valid single-line JSON-RPC responses with zero leaked stdout noise.
4. **Missing-mirror / offline error assertions:** Execute core, CLI, and MCP calls against an empty temporary directory and verify fail-closed typed errors preserve source context and name the missing key/path without attempting network access.

---

## 7. Quick Sign-Off

- [ ] `#![forbid(unsafe_code)]` enabled across core, CLI, and MCP crates; core stays headless (and `wasm32`-clean where applicable).
- [ ] Single shared `serde` DTO layer powers both `clap 4.6` derive CLI and stdio JSON-RPC 2.0 MCP server.
- [ ] Zero hand-rolled arg parsing; typed enums/newtypes; `thiserror` cause chains preserved.
- [ ] `--json`, `--dry-run`, bounded outputs, and offline-by-default fail-fast errors implemented.
- [ ] `CommandFactory::debug_assert()`, flag round-trips, MCP stdio framing, and missing-mirror tests pass.
