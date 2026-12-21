# Reusable flashable hybrid UEFI Live USB image for Cyrene rescue/install
# and optional Elysia + Sprout demo staging (DAB-453, M6.9a).
#
# Built on nixpkgs' `installer/cd-dvd/installation-cd-minimal.nix`, so it
# inherits hybrid BIOS+UEFI ISO generation (`makeEfiBootable` + `makeUsbBootable`),
# passwordless live `nixos`/`root` console autologin, and `config.lib.isoFileSystems`.
# Keep the cached default kernel rather than Cyrene's custom/latest-ZFS selection
# so ISO builds stay reproducible and fast.
{
  config,
  lib,
  modulesPath,
  pkgs,
  ...
}:

let
  cfg = config.cyrene.liveUsb;
  demoEfi = if cfg.elysiaDemoEfi != null then cfg.elysiaDemoEfi else cfg.mossDemoEfi;
  demoTitle =
    if cfg.elysiaDemoTitle != "Elysia Kernel Demo (x86_64 EFI)" then
      cfg.elysiaDemoTitle
    else if cfg.mossDemoTitle != "Elysia Kernel Demo (x86_64 EFI)" then
      cfg.mossDemoTitle
    else
      cfg.elysiaDemoTitle;
in
{
  imports = [
    "${modulesPath}/installer/cd-dvd/installation-cd-minimal.nix"
  ];

  options.cyrene.liveUsb = {
    elysiaDemoEfi = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        Optional path to a built Elysia + Sprout demo `.efi` binary to stage on
        the live ISO at `/EFI/elysia/elysia-demo.efi`.

        Note: nixpkgs' `iso-image.nix` keeps the El Torito FAT image (`efi.img`)
        internal, so this option stages the binary under the ISO9660
        `/EFI/elysia/` directory (alongside `/EFI/elysia/README.txt`) for
        UEFI Shell / GRUB `chainloader` invocation or copying onto a FAT32 ESP.
      '';
    };

    elysiaDemoTitle = lib.mkOption {
      type = lib.types.str;
      default = "Elysia Kernel Demo (x86_64 EFI)";
      description = ''
        Display title recorded in `/EFI/elysia/README.txt` when
        `cyrene.liveUsb.elysiaDemoEfi` is set.
      '';
    };

    mossDemoEfi = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        Legacy alias for `cyrene.liveUsb.elysiaDemoEfi`. Stages the demo `.efi`
        binary on the live ISO at `/EFI/moss/moss-demo.efi` when set.
      '';
    };

    mossDemoTitle = lib.mkOption {
      type = lib.types.str;
      default = "Elysia Kernel Demo (x86_64 EFI)";
      description = ''
        Legacy alias for `cyrene.liveUsb.elysiaDemoTitle`.
      '';
    };
  };

  config = {
    networking = {
      hostName = lib.mkDefault "cyrene-live";
      # Deterministic live-USB ZFS hostId that never collides with Cyrene's
      # installed hostId (`69e5e3ea`). Always pass `-f` when importing an
      # existing pool from rescue media.
      hostId = "c0de1001";
      networkmanager = {
        enable = true;
        wifi.backend = "iwd";
      };
      wireless.iwd.enable = true;
    };

    isoImage = {
      edition = lib.mkOverride 400 "cyrene-live";
      volumeID = lib.mkDefault "CYRENE_LIVE";
      makeEfiBootable = true;
      makeUsbBootable = true;
      contents =
        lib.optionals (cfg.elysiaDemoEfi != null) [
          {
            source = cfg.elysiaDemoEfi;
            target = "/EFI/elysia/elysia-demo.efi";
          }
          {
            source = pkgs.writeText "elysia-demo-readme.txt" ''
              ${demoTitle}

              Staged path on this ISO: /EFI/elysia/elysia-demo.efi

              From a UEFI Shell or GRUB command line, chainload this binary to
              trial the Elysia + Sprout demo profile without touching local disks.
              Alternatively, copy it onto a FAT32 EFI System Partition.
            '';
            target = "/EFI/elysia/README.txt";
          }
        ]
        ++ lib.optionals (cfg.elysiaDemoEfi == null && demoEfi != null) [
          {
            source = demoEfi;
            target = "/EFI/moss/moss-demo.efi";
          }
          {
            source = pkgs.writeText "elysia-demo-readme.txt" ''
              ${demoTitle}

              Staged path on this ISO: /EFI/moss/moss-demo.efi

              From a UEFI Shell or GRUB command line, chainload this binary to
              trial the Elysia + Sprout demo profile without touching local disks.
              Alternatively, copy it onto a FAT32 EFI System Partition.
            '';
            target = "/EFI/moss/README.txt";
          }
        ];
    };

    boot = {
      supportedFilesystems = [
        "zfs"
        "vfat"
        "xfs"
        "btrfs"
        "ext4"
      ];
      zfs.forceImportRoot = true;

      # Deadlock-free high-memory-pressure swap tuning (M6.9 §3).
      # Live media intentionally has no backing swap partition by default; once
      # the operator enables an encrypted raw/RAID1 swap partition, zswap uses
      # zstd/zsmalloc while swappiness=10 avoids racing OpenZFS ARC reclaim.
      # Never use ZVOL swap by default.
      zswap = {
        enable = true;
        # Live media has no fixed swapDevices entry; swap is attached
        # dynamically (for example, an encrypted raw/RAID1 partition).
        dynamicSwap = true;
        compressor = "zstd";
        zpool = "zsmalloc";
        maxPoolPercent = 25;
      };
      kernel.sysctl."vm.swappiness" = 10;
    };

    hardware = {
      enableRedistributableFirmware = true;
      firmware = [ pkgs.linux-firmware ];
    };

    services.openssh = {
      enable = true;
      settings.PermitRootLogin = lib.mkDefault "yes";
    };

    environment.systemPackages = with pkgs; [
      nixos-install-tools
      zfs
      cryptsetup
      mdadm
      parted
      gptfdisk
      sbctl
      nvme-cli
      smartmontools
      git
      curl
      tmux
      ripgrep
    ];
  };
}
