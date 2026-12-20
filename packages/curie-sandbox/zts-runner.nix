# Upstream OpenZFS 2.4.5 ZTS conformance runner & monotonic ratchet (DAB-489).
{
  pkgs,
  zfsSrc ? pkgs.zfs_2_4.src,
  openzfsVersion ? pkgs.zfs_2_4.version,
}:

let
  pyLib = pkgs.runCommand "curie-zts-runner-pylib" { } ''
    mkdir -p $out
    cp ${./curie_zts_runner.py} $out/curie_zts_runner.py
    cp ${./zts-ratchet.json} $out/zts-ratchet.json
  '';

  runner = pkgs.writeShellScriptBin "curie-zts-runner" ''
    export CURIE_OPENZFS_SRC="''${CURIE_OPENZFS_SRC:-${zfsSrc}}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_zts_runner.py \
      --openzfs-version "${openzfsVersion}" \
      "$@"
  '';
in
{
  curie-zts-runner = runner;
  zts-ratchet-json = "${pyLib}/zts-ratchet.json";
}
