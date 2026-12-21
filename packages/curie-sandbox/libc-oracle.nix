# Multi-libc differential harness (`glibc`, `musl`, `eyra`, `elysian-relibc`)
# (`.#curie-libc-oracle`, DAB-616 / M7.14).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-libc-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_libc_oracle.py} $out/curie_libc_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-libc-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_libc_oracle.py "$@"
  '';
in
{
  curie-libc-oracle = runner;
  curie-libc-oracle-pylib = pyLib;
}
