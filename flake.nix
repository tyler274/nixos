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
    # Sprout UEFI bootloader with declarative NixOS Secure Boot integration
    # (opt-in Cyrene switchover in hosts/cyrene/zfs/sprout.nix, default off).
    sprout = {
      url = "github:tyler274/sprout";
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
      inputs.sprout.follows = "sprout";
      inputs.elyld.follows = "elyld";
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      nixpkgs-stable,
      nixos-wsl,
      home-manager,
      lanzaboote,
      sprout,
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

      # T3 Code ahead of nixos-unstable (nixpkgs is stuck on 0.1.8); bump
      # with `nix run .#update-t3code`.
      t3codeOverlay = import ./overlays/t3code/overlay.nix;

      # Freebuff Desktop is not in nixpkgs; bump with `nix run .#update-freebuff`.
      freebuffOverlay = import ./overlays/freebuff/overlay.nix;

      # Plain nixpkgs + the pinned-app overlays, for the flake's packages/apps.
      pinnedPkgs = import nixpkgs {
        inherit system;
        config.allowUnfree = true;
        overlays = [
          codeCursorOverlay
          antigravityOverlay
          t3codeOverlay
          freebuffOverlay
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
                  t3codeOverlay
                  freebuffOverlay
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
      curieSandbox = import ./packages/curie-sandbox { pkgs = pinnedPkgs; };
      mossNixosGuest = import ./packages/curie-sandbox/moss-nixos-guest.nix {
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
        inherit nixpkgs inputs system;
      };
      mossNixosSystemd = import ./packages/curie-sandbox/moss-nixos-systemd.nix {
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
        mossElyldProbe = mossNixosGuest.moss-elyld-probe;
        inherit nixpkgs inputs system;
      };
      curieZfsOracle = import ./packages/curie-sandbox/zfs-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieZtsRunner = import ./packages/curie-sandbox/zts-runner.nix {
        pkgs = pinnedPkgs;
      };
      curieZtsLive = import ./packages/curie-sandbox/zts-live.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieNetOracle = import ./packages/curie-sandbox/net-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieCyreneHwOracle = import ./packages/curie-sandbox/cyrene-hw-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
      };
      curieRtBench = import ./packages/curie-sandbox/rt-bench.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieAbiOracle = import ./packages/curie-sandbox/abi-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieDistroOracle = import ./packages/curie-sandbox/distro-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieQemuDebugWrapped = pinnedPkgs.writeShellScriptBin "curie-qemu-debug" ''
        export CURIE_ZFS_ORACLE_BIN="''${CURIE_ZFS_ORACLE_BIN:-${curieZfsOracle.curie-zfs-oracle}/bin/curie-zfs-oracle}"
        exec ${curieSandbox.curie-qemu-debug}/bin/curie-qemu-debug "$@"
      '';
      curieCyreneReadiness = import ./packages/curie-sandbox/cyrene-readiness.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieAbiOracle = curieAbiOracle.curie-abi-oracle;
        curieDistroOracle = curieDistroOracle.curie-distro-oracle;
        curieRtBench = curieRtBench.curie-rt-bench;
        curieQemuDebug = curieQemuDebugWrapped;
        curiePerfBench = curiePerfBench.curie-perf-bench;
        curieRedteam = curieRedteam.curie-redteam;
        curieZfsOracle = curieZfsOracle.curie-zfs-oracle;
      };
      curieDiffFuzz = import ./packages/curie-sandbox/diff-fuzz.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
        curieZfsOracle = curieZfsOracle.curie-zfs-oracle;
        curieZfsOracleGuest = curieZfsOracle.curie-zfs-oracle-guest;
        curieQemuDebug = curieQemuDebugWrapped;
      };
      curieChaosMonkey = import ./packages/curie-sandbox/chaos-monkey.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
        curieZfsOracle = curieZfsOracle.curie-zfs-oracle;
        curieQemuDebug = curieQemuDebugWrapped;
      };
      curiePerfBench = import ./packages/curie-sandbox/perf-bench.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieRedteam = import ./packages/curie-sandbox/redteam-sandbox.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieMossDevMcp = import ./packages/curie-sandbox/moss-dev-mcp.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieAbiOracle = curieAbiOracle.curie-abi-oracle;
        curieDistroOracle = curieDistroOracle.curie-distro-oracle;
        curiePerfBench = curiePerfBench.curie-perf-bench;
        curieQemuDebug = curieQemuDebugWrapped;
        curieZfsOracle = curieZfsOracle.curie-zfs-oracle;
        curieRedteam = curieRedteam.curie-redteam;
        curieCyreneReadiness = curieCyreneReadiness.curie-cyrene-readiness;
        curieDiffFuzz = curieDiffFuzz.curie-diff-fuzz;
        curieChaosMonkey = curieChaosMonkey.curie-chaos-monkey;
      };
      curieTtdCheck = import ./packages/curie-sandbox/ttd-check.nix {
        pkgs = pinnedPkgs;
      };
      curieTmrRdmaOracles = import ./packages/curie-sandbox/tmr-rdma-oracles.nix {
        pkgs = pinnedPkgs;
      };
      curieAsymSchedOracle = import ./packages/curie-sandbox/asym-sched-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieCudaOracle = import ./packages/curie-sandbox/cuda-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieGpuVulkanOracle = import ./packages/curie-sandbox/gpu-vulkan-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieZswapBench = import ./packages/curie-sandbox/zswap-bench.nix {
        pkgs = pinnedPkgs;
      };
      curieSecprofileBench = import ./packages/curie-sandbox/secprofile-on-off-bench.nix {
        pkgs = pinnedPkgs;
      };
      curieEacOracle = import ./packages/curie-sandbox/eac-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieBrowserOracle = import ./packages/curie-sandbox/browser-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      curieBpfOracle = import ./packages/curie-sandbox/bpf-oracle.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        curieFirecracker = curieSandbox.curie-firecracker;
      };
      cyreneSproutVerification = import ./tests/cyrene-sprout-eval.nix {
        pkgs = pinnedPkgs;
        inherit nixpkgs inputs system;
      };
      cyreneStage0Preflight = import ./packages/curie-sandbox/stage0-preflight.nix {
        pkgs = pinnedPkgs;
        inherit (cyreneSproutVerification) evalCheck elyldToolCheck ovmfTest;
        sproutSrc = inputs.sprout;
        useSproutDefault = self.nixosConfigurations.Cyrene.config.cyrene.boot.useSprout;
      };
      curieAssuranceGate = import ./packages/curie-sandbox/assurance-gate.nix {
        lib = nixpkgs.lib;
        pkgs = pinnedPkgs;
        oracles = {
          inherit (curieTtdCheck) curie-ttd-check;
          inherit (curieTmrRdmaOracles) curie-tmr-chaos curie-rdma-oracle;
          inherit (curieAbiOracle) curie-abi-oracle;
          inherit (curieDistroOracle) curie-distro-oracle;
          inherit (curieRtBench) curie-rt-bench;
          inherit (curiePerfBench) curie-perf-bench;
          inherit (curieRedteam) curie-redteam;
          inherit (curieDiffFuzz) curie-diff-fuzz;
          inherit (curieZfsOracle) curie-zfs-oracle;
          inherit (curieChaosMonkey) curie-chaos-monkey;
          inherit (curieCyreneHwOracle) curie-cyrene-hw-oracle;
          inherit (curieCyreneReadiness) curie-cyrene-readiness;
          inherit (curieZtsRunner) curie-zts-runner;
          inherit (curieZtsLive) curie-zts-live;
          inherit (curieNetOracle) curie-net-oracle;
          inherit (curieBpfOracle) curie-bpf-oracle;
          inherit (curieAsymSchedOracle) curie-asym-sched-oracle;
          inherit (curieCudaOracle) curie-cuda-oracle;
          inherit (curieGpuVulkanOracle) curie-gpu-vulkan-oracle;
          inherit (curieZswapBench) curie-zswap-bench;
          inherit (curieSecprofileBench) curie-secprofile-on-off-bench;
          inherit (curieEacOracle) curie-eac-oracle;
          inherit (curieBrowserOracle) curie-browser-oracle;
          inherit (cyreneStage0Preflight) cyrene-stage0-preflight;
          elysian-realm = inputs.elysian-realm.packages.${system}.elysian-realm;
        };
      };
      cyreneZfsProvision = pinnedPkgs.callPackage ./packages/cyrene-zfs-provision { };
      curieLiveUsbOracle = pinnedPkgs.callPackage ./packages/curie-live-usb-oracle {
        inherit cyreneZfsProvision;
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
          t3code
          update-t3code
          freebuff
          update-freebuff
          ;
        inherit (curieSandbox)
          curie-firecracker
          curie-firecracker-guest
          curie-firecracker-check
          curie-symbolize
          curie-zfs-sandbox
          ;
        curie-qemu-debug = curieQemuDebugWrapped;
        inherit (mossNixosGuest)
          moss-nixos-squashfs
          moss-nixos-rootfs
          moss-nixos-rootfs-combined
          moss-nixos-manifest
          moss-elyld-probe
          moss-nixos-runner
          ;
        inherit (mossNixosSystemd)
          moss-nixos-systemd-squashfs
          moss-nixos-systemd-rootfs
          moss-nixos-systemd-manifest
          moss-nixos-systemd-runner
          ;
        inherit (curieZfsOracle)
          curie-zfs-oracle
          curie-zfs-oracle-guest
          ;
        inherit (curieRtBench)
          curie-rt-bench
          curie-rt-bench-guest
          curie-rt-bench-guest-bin
          ;
        inherit (curieAbiOracle)
          curie-abi-oracle
          curie-abi-oracle-guest
          curie-abi-oracle-guest-bin
          curie-abi-oracle-moss-rootfs
          ;
        inherit (curieDistroOracle)
          curie-distro-oracle
          curie-distro-matrix
          curie-distro-oracle-guest
          curie-distro-oracle-sample-rootfs
          ;
        inherit (curieCyreneReadiness)
          curie-cyrene-readiness
          ;
        inherit (curieDiffFuzz)
          curie-diff-fuzz
          curie-diff-fuzz-guest
          curie-diff-fuzz-guest-bin
          curie-diff-fuzz-moss-rootfs
          ;
        inherit (curieChaosMonkey)
          curie-chaos-monkey
          curie-chaos-monkey-guest
          curie-chaos-monkey-guest-bin
          curie-chaos-monkey-moss-rootfs
          ;
        inherit (curieTmrRdmaOracles)
          curie-tmr-chaos
          curie-rdma-oracle
          ftmr-trace
          ;
        inherit (curiePerfBench)
          curie-perf-bench
          curie-perf-bench-guest
          curie-perf-bench-guest-bin
          curie-perf-bench-moss-rootfs
          ;
        inherit (curieRedteam)
          curie-redteam
          curie-redteam-guest
          curie-redteam-guest-bin
          curie-redteam-moss-rootfs
          ;
        inherit (curieMossDevMcp)
          curie-moss-dev-mcp
          ;
        inherit (curieTtdCheck)
          curie-ttd-check
          ;
        inherit (curieAssuranceGate)
          curie-assurance-gate
          ;
        cyrene-sprout-ovmf-test = cyreneSproutVerification.ovmfTest;
        sprout-nixos-tool-elyld = cyreneSproutVerification.sproutNixosToolElyld;
        cyrene-zfs-provision = cyreneZfsProvision;
        curie-live-usb-oracle = curieLiveUsbOracle;
        curie-browser-oracle = curieBrowserOracle.curie-browser-oracle;
        curie-bpf-oracle = curieBpfOracle.curie-bpf-oracle;
        curie-zts-live = curieZtsLive.curie-zts-live;
        curie-net-oracle = curieNetOracle.curie-net-oracle;
        curie-asym-sched-oracle = curieAsymSchedOracle.curie-asym-sched-oracle;
        curie-cuda-oracle = curieCudaOracle.curie-cuda-oracle;
        curie-gpu-vulkan-oracle = curieGpuVulkanOracle.curie-gpu-vulkan-oracle;
        curie-zswap-bench = curieZswapBench.curie-zswap-bench;
        curie-secprofile-on-off-bench = curieSecprofileBench.curie-secprofile-on-off-bench;
        curie-eac-oracle = curieEacOracle.curie-eac-oracle;
        cyrene-stage0-preflight = cyreneStage0Preflight.cyrene-stage0-preflight;
        cyrene-live-iso = self.nixosConfigurations.cyrene-live-usb.config.system.build.isoImage;
        elysian-realm = inputs.elysian-realm.packages.${system}.elysian-realm;
      };

      checks.${system} = {
        cyrene-sprout-eval = cyreneSproutVerification.evalCheck;
        sprout-nixos-tool-elyld = cyreneSproutVerification.elyldToolCheck;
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
        update-t3code = {
          type = "app";
          program = "${pinnedPkgs.update-t3code}/bin/update-t3code";
        };
        update-freebuff = {
          type = "app";
          program = "${pinnedPkgs.update-freebuff}/bin/update-freebuff";
        };
        curie-firecracker = {
          type = "app";
          program = "${curieSandbox.curie-firecracker}/bin/curie-firecracker";
        };
        curie-qemu-debug = {
          type = "app";
          program = "${curieQemuDebugWrapped}/bin/curie-qemu-debug";
        };
        curie-symbolize = {
          type = "app";
          program = "${curieSandbox.curie-symbolize}/bin/curie-symbolize";
        };
        curie-zfs-sandbox = {
          type = "app";
          program = "${curieSandbox.curie-zfs-sandbox}/bin/curie-zfs-sandbox";
        };
        moss-nixos-runner = {
          type = "app";
          program = "${mossNixosGuest.moss-nixos-runner}/bin/moss-nixos-runner";
        };
        moss-nixos-systemd-runner = {
          type = "app";
          program = "${mossNixosSystemd.moss-nixos-systemd-runner}/bin/moss-nixos-systemd-runner";
        };
        curie-zfs-oracle = {
          type = "app";
          program = "${curieZfsOracle.curie-zfs-oracle}/bin/curie-zfs-oracle";
        };
        curie-zts-runner = {
          type = "app";
          program = "${curieZtsRunner.curie-zts-runner}/bin/curie-zts-runner";
        };
        curie-cyrene-hw-oracle = {
          type = "app";
          program = "${curieCyreneHwOracle.curie-cyrene-hw-oracle}/bin/curie-cyrene-hw-oracle";
        };
        curie-rt-bench = {
          type = "app";
          program = "${curieRtBench.curie-rt-bench}/bin/curie-rt-bench";
        };
        curie-abi-oracle = {
          type = "app";
          program = "${curieAbiOracle.curie-abi-oracle}/bin/curie-abi-oracle";
        };
        curie-distro-oracle = {
          type = "app";
          program = "${curieDistroOracle.curie-distro-oracle}/bin/curie-distro-oracle";
        };
        curie-distro-matrix = {
          type = "app";
          program = "${curieDistroOracle.curie-distro-matrix}/bin/curie-distro-matrix";
        };
        curie-cyrene-readiness = {
          type = "app";
          program = "${curieCyreneReadiness.curie-cyrene-readiness}/bin/curie-cyrene-readiness";
        };
        curie-diff-fuzz = {
          type = "app";
          program = "${curieDiffFuzz.curie-diff-fuzz}/bin/curie-diff-fuzz";
        };
        curie-chaos-monkey = {
          type = "app";
          program = "${curieChaosMonkey.curie-chaos-monkey}/bin/curie-chaos-monkey";
        };
        curie-tmr-chaos = {
          type = "app";
          program = "${curieTmrRdmaOracles.curie-tmr-chaos}/bin/curie-tmr-chaos";
        };
        curie-rdma-oracle = {
          type = "app";
          program = "${curieTmrRdmaOracles.curie-rdma-oracle}/bin/curie-rdma-oracle";
        };
        curie-perf-bench = {
          type = "app";
          program = "${curiePerfBench.curie-perf-bench}/bin/curie-perf-bench";
        };
        curie-redteam = {
          type = "app";
          program = "${curieRedteam.curie-redteam}/bin/curie-redteam";
        };
        curie-moss-dev-mcp = {
          type = "app";
          program = "${curieMossDevMcp.curie-moss-dev-mcp}/bin/curie-moss-dev-mcp";
        };
        curie-ttd-check = {
          type = "app";
          program = "${curieTtdCheck.curie-ttd-check}/bin/curie-ttd-check";
        };
        curie-assurance-gate = {
          type = "app";
          program = "${curieAssuranceGate.curie-assurance-gate}/bin/curie-assurance-gate";
        };
        curie-browser-oracle = { type = "app"; program = "${self.packages.${system}.curie-browser-oracle}/bin/curie-browser-oracle"; };
        curie-bpf-oracle = { type = "app"; program = "${self.packages.${system}.curie-bpf-oracle}/bin/curie-bpf-oracle"; };
        curie-zts-live = { type = "app"; program = "${self.packages.${system}.curie-zts-live}/bin/curie-zts-live"; };
        curie-net-oracle = { type = "app"; program = "${self.packages.${system}.curie-net-oracle}/bin/curie-net-oracle"; };
        curie-asym-sched-oracle = { type = "app"; program = "${self.packages.${system}.curie-asym-sched-oracle}/bin/curie-asym-sched-oracle"; };
        curie-cuda-oracle = { type = "app"; program = "${self.packages.${system}.curie-cuda-oracle}/bin/curie-cuda-oracle"; };
        curie-gpu-vulkan-oracle = { type = "app"; program = "${self.packages.${system}.curie-gpu-vulkan-oracle}/bin/curie-gpu-vulkan-oracle"; };
        curie-zswap-bench = { type = "app"; program = "${self.packages.${system}.curie-zswap-bench}/bin/curie-zswap-bench"; };
        curie-secprofile-on-off-bench = { type = "app"; program = "${self.packages.${system}.curie-secprofile-on-off-bench}/bin/curie-secprofile-on-off-bench"; };
        curie-eac-oracle = { type = "app"; program = "${self.packages.${system}.curie-eac-oracle}/bin/curie-eac-oracle"; };
        cyrene-sprout-ovmf-test = {
          type = "app";
          program = "${cyreneSproutVerification.ovmfTest}/bin/cyrene-sprout-ovmf-test";
        };
        cyrene-stage0-preflight = {
          type = "app";
          program = "${cyreneStage0Preflight.cyrene-stage0-preflight}/bin/cyrene-stage0-preflight";
        };
        elysian-realm = inputs.elysian-realm.apps.${system}.elysian-realm;
      };

      nixosModules = {
        elysian-scheduler = ./modules/nixos/elysian-scheduler.nix;
      };

      nixosConfigurations = {
        Cyrene = mkHost ./hosts/cyrene [
          lanzaboote.nixosModules.lanzaboote
          sprout.nixosModules.sprout
          # Silence aagl release-branch mismatch warning (DAB-360) without touching hosts/cyrene/default.nix.
          { aagl.enableNixpkgsReleaseBranchCheck = false; }
        ];

        CyreneMinimal = mkHost ./hosts/cyrene/minimal.nix [
          lanzaboote.nixosModules.lanzaboote
          sprout.nixosModules.sprout
        ];

        eula = mkHost ./hosts/wsl [
          nixos-wsl.nixosModules.default
        ];

        Laptop = mkHost ./hosts/laptop [ ];

        cyrene-live-usb = nixpkgs.lib.nixosSystem {
          inherit system;
          modules = [ ./modules/nixos/live-usb.nix ];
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
