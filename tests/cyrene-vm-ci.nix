# Hosted greeter check only. Keep the full VM's storage assertions and hardware
# overrides; the separate Cyrene evaluation still covers all workstation apps.
let
  vm = import ./cyrene-vm.nix;
in
vm.extendModules {
  modules = [ ({ inputs, lib, ... }: {
    # Keep Plasma activation without the user's SDKs, emulator images and IDEs.
    home-manager.users.luluco = lib.mkForce {
      imports = [ ../modules/home/plasma.nix ];
      home.stateVersion = vm.config.home-manager.users.luluco.home.stateVersion;
    };

    # No GPU or model downloads in the 4 GiB guest.
    nixpkgs.config.cudaSupport = lib.mkForce false;
    services.ollama.enable = lib.mkForce false;
    services.nextjs-ollama-llm-ui.enable = lib.mkForce false;

    # The hosted greeter VM does not mount the host agents ZFS pool.
    services.elyosGithubRunners.enable = lib.mkForce false;
    services.elysianSubhostVm.enable = lib.mkForce false;

    # These modules unconditionally install third-party Windows software.
    disabledModules = [
      "${inputs.self}/modules/nixos/chitubox"
      "${inputs.self}/modules/nixos/xtool-studio"
    ];
    programs.anime-game-launcher.enable = lib.mkForce false;
    programs.anime-games-launcher.enable = lib.mkForce false;
    programs.honkers-railway-launcher.enable = lib.mkForce false;
    programs.honkers-launcher.enable = lib.mkForce false;
    programs.wavey-launcher.enable = lib.mkForce false;
    programs.sleepy-launcher.enable = lib.mkForce false;
    programs.steam.enable = lib.mkForce false;
  }) ];
}
