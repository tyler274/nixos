# Scaffolded NixOS configuration for Microsoft Surface Pro 11 (X1E80100, denali-oled).
#
# TODO: regenerate hardware-configuration.nix with `nixos-generate-config` on
# hardware and pin `system.stateVersion` to the install-time NixOS release.
{
  inputs,
  lib,
  ...
}:
{
  imports = [
    ./hardware-configuration.nix
    inputs.elysian-realm.nixosModules.elysianDevEnv
  ];

  services.elysianDevEnv = {
    enable = true;
    hardwareProfile = "tablet-surface-pro11";
    devUsers = [ "luluco" ];
  };

  networking = {
    hostName = "surface-pro11";
    networkmanager.enable = true;
    nftables.enable = true;
    firewall.enable = true;
  };

  hardware.enableRedistributableFirmware = true;
  hardware.deviceTree.name = lib.mkDefault "qcom/x1e80100-microsoft-denali-oled.dtb";

  boot.loader.systemd-boot.enable = lib.mkDefault true;
  boot.loader.efi.canTouchEfiVariables = lib.mkDefault true;

  users.users.luluco = {
    isNormalUser = true;
    extraGroups = [
      "wheel"
      "networkmanager"
    ];
  };

  system.stateVersion = "25.11";
}
