# Rootless Elysia OCI, ZFS lease, CDI, and escape-check oracle
# (`.#curie-oci-oracle`, DAB-605 / M8.7f).
{
  lib,
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-oci-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_oci_oracle.py} $out/curie_oci_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-oci-oracle" ''
    export PATH="${
      lib.makeBinPath [
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_oci_oracle.py "$@"
  '';
in
{
  curie-oci-oracle = runner;
  curie-oci-oracle-pylib = pyLib;
}
