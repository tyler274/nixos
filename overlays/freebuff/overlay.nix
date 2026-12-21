# Freebuff Desktop. Not in nixpkgs. package.nix unpacks the official Linux
# .deb from CodebuffAI/codebuff-community; only sources.json changes on
# update. Bump with `nix run .#update-freebuff`, then rebuild.
final: prev: {
  freebuff = prev.callPackage ./package.nix { };

  update-freebuff = prev.writeShellApplication {
    name = "update-freebuff";
    runtimeInputs = with prev; [
      curl
      jq
      coreutils
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
