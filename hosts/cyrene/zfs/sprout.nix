{
  config,
  lib,
  inputs,
  ...
}:

# Opt-in Cyrene bootloader switchover from Lanzaboote to Sprout (TYL-155).
#
# Safety gate:
#   `cyrene.boot.useSprout` defaults to `false` so Cyrene's bare-metal boot
#   remains on Lanzaboote (`hosts/cyrene/zfs/boot.nix`) until the owner
#   explicitly flips the switch and activates it.
#
# Rollback plan (preserves prior Lanzaboote EFI entry in NVRAM):
#   1. Before switching, snapshot `rpool/nixos/root` and record `efibootmgr -v`.
#      Note Lanzaboote's existing NVRAM BootXXXX entry (`\EFI\systemd\systemd-bootx64.efi`).
#   2. `sprout-nixos-tool install` installs Sprout at `\EFI\sprout\sproutx64.efi`
#      (and fallback `\EFI\BOOT\BOOTX64.EFI`) while leaving non-Sprout ESP files
#      such as `\EFI\systemd\systemd-bootx64.efi` untouched and registering a
#      separate NVRAM entry rather than deleting Lanzaboote's entry.
#   3. Trial first with `nixos-rebuild boot --flake ~/code/nixos#Cyrene --sudo`
#      and a one-shot `sudo efibootmgr --bootnext <SproutBootNum>` reboot.
#   4. To roll back, either reboot (clearing BootNext) or pick the prior
#      Lanzaboote entry from the firmware boot menu, then set
#      `cyrene.boot.useSprout = false;` and run `nixos-rebuild switch --sudo`.
#
# See `docs/cyrene-sprout-switchover.md` for the complete runbook.
let
  cfg = config.cyrene.boot;
  sproutCfg = cfg.sprout;
in
{
  options.cyrene.boot = {
    useSprout = lib.mkEnableOption ''
      Sprout UEFI bootloader on Cyrene in place of Lanzaboote (opt-in; keep
      false until bare-metal switchover is explicitly approved by the owner)
    '';

    sprout = {
      package = lib.mkOption {
        type = lib.types.nullOr lib.types.package;
        default = null;
        description = ''
          Package providing `share/sprout/sprout-x86_64.efi` (ignored when
          `cyrene.boot.sprout.efiBinaryPath` is set).
        '';
      };

      efiBinaryPath = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          Direct path to a built `sprout.efi` binary for Cyrene (`x86_64-unknown-uefi`).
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
        description = "Boot menu style written to `sprout.toml`.";
      };

      blsStrictMode = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Enable strict BLS / systemd-boot compatibility mode in Sprout.";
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
        description = "UEFI drivers forwarded to `boot.sprout.drivers`.";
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
          `elysia-uefi` output for dual-kernel boot when `useSprout = true`).
        '';
      };

      settings = lib.mkOption {
        type = lib.types.attrs;
        default = { };
        description = "Additional configuration tables merged into generated `sprout.toml`.";
      };
    };
  };

  config = lib.mkIf cfg.useSprout {
    # Explicitly disable Lanzaboote so only PhiLia093 owns `system.build.installBootLoader`.
    boot.lanzaboote.enable = lib.mkForce false;

    boot.philia093 = {
      enable = true;
      pkiBundle = sproutCfg.pkiBundle;
      configurationLimit = sproutCfg.configurationLimit;
      menuStyle = sproutCfg.menuStyle;
      blsStrictMode = sproutCfg.blsStrictMode;
      package = lib.mkIf (sproutCfg.package != null) sproutCfg.package;
      efiBinaryPath = lib.mkIf (sproutCfg.efiBinaryPath != null) sproutCfg.efiBinaryPath;
      drivers = sproutCfg.drivers;
      extraProfiles = sproutCfg.extraProfiles;
      settings = sproutCfg.settings;
    };
  };
}
