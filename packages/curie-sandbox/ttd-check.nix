# Fail-closed MOSSTRC1 & Chrome/Perfetto JSON validator (`.#curie-ttd-check`, M7.6/M7.7).
{ pkgs }:

let
  runner = pkgs.writeShellScriptBin "curie-ttd-check" ''
    exec ${pkgs.python3}/bin/python3 -B ${./curie_ttd_check.py} "$@"
  '';
in
{
  curie-ttd-check = runner;
}
