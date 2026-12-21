# Headless Firecracker/QEMU live Sovereign Network oracle
# (`.#curie-net-oracle`, DAB-522, DAB-523, DAB-524, DAB-525, DAB-245).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-net-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_net_oracle.py} $out/curie_net_oracle.py
    cp ${./net_oracle_guest.py} $out/net_oracle_guest.py
  '';

  extraBins = [
    curieFirecracker
    pkgs.python3
    pkgs.coreutils
  ];

  runner = pkgs.writeShellScriptBin "curie-net-oracle" ''
    export PATH="${lib.makeBinPath extraBins}:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    export CURIE_NET_ORACLE_GUEST_SCRIPT="''${CURIE_NET_ORACLE_GUEST_SCRIPT:-${pyLib}/net_oracle_guest.py}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_net_oracle.py "$@"
  '';
in
{
  curie-net-oracle = runner;
  curie-net-oracle-pylib = pyLib;
}
