# ViceLauncher 3 (native Rust/GpUI launcher for public GTA VI PC port
# projects). Not in nixpkgs. Bump with `nix run .#update-vicelauncher`, then
# rebuild.
#
# Instantiated against uncustomized nixpkgs (like vodka and nvbroadcast) so the
# multi-arch FHS runtime, X11/Wayland/Vulkan libraries, and port-setup toolchain
# hit the binary caches instead of a znver5 rebuild.
final: prev:
let
  cacheablePkgs = import prev.path {
    system = prev.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };
  vicelauncherPkgs = cacheablePkgs.callPackages ./package.nix { };
in
{
  inherit (vicelauncherPkgs) vicelauncher vicelauncher-fhs vicelauncher-release;

  update-vicelauncher = cacheablePkgs.writeShellApplication {
    name = "update-vicelauncher";
    runtimeInputs = with cacheablePkgs; [
      coreutils
      curl
      jq
      nix
    ];
    text = builtins.readFile ./update.sh;
  };
}
