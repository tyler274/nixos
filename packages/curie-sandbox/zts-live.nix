# Headless Firecracker/QEMU live unmodified OpenZFS 2.4.5 `.ksh` ZTS runner
# (`.#curie-zts-live`, DAB-489).
{
  lib,
  pkgs,
  curieFirecracker,
  zfsSrc ? pkgs.zfs_2_4.src,
  openzfsVersion ? pkgs.zfs_2_4.version,
  kshPkg ? null,
}:

let
  pyLib = pkgs.runCommand "curie-zts-live-pylib" { } ''
    mkdir -p $out
    cp ${./curie_zts_live.py} $out/curie_zts_live.py
    cp ${./zts_live_guest.py} $out/zts_live_guest.py
  '';

  extraBins = [
    curieFirecracker
    pkgs.python3
    pkgs.coreutils
  ] ++ lib.optional (kshPkg != null) kshPkg;

  kshEnv = lib.optionalString (kshPkg != null) ''
    export CURIE_ZTS_LIVE_KSH="''${CURIE_ZTS_LIVE_KSH:-${kshPkg}/bin/ksh}"
  '';

  runner = pkgs.writeShellScriptBin "curie-zts-live" ''
    export PATH="${lib.makeBinPath extraBins}:$PATH"
    export CURIE_OPENZFS_SRC="''${CURIE_OPENZFS_SRC:-${zfsSrc}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    ${kshEnv}export CURIE_ZTS_LIVE_GUEST_SCRIPT="''${CURIE_ZTS_LIVE_GUEST_SCRIPT:-${pyLib}/zts_live_guest.py}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_zts_live.py "$@"
  '';
in
{
  curie-zts-live = runner;
  curie-zts-live-pylib = pyLib;
}
