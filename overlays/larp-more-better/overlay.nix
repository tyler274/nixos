# LARP More Better (Windows x64 runtime for Xbox Series GDK titles), run under
# Wine. Not in nixpkgs. Bump with `nix run .#update-larp-more-better`, then
# rebuild.
#
# `wine64` comes from `prev` (the host's Wine, with Cyrene's overlays) so this
# overlay adds no Wine build of its own; the release is x86_64-only, so the
# 64-bit Wine build is enough. Only the small release and the vkd3d-proton
# DLLs are fetched. Everything else comes from uncustomized nixpkgs, so the
# caches serve it.
final: prev:
let
  cacheablePkgs = import prev.path {
    system = prev.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };
  lmbPkgs = cacheablePkgs.callPackage ./package.nix { wine = prev.wine64; };
in
{
  inherit (lmbPkgs) larp-more-better larp-more-better-release;

  update-larp-more-better = cacheablePkgs.writeShellApplication {
    name = "update-larp-more-better";
    runtimeInputs = with cacheablePkgs; [
      curl
      jq
      nix
      coreutils
    ];
    text = builtins.readFile ./update.sh;
  };
}
