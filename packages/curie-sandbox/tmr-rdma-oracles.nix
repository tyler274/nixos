# Harness scaffolds for `.#curie-tmr-chaos` (TYL-284) and
# `.#curie-rdma-oracle` (TYL-290). Both ship their matrix, reference model or
# parsers, and comparator. `run` exits 2 (BLOCKED) until the Moss guest
# features they need are merged, so no result can pass silently.
{
  pkgs,
}:

let
  wrap =
    name: script:
    pkgs.writeShellScriptBin name ''
      exec ${pkgs.python3}/bin/python3 -B ${script} "$@"
    '';
in
{
  curie-tmr-chaos = wrap "curie-tmr-chaos" ./curie_tmr_chaos.py;
  curie-rdma-oracle = wrap "curie-rdma-oracle" ./curie_rdma_oracle.py;
}
