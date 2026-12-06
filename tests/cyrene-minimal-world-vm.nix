# CyreneMinimal world-rebuild VM: genuine -march=znver5 + ElyLD + ElyMalloc
# NixOS build (glibc, Linux 7.3 + ZFS module, systemd/initrd, core userspace)
# with virtual hardware for fast QEMU/KVM boot & strict verification.
{
  worldRebuild ? true,
  znver5 ? true,
}:
let
  flake = builtins.getFlake (toString ../.);
  host = flake.nixosConfigurations.CyreneMinimal;
in
host.extendModules {
  modules = [
    ../hosts/cyrene/world-rebuild.nix
    (
      { lib, modulesPath, ... }:
      {
        imports = [ (modulesPath + "/virtualisation/qemu-vm.nix") ];
        cyrene.worldRebuild = {
          enable = lib.mkForce worldRebuild;
          useCcache = lib.mkForce false;
        };
        nixpkgs.hostPlatform = lib.mkIf (worldRebuild && !znver5) (lib.mkForce "x86_64-linux");
        virtualisation = {
          memorySize = 2048;
          cores = 2;
          diskSize = 4096;
          graphics = false;
        };
        boot.zfs.requestEncryptionCredentials = lib.mkForce false;
        boot.zswap.enable = lib.mkForce false;
        boot.kernel.sysctl."vm.min_free_kbytes" = lib.mkForce 65536;
        services.smartd.enable = lib.mkForce false;
        power.ups.enable = lib.mkForce false;
        # Allow qemu-guest-agent for deterministic host-driven checks.
        services.qemuGuest.enable = true;
        boot.kernelParams = lib.mkAfter [ "console=ttyS0,115200" ];
        # world-rebuild.nix adds elyld-ld to home-manager.users.luluco.
        home-manager.users.luluco.home.stateVersion = "25.11";
      }
    )
  ];
}
