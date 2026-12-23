# VODKA (Xbox Series compatibility layer launcher). Not in nixpkgs. Bump with
# `nix run .#update-vodka`, then rebuild. Instantiated against uncustomized
# nixpkgs (like snapmaker-orca) so the FHS env's GTK/WebKit stack hits Hydra.
final: prev:
let
  cacheablePkgs = import prev.path {
    system = prev.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };
  # withShaderCompiler fetches Microsoft's d3dcompiler_47.dll (Windows SDK);
  # set false to opt out and supply the DLL in the Proton prefix instead.
  vodkaPkgs = cacheablePkgs.callPackages ./package.nix { withShaderCompiler = true; };
in
{
  inherit (vodkaPkgs) vodka vodka-fhs vodka-release;
  update-vodka = prev.writeShellApplication {
    name = "update-vodka";
    runtimeInputs = with prev; [
      curl
      jq
      coreutils
      gawk
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
