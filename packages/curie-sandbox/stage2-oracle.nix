# Headless QEMU + OVMF + swtpm Stage 2 networked workstation oracle
# (`.#curie-stage2-oracle`, DAB-659).
{
  lib,
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-stage2-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_stage2_oracle.py} $out/curie_stage2_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-stage2-oracle" ''
    export PATH="${
      lib.makeBinPath [
        pkgs.qemu_kvm
        pkgs.swtpm
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_QEMU_BIN="''${CURIE_QEMU_BIN:-${pkgs.qemu_kvm}/bin/qemu-system-x86_64}"
    export CURIE_SWTPM_BIN="''${CURIE_SWTPM_BIN:-${pkgs.swtpm}/bin/swtpm}"
    export OVMF_CODE_PATH="''${OVMF_CODE_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_CODE.fd}"
    export OVMF_VARS_PATH="''${OVMF_VARS_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_VARS.fd}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_stage2_oracle.py "$@"
  '';
in
{
  curie-stage2-oracle = runner;
  curie-stage2-oracle-pylib = pyLib;
}
