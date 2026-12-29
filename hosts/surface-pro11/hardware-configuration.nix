# Placeholder hardware configuration for Microsoft Surface Pro 11 (X1E80100, denali-oled).
#
# TODO: replace this stub with the output of
#   nixos-generate-config --show-hardware-config
# captured on the device during installation.
{ lib, modulesPath, ... }:
{
  imports = [
    (modulesPath + "/installer/scan/not-detected.nix")
  ];

  nixpkgs.hostPlatform = lib.mkDefault "aarch64-linux";

  fileSystems."/" = lib.mkDefault {
    device = "/dev/disk/by-label/PLACEHOLDER";
    fsType = "ext4";
  };
  fileSystems."/boot" = lib.mkDefault {
    device = "/dev/disk/by-label/BOOT-PLACEHOLDER";
    fsType = "vfat";
  };
}
