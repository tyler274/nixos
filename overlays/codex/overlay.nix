# OpenAI Codex CLI pinned ahead of nixos-unstable. package.nix unpacks the
# official prebuilt Linux musl package bundles; only sources.json changes on
# update. Bump with `nix run .#update-codex`, then rebuild.
#
# The pin applies only while it is newer than nixpkgs, so once nixpkgs catches
# up the overlay falls through instead of downgrading. Drop this overlay if
# nixpkgs keeps up on its own.
final: prev:
let
  inherit (prev) lib;
  newer = ours: theirs: if lib.versionOlder theirs.version ours.version then ours else theirs;
in
{
  codex = newer (prev.callPackage ./package.nix { }) prev.codex;

  update-codex = prev.writeShellApplication {
    name = "update-codex";
    runtimeInputs = with prev; [
      curl
      jq
      coreutils
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
