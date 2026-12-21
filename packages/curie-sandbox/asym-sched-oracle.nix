# Multi-topology asymmetric scheduler & cpufreq oracle
# (`.#curie-asym-sched-oracle`, M6.10 / DAB-536).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-asym-sched-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_asym_sched_oracle.py} $out/curie_asym_sched_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-asym-sched-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_asym_sched_oracle.py "$@"
  '';
in
{
  curie-asym-sched-oracle = runner;
  curie-asym-sched-oracle-pylib = pyLib;
}
