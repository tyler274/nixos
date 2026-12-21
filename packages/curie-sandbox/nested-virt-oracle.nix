# Headless nested virtualization (L0->L1->L2) & Hyper-V guest tools oracle
# (`.#curie-nested-virt-oracle`, M8.5c / DAB-612).
{
  lib,
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-nested-virt-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_nested_virt_oracle.py} $out/curie_nested_virt_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-nested-virt-oracle" ''
    export PATH="${
      lib.makeBinPath [
        pkgs.qemu_kvm
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_nested_virt_oracle.py "$@"
  '';
in
{
  curie-nested-virt-oracle = runner;
  curie-nested-virt-oracle-pylib = pyLib;
}
