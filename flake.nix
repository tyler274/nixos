{
  description = "Multi-host NixOS flake (Cyrene, nixos-wsl, Laptop) with Home Manager as the primary user surface";

  inputs = {
    nixpkgs.url = "git+https://github.com/nixos/nixpkgs.git?ref=nixos-unstable&shallow=1";
    nixpkgs-stable.url = "git+https://github.com/nixos/nixpkgs.git?ref=nixos-26.05&shallow=1";
    # Tracks K900's in-progress Plasma 6.7 (beta) work (nixpkgs PR #520160).
    # We overlay only `kdePackages` from this tree (see pkgsOverlay below) so
    # the rest of the system stays on the pinned nixos-unstable above. Plasma
    # 6.7 rewrote the DRM color-management pipeline, fixing the KWin login
    # segfault in DrmAbstractColorOp::matchPipeline on NVIDIA 610+.
    # Drop this input (and the overlay) once nixos-unstable carries 6.7.0.
    # nixpkgs-plasma.url = "git+https://github.com/K900/nixpkgs.git?ref=plasma-6.7&shallow=1";
    nixos-wsl = {
      url = "git+https://github.com/nix-community/NixOS-WSL.git?ref=main&shallow=1";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    home-manager = {
      url = "git+https://github.com/nix-community/home-manager.git?ref=master&shallow=1";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    lanzaboote = {
      url = "git+https://github.com/nix-community/lanzaboote.git?shallow=1";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # PhiLia093 UEFI bootloader (derived from Edera Sprout) with declarative
    # NixOS Secure Boot integration (opt-in Cyrene switchover in
    # hosts/cyrene/zfs/philia093.nix, cyrene.boot.usePhiLia093 = false by default).
    philia093 = {
      url = "github:tyler274/PhiLia093";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Elysia high-assurance Rust OS kernel (exports elysia-uefi and
    # elysia-kernel-x86_64 for optional dual-boot profiling in PhiLia093).
    elysia = {
      url = "github:tyler274/Elysia";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Enables a certain anime game launcher
    aagl = {
      url = "github:ezKEa/aagl-gtk-on-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Declarative KDE management
    plasma-manager = {
      url = "github:nix-community/plasma-manager";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };
    # Mini Diarium - encrypted local-first journaling app. Points at the fork
    # branch that carries the flake; switch to "github:fjrevoredo/mini-diarium"
    # once the packaging PR is merged upstream.
    mini-diarium = {
      url = "github:tyler274/mini-diarium/nix-flake-packaging";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # ElyMalloc: pkgs.elymalloc + malloc.nix so
    # environment.memoryAllocator.provider = "elymalloc". C pkgs.mimalloc
    # stays Microsoft mimalloc.
    elymalloc = {
      url = "github:tyler274/ElyMalloc";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # ElyLD linker from github:tyler274/ElyLD. overlays/wild.nix builds it
    # in a nested nixpkgs (plain x86_64, no mimalloc crate) so Cyrene can
    # swap stdenv's linker without stdenv → elyld → rustc → stdenv, and
    # without a znver5 world rebuild of the linker. Do not use
    # overlays.default here: that overlay takes `pkgs = final` of the
    # consumer and would pick up Cyrene's gcc.arch.
    elyld = {
      url = "github:tyler274/ElyLD";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Hermes Agent (Nous Research) - AI agent orchestration. Its Home Manager
    # module is wired up in modules/home/hermes-agent.nix.
    hermes-agent = {
      url = "github:NousResearch/hermes-agent";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Terminal-agent desktop tools for Plasma Wayland (KWin focus, uinput
    # input via dotool, Spectacle screenshots, MPRIS, Firefox tabs). Installed
    # by modules/home/agent-desktop-tools.nix; hardware.uinput in
    # modules/nixos/desktop-common.nix grants the input device.
    kde-wayland-agent-tools = {
      url = "github:tyler274/kde-wayland-agent-tools";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Cyrene's agent sandbox: the mole-sandbox binary and its NixOS
    # module from dabney-moe (hosts/cyrene/coda-sandbox.nix sets Cyrene's values).
    mole-sandbox = {
      url = "git+https://gitea.com/tyler274/dabney-moe.git?dir=crates/workspace-tools/sandbox";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Model proxy that keeps the Claude and ChatGPT sign-ins for the agent
    # sandbox and Cursor (hosts/cyrene/coda-sandbox.nix). tyler274/ungate is
    # the fork with orchidfiles/ungate merged in.
    ungate = {
      url = "github:tyler274/ungate";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Elysian-Realm OS stack CLI, LiveUSB builder, declarative ZFS provisioner,
    # and NixOS/Elysia tooling.
    elysian-realm = {
      url = "github:tyler274/elysian-realm";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.lanzaboote.follows = "lanzaboote";
      inputs.philia093.follows = "philia093";
      inputs.elyld.follows = "elyld";
    };
    # Canonical agent skills source (zero-IFD Home Manager module, DAB-1909).
    agent-skills.url = "github:tyler274/agent-skills/57bff809a5b6dfac8af284f793330e9733dd1726";
  };

  outputs =
    {
      self,
      nixpkgs,
      nixpkgs-stable,
      nixos-wsl,
      home-manager,
      lanzaboote,
      philia093,
      plasma-manager,
      ...
    }@inputs:
    let
      system = "x86_64-linux";

      pkgsOverlay = final: prev: {
        stable-pkgs = import nixpkgs-stable {
          inherit system;
          config.allowUnfree = true;
        };
      };

      # LLVM 21's flaky RISCV exegesis test; see the file for details.
      llvmFixOverlay = import ./overlays/llvm-fixes.nix;

      # Fixes for packages that break under -march=znver5; see the file for
      # per-package details.
      znver5FixOverlay = import ./overlays/znver5-fixes.nix;

      # One-time escape hatch for a local Nix daemon output-validation bug
      # hit on nodejs-slim and postgresql; see the file for details.
      nodejsFixOverlay = import ./overlays/nodejs-fixes.nix;

      # nvcc-on-PATH/CUDAToolkit_ROOT workarounds for CMake's FindCUDAToolkit;
      # see the file for per-package details.
      cudaFixOverlay = import ./overlays/cuda-fixes.nix;

      # Bump bambu-studio to v02.08.02.61 and keep the mimalloc-secure
      # slicing/paint crash fixes; see overlays/bambu-studio-fixes.nix.
      bambuStudioFixOverlay = import ./overlays/bambu-studio-fixes.nix;

      # Snapmaker Orca Slicer AppImage (GitHub releases) + updater.
      snapmakerOrcaOverlay = import ./overlays/snapmaker-orca/overlay.nix;

      # Cursor ahead of nixos-unstable; bump with `nix run .#update-cursor`.
      codeCursorOverlay = import ./overlays/code-cursor/overlay.nix;

      # Antigravity hub + IDE ahead of nixos-unstable; bump with
      # `nix run .#update-antigravity`.
      antigravityOverlay = import ./overlays/antigravity/overlay.nix;

      # OpenAI Codex CLI ahead of nixos-unstable; bump with `nix run .#update-codex`.
      # Placed before t3codeOverlay so t3code picks up the newer codex.
      codexOverlay = import ./overlays/codex/overlay.nix;

      # T3 Code ahead of nixos-unstable (nixpkgs is stuck on 0.1.8); bump
      # with `nix run .#update-t3code`.
      t3codeOverlay = import ./overlays/t3code/overlay.nix;

      # Freebuff Desktop is not in nixpkgs; bump with `nix run .#update-freebuff`.
      freebuffOverlay = import ./overlays/freebuff/overlay.nix;

      # VODKA launcher; bump with `nix run .#update-vodka`.
      vodkaOverlay = import ./overlays/vodka/overlay.nix;

      # NV Broadcast (AI virtual camera/mic); bump with
      # `nix run .#update-nvbroadcast`.
      nvbroadcastOverlay = import ./overlays/nvbroadcast/overlay.nix;

      # ViceLauncher (native Rust launcher for GTA VI port projects); bump with
      # `nix run .#update-vicelauncher`.
      vicelauncherOverlay = import ./overlays/vicelauncher/overlay.nix;

      # LARP More Better (Windows x64 runtime, run under Wine); bump with
      # `nix run .#update-larp-more-better`.
      larpMoreBetterOverlay = import ./overlays/larp-more-better/overlay.nix;

      # Blood compiler (anomalyco/blood); bump with `nix run .#update-blood`.
      bloodOverlay = import ./overlays/blood/overlay.nix;

      # Plain nixpkgs + the pinned-app overlays, for the flake's packages/apps.
      pinnedPkgs = import nixpkgs {
        inherit system;
        config.allowUnfree = true;
        overlays = [
          codeCursorOverlay
          antigravityOverlay
          codexOverlay
          t3codeOverlay
          freebuffOverlay
          vodkaOverlay
          nvbroadcastOverlay
          vicelauncherOverlay
          larpMoreBetterOverlay
          bloodOverlay
        ];
      };

      # Skips a nix unit test that can't pass on the XFS-backed build
      # scratch dir until nixpkgs advances past nix 2.34.8; see the file.
      nixFixOverlay = import ./overlays/nix-fixes.nix;

      # starlark 0.5.0 huge-range tests on i686; see the file.
      starlarkFixOverlay = import ./overlays/starlark-fixes.nix;

      # Fixes tests/backtrace-data.c maps_lookup for packed PT_LOAD DSOs
      # (ElyLD/lld/mold) when glibc itself is linked without -z separate-code.
      elfutilsFixOverlay = import ./overlays/elfutils-fixes.nix;

      # Keeps mingw PE/COFF cross-compilers in Wine on mingw ld.bfd while native
      # Linux ELF Wine binaries/libs stay on ElyLD.
      wineFixOverlay = import ./overlays/wine-fixes.nix;

      # Hides /etc/ld-nix.so.preload for Mozilla/Chromium/Electron launchers
      # so they keep libc malloc when environment.memoryAllocator is set.
      # mkAfter so this wraps the packages ccache/znver5 overlays produce.
      allocatorExclusionOverlay = import ./overlays/allocator-exclusions.nix;

      # ElyLD + rewrite mimalloc, built against a nested nixpkgs. Cyrene
      # then swaps stdenv's linker in modules/nixos/wild.nix.
      wildOverlay = import ./overlays/wild.nix inputs;

      # Plasma 6.7 (beta): replace the entire `kdePackages` scope with the one
      # from the 6.7 branch. KF6 (6.26) and KDE Gear (26.04) are unchanged, so
      # only the Plasma set rebuilds. This is the real fix for the KWin DRM
      # color-pipeline crash; the nvidia-drm.color_pipeline=0 kernel param
      # remains as a defensive fallback.
      # plasma67Pkgs = import inputs.nixpkgs-plasma {
      #   inherit system;
      #   config.allowUnfree = true;
      # };
      # kdeOverlay = final: prev: {
      #   kdePackages = plasma67Pkgs.kdePackages;
      # };

      mkHost =
        hostPath: extraModules:
        nixpkgs.lib.nixosSystem {
          inherit system;
          specialArgs = { inherit inputs; };
          modules = [
            # ({ ... }: { nixpkgs.overlays = [ pkgsOverlay kdeOverlay ]; })
            (
              { config, ... }:
              {
                nixpkgs.overlays = [
                  pkgsOverlay
                  cudaFixOverlay
                  bambuStudioFixOverlay
                  snapmakerOrcaOverlay
                  codeCursorOverlay
                  antigravityOverlay
                  codexOverlay
                  t3codeOverlay
                  freebuffOverlay
                  vodkaOverlay
                  nvbroadcastOverlay
                  vicelauncherOverlay
                  larpMoreBetterOverlay
                  bloodOverlay
                ]
                # Only during Cyrene's world rebuild (hosts/cyrene/world-rebuild.nix):
                # each overrides a core derivation (openssl, gnutls, llvm, nix,
                # nodejs, elfutils, numpy, ...), which changes its hash and
                # misses cache.nixos.org for it and everything depending on it.
                ++ nixpkgs.lib.optionals (config.cyrene.worldRebuild.enable or false) [
                  llvmFixOverlay
                  znver5FixOverlay
                  nodejsFixOverlay
                  nixFixOverlay
                  starlarkFixOverlay
                  elfutilsFixOverlay
                  wineFixOverlay
                ]
                ++ [
                  inputs.elymalloc.overlays.default
                  # After elymalloc. Builds GitHub ElyLD in a nested
                  # nixpkgs (see overlays/wild.nix). Does not change
                  # stdenv (see modules/nixos/wild.nix).
                  wildOverlay
                ];
              }
            )
            # Separate module so mkAfter merges after host overlays (ccache,
            # znver5) rather than colliding as a duplicate attr in one set.
            (
              { lib, ... }:
              {
                nixpkgs.overlays = lib.mkAfter [ allocatorExclusionOverlay ];
              }
            )
            home-manager.nixosModules.home-manager
            hostPath
          ]
          ++ extraModules;
        };
    in
    {
      packages.${system} = {
        inherit (pinnedPkgs)
          code-cursor
          code-cursor-fhs
          update-cursor
          antigravity-hub
          antigravity-ide
          antigravity-ide-fhs
          antigravity-cli
          update-antigravity
          codex
          update-codex
          t3code
          update-t3code
          freebuff
          update-freebuff
          vodka
          vodka-fhs
          vodka-release
          update-vodka
          nvbroadcast
          update-nvbroadcast
          vicelauncher
          vicelauncher-fhs
          vicelauncher-release
          update-vicelauncher
          larp-more-better
          larp-more-better-release
          update-larp-more-better
          blood
          update-blood
          ;
        cyrene-live-iso = self.nixosConfigurations.cyrene-live-usb.config.system.build.isoImage;
        elysian-realm = inputs.elysian-realm.packages.${system}.elysian-realm;
      };

      apps.${system} = {
        update-cursor = {
          type = "app";
          program = "${pinnedPkgs.update-cursor}/bin/update-cursor";
        };
        update-antigravity = {
          type = "app";
          program = "${pinnedPkgs.update-antigravity}/bin/update-antigravity";
        };
        update-codex = {
          type = "app";
          program = "${pinnedPkgs.update-codex}/bin/update-codex";
        };
        update-t3code = {
          type = "app";
          program = "${pinnedPkgs.update-t3code}/bin/update-t3code";
        };
        update-freebuff = {
          type = "app";
          program = "${pinnedPkgs.update-freebuff}/bin/update-freebuff";
        };
        update-vodka = {
          type = "app";
          program = "${pinnedPkgs.update-vodka}/bin/update-vodka";
        };
        update-nvbroadcast = {
          type = "app";
          program = "${pinnedPkgs.update-nvbroadcast}/bin/update-nvbroadcast";
        };
        update-vicelauncher = {
          type = "app";
          program = "${pinnedPkgs.update-vicelauncher}/bin/update-vicelauncher";
        };
        update-larp-more-better = {
          type = "app";
          program = "${pinnedPkgs.update-larp-more-better}/bin/update-larp-more-better";
        };
        update-blood = {
          type = "app";
          program = "${pinnedPkgs.update-blood}/bin/update-blood";
        };
        elysian-realm = inputs.elysian-realm.apps.${system}.elysian-realm;
      };

      nixosModules = {
        nvbroadcast = ./modules/nixos/nvbroadcast.nix;
        elysian-scheduler = inputs.elysian-realm.nixosModules.elysian-scheduler;
      };

      nixosConfigurations = {
        Cyrene = mkHost ./hosts/cyrene [
          lanzaboote.nixosModules.lanzaboote
          philia093.nixosModules.sprout
          inputs.elysian-realm.nixosModules.workstation-cyrene
          inputs.elysian-realm.nixosModules.zfsRebuildSnapshots
          # Silence aagl release-branch mismatch warning (DAB-360) without touching hosts/cyrene/default.nix.
          { aagl.enableNixpkgsReleaseBranchCheck = false; }
          # Per-skill links for luluco without touching hosts/cyrene/default.nix or sibling ~/.agents/skills/* (DAB-1909).
          {
            home-manager.users.luluco = {
              imports = [ inputs.agent-skills.homeManagerModules.default ];
              programs.agentSkills = {
                enable = true;
                profiles = [ "shared" ];
              };
            };
          }
        ];

        CyreneMinimal = mkHost ./hosts/cyrene/minimal.nix [
          lanzaboote.nixosModules.lanzaboote
          philia093.nixosModules.sprout
        ];

        eula = mkHost ./hosts/wsl [
          nixos-wsl.nixosModules.default
        ];

        Laptop = mkHost ./hosts/laptop [ ];

        SurfacePro11 = nixpkgs.lib.nixosSystem {
          system = "aarch64-linux";
          specialArgs = { inherit inputs; };
          modules = [ ./hosts/surface-pro11 ];
        };

        cyrene-live-usb = nixpkgs.lib.nixosSystem {
          inherit system;
          modules = [
            inputs.elysian-realm.nixosModules.live-usb
            {
              networking.hostName = "cyrene-live";
              isoImage = {
                edition = "cyrene-live";
                volumeID = "CYRENE_LIVE";
              };
            }
          ];
        };
      };

      # This Mac is not a NixOS host. Home Manager installs the declarative
      # mcp-nixos package and writes Cursor's user MCP config.
      homeConfigurations.macbook = home-manager.lib.homeManagerConfiguration {
        pkgs = import nixpkgs {
          system = "aarch64-darwin";
          config.allowUnfree = true;
        };
        modules = [ ./hosts/macbook/home.nix ];
      };

      devShells.${system}.default = nixpkgs.legacyPackages.${system}.mkShell {
        packages = with nixpkgs.legacyPackages.${system}; [
          gptfdisk
          umount
          nixd
          nil
          nix-output-monitor
          nh
          python3
          qemu_kvm
          swtpm
        ];

        OVMF_CODE_PATH = "${nixpkgs.legacyPackages.${system}.OVMFFull.fd}/FV/OVMF_CODE.fd";
        OVMF_VARS_PATH = "${nixpkgs.legacyPackages.${system}.OVMFFull.fd}/FV/OVMF_VARS.fd";
      };
    };
}
