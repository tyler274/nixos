# Blood compiler (anomalyco/blood). Not in nixpkgs; package.nix unpacks the
# official prebuilt Linux release tarballs and wraps them with Clang and LLD.
# Only sources.json changes on update. Bump with `nix run .#update-blood`.
final: prev: {
  blood = prev.callPackage ./package.nix { };

  update-blood = prev.writeShellApplication {
    name = "update-blood";
    runtimeInputs = with prev; [
      curl
      gawk
      jq
      coreutils
      gnugrep
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
