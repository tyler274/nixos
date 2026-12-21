# 6-suite CUDA SDK & Linux v7.4 A/B performance oracle
# (`.#curie-cuda-oracle`, DAB-607).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-cuda-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_cuda_oracle.py} $out/curie_cuda_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-cuda-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_cuda_oracle.py "$@"
  '';
in
{
  curie-cuda-oracle = runner;
  curie-cuda-oracle-pylib = pyLib;
}
