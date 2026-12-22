{
  config,
  lib,
  inputs,
  ...
}:

# Opt-in Cyrene bootloader switchover from Lanzaboote to PhiLia093 (derived from Edera Sprout; TYL-155).
#
# Safety gate:
#   `cyrene.boot.usePhiLia093` (legacy alias `cyrene.boot.useSprout`) defaults
#   to `false` so Cyrene's bare-metal boot remains on Lanzaboote
#   (`hosts/cyrene/zfs/boot.nix`) until the owner explicitly flips the switch
#   and activates it.
#
# Rollback plan (preserves prior Lanzaboote EFI entry in NVRAM):
#   1. Before switching, snapshot `rpool/nixos/root` and record `efibootmgr -v`.
#      Note Lanzaboote's existing NVRAM BootXXXX entry (`\EFI\systemd\systemd-bootx64.efi`).
#   2. `philia093-nixos-tool install` (compat `sprout-nixos-tool`) installs
#      PhiLia093 at `\EFI\sprout\sproutx64.efi` (and fallback `\EFI\BOOT\BOOTX64.EFI`)
#      while leaving non-PhiLia093 ESP files such as `\EFI\systemd\systemd-bootx64.efi`
#      untouched and registering a separate NVRAM entry rather than deleting
#      Lanzaboote's entry.
#   3. Trial first with `nixos-rebuild boot --flake ~/code/nixos#Cyrene --sudo`
#      and a one-shot `sudo efibootmgr --bootnext <PhiLia093BootNum>` reboot.
#   4. To roll back, either reboot (clearing BootNext) or pick the prior
#      Lanzaboote entry from the firmware boot menu, then set
#      `cyrene.boot.usePhiLia093 = false;` and run `nixos-rebuild switch --sudo`.
#
# See `docs/cyrene-philia093-switchover.md` for the complete runbook.
let
  cfg = config.cyrene.boot;
  philiaCfg = cfg.philia093;
in
{
  imports = [
    (lib.mkRenamedOptionModule
      [
        "cyrene"
        "boot"
        "useSprout"
      ]
      [
        "cyrene"
        "boot"
        "usePhiLia093"
      ]
    )
    (lib.mkRenamedOptionModule
      [
        "cyrene"
        "boot"
        "sprout"
      ]
      [
        "cyrene"
        "boot"
        "philia093"
      ]
    )
  ];

  options.cyrene.boot = {
    usePhiLia093 = lib.mkEnableOption ''
      PhiLia093 UEFI bootloader (derived from Edera Sprout) on Cyrene in place
      of Lanzaboote (opt-in; keep false until bare-metal switchover is
      explicitly approved by the owner)
    '';

    philia093 = {
      package = lib.mkOption {
        type = lib.types.nullOr lib.types.package;
        default = null;
        description = ''
          Package providing `share/philia093/philia093-x86_64.efi` (ignored when
          `cyrene.boot.philia093.efiBinaryPath` is set).
        '';
      };

      efiBinaryPath = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          Direct path to a built `philia093.efi` binary for Cyrene (`x86_64-unknown-uefi`).
        '';
      };

      pkiBundle = lib.mkOption {
        type = lib.types.str;
        default = "/var/lib/sbctl";
        description = ''
          Secure Boot key store shared with `sbctl` (matches `boot.lanzaboote.pkiBundle`
          so switching bootloaders reuses Cyrene's enrolled PK/KEK/db keys).
        '';
      };

      configurationLimit = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = 20;
        description = "Maximum NixOS generations retained on the ESP (matches Cyrene's Lanzaboote limit).";
      };

      menuStyle = lib.mkOption {
        type = lib.types.nullOr (
          lib.types.enum [
            "basic"
            "simple"
            "graphical"
          ]
        );
        default = "simple";
        description = "Boot menu style written to `philia093.toml`.";
      };

      blsStrictMode = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Enable strict BLS / systemd-boot compatibility mode in PhiLia093.";
      };

      drivers = lib.mkOption {
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              path = lib.mkOption {
                type = lib.types.path;
                description = "Path to an unsigned UEFI driver `.efi` binary to sign and load.";
              };
              provides = lib.mkOption {
                type = lib.types.nullOr (
                  lib.types.enum [
                    "any"
                    "filesystems"
                  ]
                );
                default = null;
                description = "Driver controller reconnection scope.";
              };
            };
          }
        );
        default = { };
        description = "UEFI drivers forwarded to `boot.philia093.drivers`.";
      };

      extraProfiles = lib.mkOption {
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              kind = lib.mkOption {
                type = lib.types.enum [
                  "efi"
                  "linux-uki"
                  "elysia"
                  "moss"
                  "rescue"
                ];
                default = "efi";
                description = "Profile kind forwarded to PhiLia093 (`efi`, `linux-uki`, `elysia`, `rescue`; legacy alias `moss`).";
              };
              title = lib.mkOption {
                type = lib.types.str;
                description = "Display title in PhiLia093's boot menu.";
              };
              efiBinary = lib.mkOption {
                type = lib.types.path;
                description = "Signed/signable PE/EFI binary or UKI (e.g. Elysia kernel x86_64 EFI stub).";
              };
              sortKey = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "Optional BLS sort key.";
              };
              options = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "Load options passed to the chainloaded EFI binary.";
              };
              initrd = lib.mkOption {
                type = lib.types.nullOr lib.types.path;
                default = null;
                description = "Optional initrd file copied to the ESP for this profile.";
              };
              devicetree = lib.mkOption {
                type = lib.types.nullOr lib.types.path;
                default = null;
                description = "Optional devicetree blob (ignored under Secure Boot).";
              };
            };
          }
        );
        default = {
          elysia = {
            kind = "elysia";
            title = "Elysia Kernel (x86_64)";
            efiBinary = "${inputs.elysia.packages.x86_64-linux.elysia-uefi}/share/elysia/elysia-x86_64.efi";
            sortKey = "elysia";
            options = [ "console=ttyS0" ];
          };
        };
        description = ''
          Additional signed boot profiles installed alongside Cyrene's NixOS Linux
          generations (defaults to `extraProfiles.elysia` pointing at `inputs.elysia`'s
          `elysia-uefi` output for dual-kernel boot when `usePhiLia093 = true`).
        '';
      };

      settings = lib.mkOption {
        type = lib.types.attrs;
        default = { };
        description = "Additional configuration tables merged into generated `philia093.toml`.";
      };
    };
  };

  config = lib.mkIf cfg.usePhiLia093 {
    # Explicitly disable Lanzaboote so only PhiLia093 owns `system.build.installBootLoader`.
    boot.lanzaboote.enable = lib.mkForce false;

    boot.philia093 = {
      enable = true;
      pkiBundle = philiaCfg.pkiBundle;
      configurationLimit = philiaCfg.configurationLimit;
      menuStyle = philiaCfg.menuStyle;
      blsStrictMode = philiaCfg.blsStrictMode;
      package = lib.mkIf (philiaCfg.package != null) philiaCfg.package;
      efiBinaryPath = lib.mkIf (philiaCfg.efiBinaryPath != null) philiaCfg.efiBinaryPath;
      drivers = philiaCfg.drivers;
      extraProfiles = philiaCfg.extraProfiles;
      settings = philiaCfg.settings;
    };
  };
}
