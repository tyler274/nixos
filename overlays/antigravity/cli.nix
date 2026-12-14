# nixpkgs' pkgs/by-name/an/antigravity-cli/package.nix (Linux only), with the
# version and sources read from sources.json.
{
  lib,
  stdenvNoCC,
  fetchurl,
  autoPatchelfHook,
  versionCheckHook,
}:

let
  pin = (lib.importJSON ./sources.json).cli;
  system = stdenvNoCC.hostPlatform.system;
  source = pin.sources.${system} or (throw "antigravity-cli: unsupported system ${system}");
in
stdenvNoCC.mkDerivation {
  pname = "antigravity-cli";
  inherit (pin) version;

  strictDeps = true;
  __structuredAttrs = true;

  src = fetchurl { inherit (source) url hash; };

  sourceRoot = ".";

  nativeBuildInputs = lib.optionals stdenvNoCC.hostPlatform.isElf [ autoPatchelfHook ];

  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall

    install -Dm755 antigravity $out/bin/agy

    runHook postInstall
  '';

  nativeInstallCheckInputs = [ versionCheckHook ];
  doInstallCheck = true;

  meta = {
    description = "Google's Go-based terminal user interface (TUI) agent client";
    homepage = "https://antigravity.google";
    changelog = "https://antigravity.google/changelog";
    license = lib.licenses.unfree;
    platforms = lib.attrNames pin.sources;
    mainProgram = "agy";
    sourceProvenance = with lib.sourceTypes; [ binaryNativeCode ];
  };
}
