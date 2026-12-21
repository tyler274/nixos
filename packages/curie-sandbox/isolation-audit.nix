{ pkgs }:

let
  curie-isolation-audit = pkgs.writeShellScriptBin "curie-isolation-audit" ''
    exec ${pkgs.python3}/bin/python3 -B ${./curie_isolation_audit.py} "$@"
  '';
in
{
  inherit curie-isolation-audit;
}
