# Easy Anti-Cheat v2 (`elysian-eac`) readiness oracle
# (`.#curie-eac-oracle`, M7.15 / DAB-625..627).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-eac-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_eac_oracle.py} $out/curie_eac_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-eac-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_eac_oracle.py "$@"
  '';
in
{
  curie-eac-oracle = runner;
  curie-eac-oracle-pylib = pyLib;
}
