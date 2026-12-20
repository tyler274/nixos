# Cyrene Boot Stage 0 preflight wrapper (`.#cyrene-stage0-preflight`).
{
  pkgs,
  evalCheck,
  elyldToolCheck,
  ovmfTest,
  sproutSrc,
  useSproutDefault,
}:

let
  runner = pkgs.writeShellScriptBin "cyrene-stage0-preflight" ''
    export CYRENE_SPROUT_STATIC_JSON="''${CYRENE_SPROUT_STATIC_JSON:-${evalCheck}/sprout-nixos-static.json}"
    export CYRENE_ELYLD_CHECK="''${CYRENE_ELYLD_CHECK:-${elyldToolCheck}}"
    export CYRENE_SPROUT_SRC="''${CYRENE_SPROUT_SRC:-${sproutSrc}}"
    export CYRENE_SPROUT_OVMF_BIN="''${CYRENE_SPROUT_OVMF_BIN:-${ovmfTest}/bin/cyrene-sprout-ovmf-test}"
    export CYRENE_USE_SPROUT_DEFAULT="''${CYRENE_USE_SPROUT_DEFAULT:-${if useSproutDefault then "true" else "false"}}"
    exec ${pkgs.python3}/bin/python3 -B ${./cyrene_stage0_preflight.py} "$@"
  '';
in
{
  cyrene-stage0-preflight = runner;
}
