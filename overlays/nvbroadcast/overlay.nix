# NV Broadcast (unofficial NVIDIA Broadcast for Linux). Not in nixpkgs. Bump
# with `nix run .#update-nvbroadcast`, then rebuild.
#
# Instantiated against uncustomized nixpkgs (like vodka and snapmaker-orca) so
# the GTK4/GStreamer stack and the pinned wheels hit the binary caches instead
# of a znver5 world rebuild.
final: prev:
let
  cacheablePkgs = import prev.path {
    system = prev.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };
in
{
  nvbroadcast = cacheablePkgs.callPackage ./package.nix { };

  update-nvbroadcast = cacheablePkgs.writeShellApplication {
    name = "update-nvbroadcast";
    runtimeInputs = with cacheablePkgs; [
      bash
      coreutils
      curl
      jq
      nix
      python313
      python313Packages.pip
    ];
    text = builtins.readFile ./update.sh;
  };
}
