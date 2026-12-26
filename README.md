# nixos

Multi-host NixOS flake for Tyler's machines, licensed under the [MIT License](LICENSE). Home Manager is the primary configuration surface for anything user-facing; the NixOS modules stay small and only carry things that genuinely need root (boot, kernel, hardware, system services, SUID wrappers, system users).

## Layout

```
.
├── flake.nix                 inputs, overlays, mkHost, nixosConfigurations, macbook
├── flake.lock                pinned input revisions (committed)
├── overlays/                 package overrides; most are gated on the world rebuild
├── packages/                 local packages called from home modules and apps
│   ├── orca-ide/             Orca IDE AppImage, served by modules/home/orca.nix
│   └── linear-bottles/       Linear desktop via Bottles, served by modules/home/linear.nix
├── .agents/skills/           agent skill docs checked by CI frontmatter validation
├── docs/                     PhiLia093 switchover, live USB, bitwarden-halloy
├── modules/
│   ├── nixos/                system-level modules (root-only concerns)
│   │   ├── common.nix        nix settings + GC, locale, ElyMalloc, nix-ld, sshd,
│   │   │                     hardening, DNS-over-TLS, docker/lxc/waydroid, HM wiring
│   │   ├── desktop-common.nix Plasma 6 (SDDM/Wayland), pipewire, bluetooth, printing,
│   │   │                     firejail wrappers, steam, uinput, fonts, clamav
│   │   ├── hardening.nix     kernel hardening (imported by common.nix)
│   │   ├── dns-over-tls.nix  Quad9 + Cloudflare DoT when NetworkManager is on
│   │   ├── amd.nix           AMD microcode, kvm-amd, amd_pstate, power-profiles-daemon
│   │   ├── nvidia.nix        proprietary NVIDIA driver, CUDA, container toolkit
│   │   ├── cuda.nix          WSL CUDA + docker NVIDIA runtime (Windows-side driver)
│   │   ├── ollama.nix        Ollama CUDA service for local models
│   │   ├── ccache.nix        ccache wrapper; only applied during the world rebuild
│   │   ├── wild.nix          stdenv uses ElyLD; only applied during the world rebuild
│   │   ├── rustc-elymalloc.nix rustc + rustPlatform use ElyMalloc; world rebuild only
│   │   ├── zfs-home.nix      custom zfsHome option: per-user ZFS home datasets
│   │   ├── bitwarden.nix     firejail halloy.local for the Bitwarden CLI
│   │   ├── clamav.nix        ClamAV (imported by desktop-common.nix)
│   │   ├── steam-usb.nix     external USB SSD mounted as a Steam library
│   │   ├── xtool-studio/     xTool Studio under Wine (no Linux build)
│   │   ├── chitubox/         CHITUBOX under Wine (Linux builds were dropped)
│   │   ├── mold.nix          mold linker for the ccache package set (unused)
│   │   ├── kwin-git.nix      patched kdePackages.kwin (superseded, unused)
│   │   └── unifi.nix         UniFi Network controller (unused)
│   ├── lib/
│   │   └── bitwarden.nix     hardened bw helper + firejail fragments
│   └── home/                 Home Manager modules (per-user surface)
│       ├── common.nix        bash, git, ssh, direnv, starship, nixd/nixfmt, nrs/nrl/nfu
│       ├── desktop.nix       GUI apps, dev toolchain, wayland wrappers, mimeApps;
│       │                     pulls in bitwarden, halloy, linear, agent-desktop-tools
│       ├── plasma.nix        plasma-manager: look & feel, kwin, locker, panels, konsole
│       ├── agent-desktop-tools.nix KWin focus, uinput input, screenshots for agents
│       ├── hermes-agent.nix  Hermes Agent gateway + dashboard user services
│       ├── orca.nix          Orca agent server + Claude Code and Codex
│       ├── bitwarden.nix     Bitwarden desktop + CLI, SSH agent, Libera item
│       ├── halloy.nix        Halloy + Libera SASL via Bitwarden password_command
│       └── linear.nix        Linear desktop entry via packages/linear-bottles
├── hosts/
│   ├── cyrene/               Zen 5 + RTX 4090 workstation, ZFS root, homelab
│   │   ├── default.nix       full workstation config
│   │   ├── minimal.nix       bootstrap config (CyreneMinimal): install, then switch
│   │   ├── world-rebuild.nix gates the znver5 + ElyLD from-source rebuild
│   │   ├── coda-sandbox.nix  mole-sandbox + ungate values for this machine
│   │   ├── ccache.nix        persistent ccache on the agents pool
│   │   ├── scratch.nix       encrypted scratch + swap on the 990 PRO
│   │   ├── radios.nix        wired-only: Bluetooth and Wi-Fi disabled in the kernel
│   │   └── zfs/              rpool, newest ZFS-compatible kernel, lanzaboote
│   │       │                 (PhiLia093 opt-in), sanoid/syncoid, filesystems
│   ├── wsl/                  WSL2 dev box (hostname eula, Cursor IDE remote)
│   ├── laptop/               placeholder for a future portable machine
│   ├── macbook/              macOS: user nix.conf + Home Manager (mcp-nixos)
│   ├── phainon/              not wired into flake.nix (hostName is "Sulla")
│   └── sulla/                not wired in; only a malformed zfs.nix
└── tests/                    Cyrene VM harness (KDE login), PhiLia093 OVMF, storage checks
```

## Hosts

The flake exposes these `nixosConfigurations` (the attribute name is the deploy target):

- **Cyrene** (`./hosts/cyrene`): AMD Zen 5 (Ryzen 9 9950X3D) workstation with an NVIDIA RTX 4090, encrypted ZFS rpool, lanzaboote Secure Boot (PhiLia093 is wired but off), sanoid plus syncoid to rsync.net and a local-backup pool, Plasma 6, Ollama, Tailscale, and the mole agent sandbox. Two users exist: `luluco` (the configured one) and `phainon` (a second account whose ZFS home is already mounted). Glibc malloc is ElyMalloc (`environment.memoryAllocator.provider = "elymalloc"` in `modules/nixos/common.nix`).
- **CyreneMinimal** (`./hosts/cyrene/minimal.nix`): same hardware, stripped bootstrap: SSH, the encrypted rpool, and the ZFS home, without the desktop, the agents pool, or sanoid/syncoid. Install this first, boot in, then switch to `Cyrene`.
- **eula** (`./hosts/wsl`): NixOS-WSL on Windows. Carries the bash wrapper plus nix-ld and the `wsl.{wrapBinSh,extraBin}` block that Cursor IDE's remote server depends on, plus `cuda.nix` for GPU passthrough. No desktop, no system services beyond `common.nix`.
- **Laptop** (`./hosts/laptop`): placeholder. Imports the desktop stack but is gated behind a real `hardware-configuration.nix` before it can build. Replace `networking.hostName` and the hardware config after first install.

`hosts/phainon` and `hosts/sulla` exist but are **not** referenced in `flake.nix`, so they never build (see Known rough edges).

**macbook** (`./hosts/macbook`) is this Mac, not a NixOS host. `nix.conf` enables flakes for the user client. `home.nix` is a Home Manager configuration that installs `pkgs.mcp-nixos` and writes `~/.cursor/mcp.json` so Cursor starts that binary.

```bash
mkdir -p ~/.config/nix
ln -sfn ~/code/nixos/hosts/macbook/nix.conf ~/.config/nix/nix.conf
nix run home-manager -- switch --flake ~/code/nixos#macbook
```

## How a host is built

`mkHost` in [flake.nix](flake.nix) is what every `nixosConfigurations` entry goes through. It fixes the system to `x86_64-linux`, passes `inputs` as `specialArgs`, and stacks modules in this order:

1. An overlay module. Always on: `stable-pkgs`, the CUDA/CMake workaround, and the Bambu Studio, Snapmaker Orca, Cursor, Antigravity, T3 Code, and Freebuff version pins. Then ElyMalloc's overlay (with its `mold-unwrapped` override removed, so linking stays on stock mold) and `overlays/wild.nix`, which builds ElyLD from `github:tyler274/ElyLD` in a nested nixpkgs.
2. The core-package fix overlays (LLVM, znver5, nodejs, nix, starlark, rsync, elfutils), but only while `cyrene.worldRebuild.enable` is true. Each one changes a core derivation's hash, so leaving them on permanently would miss cache.nixos.org for most of the system.
3. `overlays/allocator-exclusions.nix` via `lib.mkAfter`, so it wraps the packages the other overlays produce. It hides `/etc/ld-nix.so.preload` for Chromium, Mozilla, and Electron, which ship their own allocators and crash under the system-wide ElyMalloc preload.
4. The Home Manager NixOS module, then the host path, then any extra modules (lanzaboote for the Cyrene configs, `nixos-wsl` for eula).

`modules/nixos/common.nix` wires Home Manager up for every host: `useGlobalPkgs`, `useUserPackages`, and plasma-manager as a shared module. Each host's `home-manager.users.luluco` then picks which `modules/home/*` files that user gets. Desktop machines import `common.nix`, `desktop.nix`, and `plasma.nix`; eula imports `common.nix` only. Cyrene adds `hermes-agent.nix` and `orca.nix` on top.

## The world rebuild

Cyrene normally installs from the binary cache. [hosts/cyrene/world-rebuild.nix](hosts/cyrene/world-rebuild.nix) is the switch for building everything from source instead, and it is **off** (`cyrene.worldRebuild.enable = false`). Turning it on does three things at once:

- sets `nixpkgs.hostPlatform` to `gcc.arch = "znver5"` (Ryzen 9 9950X3D), so the result only boots on Zen 5;
- drops every substituter except cache.nixos.org, which still serves the arch-independent fixed-output sources;
- applies `modules/nixos/wild.nix` (every 64-bit package links with ElyLD), `modules/nixos/rustc-elymalloc.nix` (rustc and Nix-built Rust programs embed ElyMalloc instead of jemalloc), and `modules/nixos/ccache.nix`, with the persistent cache on the agents pool from [hosts/cyrene/ccache.nix](hosts/cyrene/ccache.nix).

`hosts/cyrene/rebuild-world.sh` drives the multi-hour build. Because the znver5 and ElyLD pieces change derivation hashes, nothing built this way is reusable from cache.nixos.org.

## Deploy

From the repo root on each machine (or via the `nrs` / `nrl` aliases that Home Manager installs):

```bash
sudo nixos-rebuild switch --flake ~/code/nixos#Cyrene
sudo nixos-rebuild switch --flake ~/code/nixos#eula
sudo nixos-rebuild switch --flake ~/code/nixos#Laptop
```

The `nrs` alias resolves the host automatically from the hostname:

```bash
nrs   # = sudo nixos-rebuild switch --flake ~/code/nixos#$(hostname)
```

(`nrl` is the same without the `#host` suffix, and `nfu` runs `nix flake update`.)

For Cyrene, prefer evaluating as yourself. `mole-sandbox` is fetched over SSH from Gitea with your key, and root has no credential for it:

```bash
nixos-rebuild switch --flake ~/code/nixos#$(hostname) --sudo
```

That evaluates and fetches as you, then uses sudo only to activate.

## Agent sandbox on Cyrene

Cyrene runs the mole agent sandbox: the container where coding agents work. The module and the `mole-sandbox` binary live in dabney-moe's `crates/workspace-tools/sandbox` flake (`git+https://gitea.com/tyler274/dabney-moe.git`), consumed here as the input `mole-sandbox`. [hosts/cyrene/coda-sandbox.nix](hosts/cyrene/coda-sandbox.nix) holds only this machine's values: the `agents-pool.service` unit the sandbox requires ([hosts/cyrene/zfs/agents.nix](hosts/cyrene/zfs/agents.nix) imports the pool after boot, so a missing disk or key fails only the pool and the container), paths under `/agents/coda`, addresses, memory limits, the SSH key, and the model proxy.

The sandbox and the proxy only start once the agents pool exists (`agentsPoolCreated` in [hosts/cyrene/zfs/lib.nix](hosts/cyrene/zfs/lib.nix), currently `true`). The proxy is [ungate](https://github.com/tyler274/ungate) (`github:tyler274/ungate`), which keeps the Claude and ChatGPT sign-ins for both the sandbox and Cursor; it runs as a user service bound to `luluco`. Swarm workers on local models reach Ollama at `http://10.233.1.1:11434`.

Sandbox CI is switched off (`services.mole-sandbox.ci.enable = false`): no controller polls GitHub and no self-hosted runner registers, so no workflow can start a job on this machine. The agent container is unaffected. Elysian OS sandbox runners and domain oracles live in [`tyler274/elysian-realm`](https://github.com/tyler274/elysian-realm).

`nix flake update mole-sandbox` picks up a new revision of the module.

## Boot

[hosts/cyrene/zfs/boot.nix](hosts/cyrene/zfs/boot.nix) picks the newest `linux_*` kernel package whose ZFS module is not marked broken, so the kernel moves as nixpkgs adds and drops kernels. Secure Boot stays on lanzaboote. PhiLia093 (`cyrene.boot.usePhiLia093` in [hosts/cyrene/zfs/philia093.nix](hosts/cyrene/zfs/philia093.nix); legacy alias `cyrene.boot.useSprout`) is imported and defaults to off; the switchover runbook is [docs/cyrene-philia093-switchover.md](docs/cyrene-philia093-switchover.md). `boot.zfs.forceImportRoot` stays on so a hostid mismatch never stops boot. The local-backup pool is not imported while its disk is detached (`localBackupAttached = false` in [hosts/cyrene/zfs/lib.nix](hosts/cyrene/zfs/lib.nix)).

## Update inputs

```bash
nix flake update --flake ~/code/nixos
```

The lockfile is committed. Inputs:

| Input | Tracks | Used for |
| --- | --- | --- |
| `nixpkgs` | `nixos-unstable` | the primary package tree |
| `nixpkgs-stable` | `nixos-26.05` | exposed to packages as `stable-pkgs` |
| `nixos-wsl` | `main` | the eula module |
| `home-manager` | `master` | user configuration |
| `lanzaboote` | default branch | Secure Boot UKIs on Cyrene (current bootloader) |
| `philia093` | `tyler274/PhiLia093` | opt-in UEFI bootloader (derived from Edera Sprout); `cyrene.boot.usePhiLia093` defaults to false |
| `aagl` | `ezKEa/aagl-gtk-on-nix` | anime game launchers on Cyrene |
| `plasma-manager` | `nix-community/plasma-manager` | declarative Plasma, shared with every host |
| `mini-diarium` | `tyler274/mini-diarium`, `nix-flake-packaging` | the journaling app; switch to upstream once its packaging PR lands |
| `elymalloc` | `tyler274/ElyMalloc` | `pkgs.elymalloc` and the `memoryAllocator` module |
| `elyld` | `tyler274/ElyLD` | the linker, built in a nested nixpkgs by `overlays/wild.nix` |
| `hermes-agent` | `NousResearch/hermes-agent` | the Home Manager module in `modules/home/hermes-agent.nix` |
| `kde-wayland-agent-tools` | `tyler274/kde-wayland-agent-tools` | agent desktop tools |
| `mole-sandbox` | `tyler274/dabney-moe` over SSH (`dir=crates/workspace-tools/sandbox`) | the sandbox module and binary |
| `ungate` | `github:tyler274/ungate` | the model proxy |
| `elysian-realm` | `github:tyler274/elysian-realm` | Elysian OS CLI, sandbox runners, oracles, and `nixosModules.workstation-cyrene` |

`nixpkgs-plasma` (K900's Plasma 6.7 branch) is declared but commented out. It existed to fix a KWin DRM color-pipeline crash on NVIDIA 610+; drop the block entirely once `nixos-unstable` carries Plasma 6.7.0.

The flake also exposes `packages` and `apps` for the pinned apps (`code-cursor`, `code-cursor-fhs`, `antigravity-hub`, `antigravity-ide`, `antigravity-ide-fhs`, `antigravity-cli`, `t3code`, `freebuff`, and their updaters) plus `elysian-realm` re-exported from `inputs.elysian-realm`. Bump the pinned apps with `nix run .#update-cursor`, `nix run .#update-antigravity`, `nix run .#update-t3code`, and `nix run .#update-freebuff`. Freebuff is pinned at 0.0.212. Elysian OS sandbox runners and oracles (`elysian-*`) live in `tyler274/elysian-realm`.

## Add a new host

1. `cp -r hosts/laptop hosts/<name>`
2. Replace `hardware-configuration.nix` with the output of `nixos-generate-config --show-hardware-config` from the live machine.
3. Set `networking.hostName`, the user's `extraGroups`, and any host-specific services in `hosts/<name>/default.nix`.
4. Add an entry to `nixosConfigurations` in [flake.nix](flake.nix), reusing the `mkHost` helper (`mkHost ./hosts/<name> [ ]`; pass extra NixOS modules like `lanzaboote.nixosModules.lanzaboote` in the list).
5. Pick the Home Manager imports. Desktop machines get `modules/home/desktop.nix` and `modules/home/plasma.nix` on top of `modules/home/common.nix`; servers and WSL get `common.nix` only.
6. `sudo nixos-rebuild switch --flake ~/code/nixos#<name>`.

## Cursor IDE on the WSL host

Four things in [hosts/wsl/default.nix](hosts/wsl/default.nix) and [modules/nixos/common.nix](modules/nixos/common.nix) keep Cursor's WSL remote working. Do not remove any of them without a tested replacement:

1. `programs.nix-ld.enable = true` (in `modules/nixos/common.nix`): Cursor ships a prebuilt Linux binary that requires a glibc-style dynamic linker.
2. `bashWrapper` derivation: prepends `gnugrep coreutils gnutar gzip getconf gnused procps which gawk wget curl util-linux` onto bash's PATH so Cursor's bootstrap scripts find them.
3. `wsl.wrapBinSh = true`: replaces `/bin/sh` with a NixOS-aware shell.
4. `wsl.extraBin = [ { name = "bash"; src = "${bashWrapper}/bin/bash"; } ]`: exposes the wrapped bash at `/bin/bash`.

## Editor tooling

[.vscode/settings.json](.vscode/settings.json) points the Nix IDE extension at the `nixd` language server (installed via `modules/home/common.nix`) with `nixfmt` format-on-save, so Cursor and VS Code get LSP and formatting on any host that imports the home module.

## CI

[.github/workflows/nix-ci.yml](.github/workflows/nix-ci.yml) runs on pull requests and pushes to `main` and `coda-ungate`. Tier 0 parses every tracked `.nix` file except the already-malformed `hosts/sulla/zfs.nix`, runs the Docker ZFS cleanup unit tests, checks agent-skill frontmatter, and validates public flake inputs. Tier 2 (Cyrene drvPath evaluation and the KDE-login VM) never receives private credentials. OS/kernel sandbox and oracle CI jobs live in `tyler274/elysian-realm`.

## Bitwarden and Halloy

Libera IRC SASL passwords are fetched from Bitwarden at runtime, not stored in the Nix store. Desktop unlock does **not** unlock the CLI; see [docs/bitwarden-halloy.md](docs/bitwarden-halloy.md) for setup, the security model, upstream CLI status, and open work.

## Agent desktop tools on Plasma Wayland

Desktop hosts install [`kde-wayland-agent-tools`](https://github.com/tyler274/kde-wayland-agent-tools) through [modules/home/agent-desktop-tools.nix](modules/home/agent-desktop-tools.nix), which `modules/home/desktop.nix` imports: `kw-focus`, `kw-input`, `kw-screenshot`, `kw-mpris`, `firefox-tabs`, and `kw-press-play` let a terminal agent focus a window, type or click, take a screenshot, and check playback without AT-SPI or `xdotool`, neither of which reaches native Wayland apps here. Input goes through `/dev/uinput` with `dotool`, so [modules/nixos/desktop-common.nix](modules/nixos/desktop-common.nix) sets `hardware.uinput.enable` and Cyrene's user is in the `uinput` group. `nix flake update kde-wayland-agent-tools` picks up new tool revisions.

## Configuration philosophy

- **Home Manager first.** If a setting only affects one user (shell, editor, dev tools, GUI apps, mime defaults, Plasma), it belongs in `modules/home/*`.
- **NixOS modules only when forced.** Boot, kernel, drivers, system services, SUID programs, virtualisation, system users, `nixpkgs.overlays`, and the WSL bootstrap pieces are the only things that should grow `modules/nixos/*` or `hosts/*/default.nix`.
- **Rescue tools at root.** The system profile keeps `vim wget curl git nix-index` so a sudo recovery shell works even if a user's Home Manager activation fails.
- **Per-host files stay small.** Hosts pull in modules and add only their hardware and role-specific options.
- **Cache-breaking changes stay behind a switch.** Anything that rebuilds the world (`znver5`, ElyLD, the core-package fix overlays) is gated on `cyrene.worldRebuild.enable` instead of being on for every build.

## Known rough edges

- `hosts/phainon` and `hosts/sulla` are not in `flake.nix`, so `nixos-rebuild` never builds them. `hosts/phainon/default.nix` also sets `networking.hostName = "Sulla"`, and `hosts/sulla/` has only a malformed `zfs.nix` with no `default.nix`. CI parses every other Nix file and skips that one.
- `modules/nixos/mold.nix`, `modules/nixos/kwin-git.nix`, and `modules/nixos/unifi.nix` are not imported anywhere. The KWin source patching was superseded by the Plasma 6.7 color-pipeline fix, and UniFi only appears in the unwired phainon config.
- Cyrene, phainon, and sulla share a ZFS `networking.hostId` lineage; Cyrene now has its own (`69e5e3ea`). `boot.zfs.forceImportRoot` lets rpool absorb the change, but the local-backup pool needs a one-time `zpool import -f local-backup` after the id changes.
- Cyrene does not pin a kernel. [hosts/cyrene/zfs/boot.nix](hosts/cyrene/zfs/boot.nix) selects the newest `linux_*` package whose ZFS module is not `meta.broken`, and that choice can move backward when nixpkgs drops a kernel. The old Linux 7.3 ZFS backport patches are gone.

## Stack Status, Unsafe-Code Ratchet & Roadmap (`M23`-`M27`)

Live snapshot synced across all 8 ElyOS stack repositories (`DAB-1453`, baseline `elysian-realm/formal/unsafe-ratchet.json` at `a31c3fe2`):

| Repository | Release / Pin | Subcrate READMEs | `#![forbid(unsafe_code)]` | Unsafe Lines | Missing `SAFETY:` |
| --- | --- | ---: | ---: | ---: | ---: |
| [`Elysia`](https://github.com/tyler274/Elysia) | `master` | `134/134` | `120/134` | `11,242` | `844` |
| [`elysian-realm`](https://github.com/tyler274/elysian-realm) | `main` | `77/77` | `71/77` | `4,371` | `230` |
| [`PhiLia093`](https://github.com/tyler274/PhiLia093) | `v0.1.0-alpha.4` | `17/17` | `13/17` | `466` | `8` |
| [`ElyLD`](https://github.com/tyler274/ElyLD) | `v1.1.3` | `22/22` | `13/22` | `283` | `80` |
| [`ElyMalloc`](https://github.com/tyler274/ElyMalloc) | `v3.8.3` | `13/13` | `1/12` | `16,676` | `1,307` |

*(Companion repos: [`nixos`](https://github.com/tyler274/nixos), [`agent-skills`](https://github.com/tyler274/agent-skills), and [`irontomb`](https://github.com/tyler274/irontomb). Note `ElyMalloc`'s `unsafe-ratchet.json` baseline covers `12` audited crates; all `13` workspace subcrate `Cargo.toml` manifests carry a `README.md`.)*

### 4-Filesystem Matrix (`Elysia`)

| Filesystem | License | Status |
| --- | --- | --- |
| `elysia-zfs` | `MIT OR Apache-2.0` | Primary RW root/data filesystem |
| `fs-xfs` | `MIT OR Apache-2.0` | Active (RW v5 promotion tracked in Wave 76A) |
| `fs-f2fs` | `MIT OR Apache-2.0` | Staged in Wave 77A (`Elysia#175`) |
| `fs-bcachefs` | `MIT OR Apache-2.0` (clean-room; `bcachefs-tools` standalone `GPL-2.0-only`) | Planned in Wave 78A (`DAB-1393`) |

### Milestones (`M23`-`M27`)

- Tracked on the [Elysian Realm Public Roadmap (Project #1)](https://github.com/users/tyler274/projects/1):
  - **`M23`**: Self-hosting fixpoint & multi-host zero-touch redeploy
  - **`M24`**: Cross-vendor CUDA-over-Vulkan AI & GPU conformance
  - **`M25`**: 4-filesystem parity, `xfstests`, and cross-pollination (`elysia-zfs`, `fs-xfs`, `fs-f2fs`, `fs-bcachefs`)
  - **`M26`**: Stack-wide unsafe-code burn-down (`elysia-ostd` hoisting) & continuous ratchets
  - **`M27`**: Pure-Rust forge (`irontomb`/`elygit`), desktop agents (`Skydive`/`Zed`/`ungate`), and Living Book / Whispersync narration
