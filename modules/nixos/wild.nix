{
  config,
  lib,
  pkgs,
  ...
}:

let
  # GCC 15 rejects `-fuse-ld=elyld` (only bfd/gold/lld/mold are named).
  # `-B` makes collect2 search this directory for `ld` without replacing
  # PATH's nix ld-wrapper. Absolute store path, so this is also the
  # build-time reference that keeps elyld-ld alive.
  #
  # ld-prefix/ld is ElyLD behind nix's ld-wrapper, so `-L` becomes
  # DT_RUNPATH (needed for gcc's cc1 / libgmp, binutils `size` / libz,
  # and the rest of bootstrap).
  wildBflags = wildLd: " -B${wildLd}/ld-prefix";

  # Do not call `stdenv.override` on Cyrene: `hostPlatform.gcc.arch = znver5`
  # makes that reconstruct gcc with the stdenv we are defining.
  # Patch `mkDerivation` instead so every package — gcc, binutils, glibc,
  # the kernel, bootstrap stages — gets Wild without rebuilding the
  # compiler just to swap `ld`.
  # Supported Linux ELF targets in ElyLD (including 32-bit elf_i386 for
  # pkgsi686Linux Steam/Wine deps).
  elyldTargets =
    p:
    p.isLinux
    && (
      p.isx86_64
      || p.isi686
      || p.isAarch64
      || p.isRiscV64
      || p.isLoongArch64
      || (p.isPower64 && p.isLittleEndian)
    );

  injectWild =
    wildLd: stdenv:
    if !elyldTargets stdenv.hostPlatform || (stdenv._elyldInjected or false) then
      stdenv
    else
    let
      oldMk = stdenv.mkDerivation;
      addWild =
        args:
        # Do not inspect `name`/`pname` or compare derivations inside
        # `nativeBuildInputs` (e.g. `builtins.elem`): forcing inputs during
        # `mkDerivation` arg assembly loops fixpoints (`perl`, `webkitgtk`,
        # `finalAttrs` packages). `setup-hook` deduplicates flags idempotently.
        # cc-wrapper and bintools-wrapper use stdenvNoCC, which this
        # overlay does not wrap, so they never see elyld-ld.
        if args.dontUseWildLinker or args.dontUseElyldLinker or false then
          args
        else
          args
          // {
            nativeBuildInputs = (args.nativeBuildInputs or [ ]) ++ [ wildLd ];
          };
    in
    stdenv
    // {
      _elyldInjected = true;
      # mkDerivation accepts either an attrset or `finalAttrs: attrset`.
      mkDerivation =
        args: oldMk (if lib.isFunction args then (finalAttrs: addWild (args finalAttrs)) else addWild args);
    };

  # nixpkgs' buildLinux (common-flags.nix) passes absolute paths for unwrapped
  # CC (`gcc-wrapper` is bypassed), unwrapped LD (GNU binutils), and HOSTLD
  # (GNU binutils-wrapper), bypassing PATH and NIX_CFLAGS_LINK completely.
  # Append ElyLD overrides via extraMakeFlags so configfile (Kconfig ld/cc
  # probes), vmlinux, vdso, bzImage, in-tree modules, and kernel.commonMakeFlags
  # (inherited by out-of-tree modules like zfs and nvidia via kernelModuleMakeFlags)
  # all genuinely link with ElyLD.
  wrapBuildLinux =
    final: prev:
    if !elyldTargets prev.stdenv.hostPlatform then
      prev.buildLinux
    else
      args:
      let
        kernelStdenv = args.stdenv or final.stdenv;
        ccName = if kernelStdenv.cc.isClang then "clang" else "gcc";
        extraCcArg = lib.optionalString kernelStdenv.cc.isClang " -Wno-unused-command-line-argument";
        elyldKernelCc = final.writeTextFile {
          name = "elyld-kernel-cc";
          executable = true;
          destination = "/bin/${ccName}";
          text = ''
            #!${final.runtimeShell}
            exec ${lib.getExe kernelStdenv.cc.cc} -B${final.elyld-ld}/unwrapped-ld-prefix${extraCcArg} "$@"
          '';
        };
      in
      prev.buildLinux (
        args
        // {
          extraMakeFlags = (args.extraMakeFlags or [ ]) ++ [
            "CC=${elyldKernelCc}/bin/${ccName}"
            "LD=${final.elyld-ld}/unwrapped-ld-prefix/ld"
            "HOSTLD=${final.elyld-ld}/ld-prefix/ld"
          ];
        }
      );
in
{
  # Make ElyLD the stdenv linker. `pkgs.elyld` comes from overlays/wild.nix
  # (nested nixpkgs, system allocator so the Cyrene preload can see heap).
  #
  # Firefox's private LLVM stdenv and CUDA `backendStdenv` still pick
  # their own linker (lld / nvcc); same gap as hosts/cyrene/ccache.nix.
  nixpkgs.overlays = [
    # mkAfter: elyld-ld lives in overlays/wild.nix (flake overlays). Without
    # this, module sort can apply this wrap *before* that overlay, so
    # `prev.elyld-ld` is missing. `final.elyld-ld` is the fixpoint either way.
    (lib.mkAfter (
      final: prev: {
        stdenv = injectWild final.elyld-ld prev.stdenv;
        clangStdenv = injectWild final.elyld-ld prev.clangStdenv;
        buildLinux = wrapBuildLinux final prev;
        # makeBinaryWrapper explicitly clears `local NIX_CFLAGS_LINK=` when
        # compiling C wrappers in postFixup (e.g. systemd-crypt{enroll,setup}),
        # which would silently fall back to GNU ld unless ElyLD's -B prefix is
        # preserved in its setup-hook.
        makeBinaryWrapper =
          if !elyldTargets prev.stdenv.hostPlatform then
            prev.makeBinaryWrapper
          else
            prev.makeBinaryWrapper.overrideAttrs (old: {
              buildCommand = (old.buildCommand or "") + ''
                substituteInPlace "$out/nix-support/setup-hook" \
                  --replace-fail '-Wall -Werror -Wpedantic' \
                                 '-B${final.elyld-ld}/ld-prefix -Wall -Werror -Wpedantic'
              '';
            });
      }
    ))
    # Same ccache.packageNames hook mold.nix used. Cyrene's list is
    # commented out, so this is currently a no-op; keep it so a future
    # packageNames entry gets `-B` as well as the stdenv swap.
    (
      final: prev:
      let
        names = builtins.filter (
          n: !(lib.hasInfix "." n) && prev ? ${n}
        ) config.programs.ccache.packageNames;

        withWild =
          pkg:
          pkg.overrideAttrs (old: {
            nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ final.elyld-ld ];
            NIX_CFLAGS_LINK = toString (old.NIX_CFLAGS_LINK or "") + wildBflags final.elyld-ld;
          });
      in
      builtins.listToAttrs (
        map (n: {
          name = n;
          value = withWild prev.${n};
        }) names
      )
    )
  ];

  # elyld-ld, not wrapBintoolsWith pkgs.elyld: the latter's bin/ld
  # collides with gcc in home-manager-path (and would shadow PATH ld).
  environment.systemPackages = [ pkgs.elyld-ld ];
}
