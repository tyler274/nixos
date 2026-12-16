args@{
  config,
  lib,
  pkgs,
  ...
}:

# The from-source world rebuild: every package compiled with -march=znver5
# and linked with ElyLD (github:tyler274/ElyLD), with ccache as crash
# insurance for the multi-hour builds. Each piece changes derivation hashes,
# so nothing comes from cache.nixos.org while this is on.
#
# One switch for all of it. When enabled it also turns on, elsewhere:
#   - the core-package fix overlays in flake.nix (llvm, znver5, nodejs, ...);
#   - the per-package ccache wraps in ./ccache.nix.
#
# The resulting system only boots on Zen 5 (AVX-512 and newer ISA).
let
  cfg = config.cyrene.worldRebuild;

  # Plain config modules (no imports/options), applied only while enabled.
  gated = file: lib.mkIf cfg.enable (import file args);

  # Core OS, toolchain, linker, allocator, and desktop-compositor packages that
  # must never be substituted via cachedPackages so a world rebuild genuinely
  # exercises Zen 5 + ElyLD + ElyMalloc across the base system.
  forbiddenCachedPackages = [
    "glibc"
    "gcc"
    "gcc-unwrapped"
    "binutils"
    "binutils-unwrapped"
    "stdenv"
    "clangStdenv"
    "linux"
    "linuxPackages"
    "linuxPackages_latest"
    "systemd"
    "zfs"
    "zfs_unstable"
    "elymalloc"
    "elyld"
    "elyld-unwrapped"
    "elyld-ld"
    "rustc"
    "rustc-unwrapped"
    "coreutils"
    "bash"
    "bashInteractive"
    "util-linux"
    "iproute2"
    "openssh"
    "openssl"
    "kmod"
    "e2fsprogs"
    "dbus"
    "mesa"
    "wayland"
    "kwin"
    "plasma-workspace"
    "sddm"
    "qt6"
    "qt6Packages"
    "qtbase"
    "qtwebengine"
    "pkgsi686Linux"
    "llvm"
    "clang"
  ];

  cachedPackagesOverlay =
    final: prev:
    let
      # Stock x86_64-linux nixpkgs instantiation (same rev + unfree/cuda config,
      # without hostPlatform.gcc.arch = "znver5" or the ElyLD stdenv) so
      # cache.nixos.org / cache.nixos-cuda.org can substitute listed leaf apps.
      cacheablePkgs = import prev.path {
        system = prev.stdenv.hostPlatform.system;
        config = prev.config;
      };

      parsed = map (
        entry:
        let
          path = lib.splitString "." entry;
          top = builtins.head path;
          leaf = lib.last path;
          forbidden =
            builtins.elem entry forbiddenCachedPackages
            || builtins.elem top forbiddenCachedPackages
            || builtins.elem leaf forbiddenCachedPackages;
        in
        assert lib.assertMsg (!forbidden)
          "cyrene.worldRebuild.cachedPackages: '${entry}' is a core OS/toolchain package and cannot be substituted from binary cache";
        assert lib.assertMsg (lib.hasAttrByPath path cacheablePkgs)
          "cyrene.worldRebuild.cachedPackages: unknown nixpkgs attrpath '${entry}'";
        {
          inherit entry path top;
          rest = builtins.tail path;
        }
      ) cfg.cachedPackages;

      topLevelEntries = builtins.filter (e: e.rest == [ ]) parsed;
      nestedEntries = builtins.filter (e: e.rest != [ ]) parsed;

      pythonEntries = builtins.filter (e: e.top == "python3Packages") nestedEntries;
      otherNestedEntries = builtins.filter (e: e.top != "python3Packages") nestedEntries;

      groupedNested = builtins.groupBy (e: e.top) otherNestedEntries;

      topLevelOverrides = builtins.listToAttrs (
        map (e: {
          name = e.top;
          value = cacheablePkgs.${e.top};
        }) topLevelEntries
      );

      nestedOverrides = lib.mapAttrs (
        scopeName: entries:
        let
          prevScope = prev.${scopeName};
          patchSet = lib.foldl' (
            acc: e: lib.recursiveUpdate acc (lib.setAttrByPath e.rest (lib.getAttrFromPath e.path cacheablePkgs))
          ) { } entries;
          applyScope =
            scope:
            (scope.overrideScope (_: _: patchSet))
            // lib.optionalAttrs (scope ? override) {
              override = overrideArgs: applyScope (scope.override overrideArgs);
            };
        in
        if prevScope ? overrideScope then
          applyScope prevScope
        else
          lib.recursiveUpdate prevScope patchSet
      ) groupedNested;

      pythonOverrides = lib.optionalAttrs (pythonEntries != [ ]) {
        pythonPackagesExtensions = (prev.pythonPackagesExtensions or [ ]) ++ [
          (
            _: _:
            lib.foldl' (
              acc: e: lib.recursiveUpdate acc (lib.setAttrByPath e.rest (lib.getAttrFromPath e.path cacheablePkgs))
            ) { } pythonEntries
          )
        ];
      };
    in
    topLevelOverrides // nestedOverrides // pythonOverrides;
in
{
  options.cyrene.worldRebuild = {
    enable = lib.mkEnableOption "the znver5 + ElyLD from-source world rebuild";
    useCcache = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Enable persistent ccache during world rebuilds. Disable for isolated
        sandbox or VM test builds where /var/cache/ccache is not mounted.
      '';
    };
    cachedPackages = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [
        "ollama-cuda"
        "onnxruntime"
        "chromium"
        "firefox"
        "electron-source"
        "python3Packages.torch"
      ];
      description = ''
        Opt-in escape hatch for multi-hour leaf packages during a world
        rebuild. Attrpaths listed here (top-level names like "ollama-cuda" or
        dotted nested paths like "python3Packages.onnxruntime") are overlaid
        from a stock cached x86_64-linux nixpkgs instance (same rev and
        unfree/CUDA config, without znver5 or ElyLD stdenv) so binary caches
        substitute them instead of spending days rebuilding leaf apps. Empty
        list = 100% from-source. Core OS, kernel, toolchain, linker, allocator,
        and Qt6 scope packages (which require a single matching qtbase) are
        rejected.
      '';
    };
  };

  config = lib.mkMerge [
    (gated ../../modules/nixos/wild.nix)
    (gated ../../modules/nixos/rustc-elymalloc.nix)
    (lib.mkIf (cfg.enable && cfg.useCcache) (import ../../modules/nixos/ccache.nix args))

    # Order 1200: runs after default overlays (1000, including ccache.nix and
    # znver5-fixes.nix) so cached packages keep their exact cache hashes, and
    # before mkAfter (1500, allocator-exclusions.nix) so browser/Electron
    # launchers still hide /etc/ld-nix.so.preload.
    (lib.mkIf (cfg.enable && cfg.cachedPackages != [ ]) {
      nixpkgs.overlays = lib.mkOrder 1200 [ cachedPackagesOverlay ];
    })

    (lib.mkIf cfg.enable {
      # Target the Ryzen 9 9950X3D (Zen 5); overrides the plain x86_64-linux
      # mkDefault in hardware-configuration.nix. Needs the gccarch-znver5
      # system-feature (modules/nixos/common.nix).
      nixpkgs.hostPlatform = {
        system = "x86_64-linux";
        gcc.arch = "znver5";
        gcc.tune = "znver5";
      };

      nix.settings = {
        # The cachix substituters only serve standard-arch builds, so they
        # can never hit znver5 derivations; each would still cost a narinfo
        # query per derivation. cache.nixos.org serves fixed-output sources
        # (and cachedPackages when set); cache.nixos-cuda.org is kept when
        # cachedPackages is non-empty so CUDA leaf apps substitute cleanly.
        substituters = lib.mkForce (
          [ "https://cache.nixos.org" ]
          ++ lib.optionals (cfg.cachedPackages != [ ]) [ "https://cache.nixos-cuda.org" ]
        );
        # Remember misses for 24h so fix-and-rebuild loops don't re-query
        # thousands of known-missing paths.
        narinfo-cache-negative-ttl = 86400;
      };

      # NixOS declarative containers inherit `nixpkgs.hostPlatform` (znver5)
      # from the host without inheriting `nixpkgs.overlays` (`wild.nix`,
      # `znver5-fixes`, `cachedPackages`), which otherwise builds a duplicate
      # GNU-ld znver5 world without znver5 fixes (e.g. failing libjpeg-turbo
      # CTest #283). Reuse the host's configured `pkgs` so the sandbox
      # container links with ElyLD, inherits all znver5 fixes, and avoids
      # rebuilding thousands of duplicate derivations.
      services.mole-sandbox.container.config = lib.mkIf (config.services.mole-sandbox.enable or false) {
        nixpkgs.pkgs = lib.mkForce pkgs;
      };

      home-manager.users.luluco = {
        # Interactive Meson/CMake linker. GCC 15 rejects `-fuse-ld=elyld`, so
        # CC_LD stays empty and collect2 finds ElyLD through `-B`, the same
        # flag wild.nix gives system packages.
        home.sessionVariables = {
          CC_LD = lib.mkForce "";
          CXX_LD = lib.mkForce "";
          NIX_CFLAGS_LINK = "-B${pkgs.elyld-ld}/ld-prefix";
        };
        # PATH-safe ElyLD (`elyld` / `ld.elyld`); pkgs.elyld's bin/ld would
        # collide with gcc's ld in home-manager-path.
        home.packages = [ pkgs.elyld-ld ];
      };
    })
  ];
}
