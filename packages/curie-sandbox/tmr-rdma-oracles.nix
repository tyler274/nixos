# `.#curie-tmr-chaos` (TYL-284) and `.#curie-rdma-oracle` (TYL-290). Both ship
# their matrix, reference model or parsers, and comparator. `run` exits 2
# (BLOCKED) until the Moss guest features they need exist, so no result can
# pass silently. `curie-tmr-chaos conform` checks the reference model against
# `ftmr-trace`, a host build of the `libkernel-ftmr` crate pinned below.
{
  pkgs,
}:

let
  ftmr-trace = pkgs.rustPlatform.buildRustPackage {
    pname = "ftmr-trace";
    version = "0.1.0";
    src = pkgs.lib.fileset.toSource {
      root = ./ftmr-trace;
      fileset = pkgs.lib.fileset.unions [
        ./ftmr-trace/Cargo.toml
        ./ftmr-trace/Cargo.lock
        ./ftmr-trace/src
      ];
    };
    cargoLock = {
      lockFile = ./ftmr-trace/Cargo.lock;
      outputHashes."libkernel-ftmr-0.2.2" = "sha256-9rS59s1zX8bY9yKqec5tjqzQa4+iE+3UYJ7X0Q4Vt2k=";
    };
    meta.mainProgram = "ftmr-trace";
  };

  wrap =
    name: script: env:
    pkgs.writeShellScriptBin name ''
      ${env}
      exec ${pkgs.python3}/bin/python3 -B ${script} "$@"
    '';
in
{
  inherit ftmr-trace;
  curie-tmr-chaos = wrap "curie-tmr-chaos" ./curie_tmr_chaos.py ''
    export FTMR_TRACE="''${FTMR_TRACE:-${pkgs.lib.getExe ftmr-trace}}"
  '';
  curie-rdma-oracle = wrap "curie-rdma-oracle" ./curie_rdma_oracle.py "";
}
