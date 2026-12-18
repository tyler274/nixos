# Unified Curie assurance gate (`.#curie-assurance-gate`, TYL-356).
#
# Runs every domain oracle in `oracles` and prints one JSON verdict per oracle
# plus an overall verdict. Each binary can be overridden with the
# `CURIE_ASSURANCE_<NAME>_BIN` variable that `--list` reports.
{
  lib,
  pkgs,
  oracles,
}:

let
  envName =
    app:
    "CURIE_ASSURANCE_${
      lib.toUpper (lib.replaceStrings [ "-" ] [ "_" ] (lib.removePrefix "curie-" app))
    }_BIN";
  exports = lib.concatStringsSep "\n" (
    lib.mapAttrsToList (
      app: drv: ''export ${envName app}="''${${envName app}:-${drv}/bin/${app}}"''
    ) oracles
  );
  runner = pkgs.writeShellScriptBin "curie-assurance-gate" ''
    ${exports}
    exec ${pkgs.python3}/bin/python3 -B ${./curie_assurance_gate.py} "$@"
  '';
in
{
  curie-assurance-gate = runner;
}
