# T3 Code pinned ahead of nixos-unstable. package.nix unpacks the official
# Linux .deb; only sources.json changes on update. Bump with
# `nix run .#update-t3code`, then rebuild.
#
# The pin applies only while it is newer than nixpkgs, so once nixpkgs
# catches up the overlay falls through instead of downgrading. Drop this
# overlay if nixpkgs keeps up on its own.
final: prev:
let
  inherit (prev) lib;
  newer = ours: theirs: if lib.versionOlder theirs.version ours.version then ours else theirs;
in
{
  t3code = newer (prev.callPackage ./package.nix { }) prev.t3code;

  update-t3code = prev.writeShellApplication {
    name = "update-t3code";
    runtimeInputs = with prev; [
      curl
      jq
      coreutils
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
