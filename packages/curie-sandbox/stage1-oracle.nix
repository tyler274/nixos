# Unified Stage 1 boot-chain oracle (`.#curie-stage1-oracle`,
# DAB-215 / DAB-457 / DAB-632).
{
  pkgs,
  stage0Preflight,
  useSproutDefault,
}:

let
  pyLib = pkgs.runCommand "curie-stage1-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_stage1_oracle.py} $out/curie_stage1_oracle.py
    cp ${./cyrene_stage1_preflight.py} $out/cyrene_stage1_preflight.py
  '';

  runner = pkgs.writeShellScriptBin "curie-stage1-oracle" ''
    export CYRENE_STAGE0_PREFLIGHT_BIN="''${CYRENE_STAGE0_PREFLIGHT_BIN:-${stage0Preflight}/bin/cyrene-stage0-preflight}"
    export CYRENE_USE_SPROUT_DEFAULT="''${CYRENE_USE_SPROUT_DEFAULT:-${if useSproutDefault then "true" else "false"}}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_stage1_oracle.py "$@"
  '';
in
{
  curie-stage1-oracle = runner;
  curie-stage1-oracle-pylib = pyLib;
}
