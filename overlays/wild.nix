# ElyLD from github:tyler274/ElyLD, built in a *nested* nixpkgs so Cyrene
# can swap stdenv's linker without: stdenv -> elyld -> rustc/mimalloc -> stdenv.
#
# Plain x86_64-linux, not Cyrene's znver5 hostPlatform: a nested znver5
# stdenv would rebuild gcc/glibc from source (cache.nixos.org has no
# znver5 nars). ElyLD is a build tool; it does not need -march=znver5.
#
# Allocator: ElyLD's default cargo `mimalloc` feature embeds Microsoft's C
# mimalloc via the mimalloc-rs *crate*. That bypasses `malloc()`, so the
# Cyrene preload would never see ElyLD's heap. Whole-archive of the rewrite
# `.a` into this Rust binary also duplicates `compiler_builtins` and leaks
# into crate build scripts. So we disable the C crate and keep the System
# allocator: on the live host `/etc/ld-nix.so.preload` intercepts `malloc`
# (the rewrite); in the Nix sandbox there is no preload and glibc malloc
# is used.
#
# Do not use `inputs.elyld.overlays.default` on Cyrene: that overlay
# takes `pkgs = final` (znver5 stdenv cycle) and would rebuild ElyLD
# with gcc.arch. This nested import stays on plain x86_64-linux.
inputs: final: prev:
let
  inherit (prev) lib;

  # Nested on purpose: host overlays would point this stdenv back at ElyLD.
  # Build the multi-arch `elyld-unwrapped` binary on x86_64-linux even when
  # evaluated inside `pkgsi686Linux` (which sets buildPlatform = i686-linux on
  # x86_64 hosts): the x86_64 kernel executes 64-bit ELF linkers natively
  # inside i686-linux Nix sandboxes, so pkgsi686Linux shares the exact 64-bit
  # elyld-unwrapped derivation (avoiding a 32-bit Rust/crane rebuild and 4 GiB
  # VA limits), while `pkgsForWild` wraps ld-wrapper with hostPlatform's
  # libc/targetPrefix/dynamic-linker.
  nestedOverlays = [
    (import ./starlark-fixes.nix)
  ];

  buildSystem =
    if prev.stdenv.buildPlatform.system == "i686-linux" then
      "x86_64-linux"
    else
      prev.stdenv.buildPlatform.system;

  pkgsBuildWild = import inputs.nixpkgs {
    inherit (prev) config;
    system = buildSystem;
    overlays = nestedOverlays;
  };

  pkgsForWild =
    if prev.stdenv.hostPlatform.system == buildSystem then
      pkgsBuildWild
    else
      import inputs.nixpkgs {
        inherit (prev) config;
        system = prev.stdenv.hostPlatform.system;
        overlays = nestedOverlays;
      };

  craneLib = import inputs.elyld.inputs.crane { pkgs = pkgsBuildWild; };

  cargoToml = builtins.fromTOML (builtins.readFile "${inputs.elyld}/Cargo.toml");

  commonArgs = {
    pname = "elyld-unwrapped";
    inherit (cargoToml.workspace.package) version;
    src = inputs.elyld;
    strictDeps = true;
    cargoExtraArgs = "--offline --no-default-features --features fork,plugins,zstd";
    nativeBuildInputs = [ pkgsBuildWild.pkg-config ];
    buildInputs = [ pkgsBuildWild.zstd ];
    env.ZSTD_SYS_USE_PKG_CONFIG = "1";
  };

  elyldUnwrapped =
    lib.throwIfNot (lib.versionAtLeast pkgsBuildWild.rustc.version "1.97.1")
      "ElyLD requires at least Rust 1.97.1, this instance of nixpkgs has Rust ${pkgsBuildWild.rustc.version}"
      craneLib.buildPackage
      (
        commonArgs
        // {
          cargoArtifacts = craneLib.buildDepsOnly commonArgs;
          cargoBuildCommand = "cargo build --profile release -p elyld";
          doCheck = false;
          doInstallCheck = true;
          nativeInstallCheckInputs = [ pkgsBuildWild.versionCheckHook ];
          versionCheckProgramArg = "--version";
          meta = {
            description = "A very fast linker for Linux";
            homepage = "https://github.com/tyler274/ElyLD";
            license = [
              lib.licenses.asl20
              lib.licenses.mit
            ];
            mainProgram = "elyld";
            platforms = lib.platforms.linux;
          };
        }
      );

  # Inside pkgsi686Linux we intentionally run 64-bit x86_64 elyld-unwrapped
  # (buildSystem = "x86_64-linux") while gcc/gfortran are 32-bit i686 binaries.
  # When 32-bit GCC invokes LTO (`-plugin .../i686-unknown-linux-gnu/.../liblto_plugin.so`),
  # 64-bit elyld cannot dlopen() an ELFCLASS32 plugin. GCC's liblto_plugin.so
  # is a target-agnostic host proxy that forks the target `-plugin-opt=.../lto-wrapper`,
  # so rewriting `-plugin .../liblto_plugin.so` to pkgsBuildWild's 64-bit GCC
  # liblto_plugin.so lets 64-bit elyld drive 32-bit i686 LTO cleanly without
  # affecting any x86_64 derivation hashes.
  elyldExec =
    if prev.stdenv.hostPlatform.system == "i686-linux" && buildSystem == "x86_64-linux" then
      let
        hostLtoPlugin = "${pkgsBuildWild.stdenv.cc.cc}/libexec/gcc/${pkgsBuildWild.stdenv.hostPlatform.config}/${pkgsBuildWild.stdenv.cc.cc.version}/liblto_plugin.so";
      in
      pkgsBuildWild.writeShellScript "elyld-i686-lto-shim" ''
        args=()
        next_plugin=0
        for a in "$@"; do
          if [ "$next_plugin" = 1 ]; then
            next_plugin=0
            case "$a" in
              */liblto_plugin.so|*/liblto_plugin.so.*) a="${hostLtoPlugin}" ;;
            esac
          else
            case "$a" in
              -plugin|--plugin) next_plugin=1 ;;
              -plugin=*/liblto_plugin.so|-plugin=*/liblto_plugin.so.*) a="-plugin=${hostLtoPlugin}" ;;
              --plugin=*/liblto_plugin.so|--plugin=*/liblto_plugin.so.*) a="--plugin=${hostLtoPlugin}" ;;
            esac
          fi
          args+=("$a")
        done
        exec ${lib.getExe elyldUnwrapped} "''${args[@]}"
      ''
    else
      lib.getExe elyldUnwrapped;

  # nixpkgs `wild` bakes `buildPackages.wild-unwrapped` into extraBuildCommands
  # at eval time, so overlaying only the unwrapped attr leaves the wrapper
  # pointing at nixpkgs' binary. Re-wrap against this tree, with the nested
  # pkgs' wrapBintoolsWith (its stdenvNoCC is not the ElyLD stdenv).
  ldWrapper = "${pkgsForWild.path}/pkgs/build-support/bintools-wrapper/ld-wrapper.sh";
  targetPrefix = pkgsForWild.stdenv.cc.bintools.targetPrefix;

  elyldWrapped = pkgsForWild.wrapBintoolsWith {
    bintools = elyldUnwrapped;
    extraBuildCommands = ''
      wrap elyld ${ldWrapper} ${elyldExec}
      wrap ld.elyld ${ldWrapper} ${elyldExec}
      wrap ${targetPrefix}ld.elyld ${ldWrapper} ${elyldExec}
      wrap ${targetPrefix}ld ${ldWrapper} ${elyldExec}
    '';
  };

  # Injection helper for stdenv mkDerivation. The full wrap above cannot
  # go in every nativeBuildInputs: its setup hook carries a libc and
  # loops Cyrene's bintools-wrapper.
  #
  # `bin/` has unwrapped `elyld` / `ld.elyld` for PATH lookups (clang,
  # meson, rustc). `ld` stays out of `bin/` so PATH's nix ld-wrapper is
  # not shadowed.
  #
  # `ld-prefix/ld` is the *wrapped* ElyLD: nix's ld-wrapper scans `-L`
  # and emits DT_RUNPATH, then execs ElyLD. Unwrapped ElyLD here is what
  # dropped libgmp from gcc's cc1 and libz from binutils `size`. GCC 15
  # has no `-fuse-ld=elyld`; collect2 honours `-B` and looks for `ld`.
  # Setup hook, not `env.NIX_CFLAGS_LINK` on every mkDerivation: LLVM 21's
  # lld/llvm-binutils use finalAttrs, and copying NIX_CFLAGS_LINK onto the
  # drv loops outPath (Home Manager hits this via Firefox native messaging).
  hostConfig = pkgsForWild.stdenv.hostPlatform.config;

  elyldLd = pkgsForWild.runCommand "elyld-ld" { } ''
    mkdir -p $out/bin $out/ld-prefix $out/unwrapped-ld-prefix $out/nix-support
    ln -sf ${elyldExec} $out/bin/elyld
    ln -sf ${elyldExec} $out/bin/ld.elyld

    # Wrapped ElyLD (nix ld-wrapper -> DT_RUNPATH) for userspace & Kbuild HOSTLD.
    # Expose ld, ld.elyld, ld.bfd, and target/triplet-prefixed names so callers
    # invoking `-fuse-ld=bfd` or `<triplet>-ld` cannot silently fall back to GNU ld.
    for name in ld ld.bfd ${targetPrefix}ld ${targetPrefix}ld.bfd ${hostConfig}-ld ${hostConfig}-ld.bfd; do
      ln -sf ${elyldWrapped}/bin/${targetPrefix}ld "$out/ld-prefix/$name"
    done
    for name in ld.elyld ${targetPrefix}ld.elyld ${hostConfig}-ld.elyld; do
      ln -sf ${elyldWrapped}/bin/${targetPrefix}ld.elyld "$out/ld-prefix/$name"
    done

    # Unwrapped ElyLD for bare-metal kernel/module Kbuild links (LD / CC -B),
    # where nix's ld-wrapper must not inject userspace rpath or dynamic-linker flags.
    for name in ld ld.bfd ld.elyld ${targetPrefix}ld ${targetPrefix}ld.bfd ${targetPrefix}ld.elyld ${hostConfig}-ld ${hostConfig}-ld.bfd ${hostConfig}-ld.elyld; do
      ln -sf ${elyldExec} "$out/unwrapped-ld-prefix/$name"
    done

    cat > $out/nix-support/setup-hook <<'HOOK'
    _elyldEnsureFlags() {
      case " ''${NIX_CFLAGS_LINK-} " in
        *" -B@out@/ld-prefix "*) ;;
        *) export NIX_CFLAGS_LINK="''${NIX_CFLAGS_LINK-} -B@out@/ld-prefix" ;;
      esac
      case " ''${NIX_CFLAGS_LINK_FOR_BUILD-} " in
        *" -B@out@/ld-prefix "*) ;;
        *) export NIX_CFLAGS_LINK_FOR_BUILD="''${NIX_CFLAGS_LINK_FOR_BUILD-} -B@out@/ld-prefix" ;;
      esac
      case ":''${PATH-}:" in
        ":@out@/ld-prefix:"*) ;;
        *) export PATH="@out@/ld-prefix''${PATH:+:$PATH}" ;;
      esac
    }
    _elyldEnsureFlags
    # Re-assert @out@/ld-prefix at the front of PATH right before configurePhase
    # (after stdenv envHooks prepend cc-wrapper/bin) so gcc's configure sets
    # collect-ld to ElyLD for target runtime libs (libgcc_s.so.1, libstdc++.so.6).
    # Also re-inject -B after postConfigure (glibc clears NIX_CFLAGS_LINK to drop
    # bootstrap -static) and before buildPhase.
    preConfigureHooks+=(_elyldEnsureFlags)
    postConfigureHooks+=(_elyldEnsureFlags)
    preBuildHooks+=(_elyldEnsureFlags)
    HOOK
    substituteInPlace $out/nix-support/setup-hook --replace-fail '@out@' "$out"
  '';
in
{
  elyld-unwrapped = elyldUnwrapped;
  elyld = elyldWrapped;
  elyld-ld = elyldLd;

  # Keep the previous attr names so Cyrene's inject overlay and host
  # sessionVariables keep working without a full rebuild this change.
  wild-unwrapped = elyldUnwrapped;
  wild = elyldWrapped;
  wild-ld = elyldLd;
}
