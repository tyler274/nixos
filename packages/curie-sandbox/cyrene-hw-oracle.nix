# Cyrene hardware matrix & source-coverage oracle (`.#curie-cyrene-hw-oracle`, DAB-215).
{
  lib,
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-cyrene-hw-oracle-pylib" { } ''
    mkdir -p "$out"
    cp ${./curie_cyrene_hw_oracle.py} "$out/curie_cyrene_hw_oracle.py"
  '';

  runner = pkgs.writeShellScriptBin "curie-cyrene-hw-oracle" ''
    export PATH="${lib.makeBinPath [ pkgs.qemu_kvm pkgs.swtpm pkgs.python3 pkgs.coreutils ]}:$PATH"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_cyrene_hw_oracle.py "$@"
  '';
in
{
  curie-cyrene-hw-oracle = runner;
}
