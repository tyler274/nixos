{
  config,
  lib,
  ...
}:

# Opt-in Cyrene bootloader switchover from Lanzaboote to PhiLia093 (fork of
# Edera Sprout, Apache-2.0; legacy option name `useSprout` preserved for
# backward compatibility, TYL-155 / DAB-645).
#
# Safety gate:
#   Both `cyrene.boot.useSprout` and `cyrene.boot.usePhiLia093` default to
#   `false` so Cyrene's bare-metal boot remains on Lanzaboote
#   (`hosts/cyrene/zfs/boot.nix`) until the owner explicitly flips the switch
#   and activates it.
#
# Rollback plan (preserves prior Lanzaboote EFI entry in NVRAM):
#   1. Before switching, snapshot `rpool/nixos/root` and record `efibootmgr -v`.
#      Note Lanzaboote's existing NVRAM BootXXXX entry (`\EFI\systemd\systemd-bootx64.efi`).
#   2. `philia093-nixos-tool` (legacy `sprout-nixos-tool`) installs PhiLia093
#      at `\EFI\philia093\philia093.efi` (with fallback `\EFI\sprout\sproutx64.efi`
#      and `\EFI\BOOT\BOOTX64.EFI`) while leaving non-PhiLia093 ESP files such
#      as `\EFI\systemd\systemd-bootx64.efi` untouched and registering a
#      separate NVRAM entry rather than deleting Lanzaboote's entry.
#   3. Trial first with `nixos-rebuild boot --flake ~/code/nixos#Cyrene --sudo`
#      and a one-shot `sudo efibootmgr --bootnext <PhiLia093BootNum>` reboot.
#   4. To roll back, either reboot (clearing BootNext) or pick the prior
#      Lanzaboote entry from the firmware boot menu, then set
#      `cyrene.boot.useSprout = false;` / `cyrene.boot.usePhiLia093 = false;`
#      and run `nixos-rebuild switch --sudo`.
#
# See `docs/cyrene-philia093-switchover.md` (and legacy
# `docs/cyrene-sprout-switchover.md`) for the complete runbook.
let
  cfg = config.cyrene.boot;
  useAny = cfg.useSprout || cfg.usePhiLia093;
  activeCfg = if cfg.usePhiLia093 then cfg.philia093 else cfg.sprout;
  sproutCfg = cfg.sprout;
  philiaOptions = {
    package = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = ''
        Package providing `share/philia093/philia093-x86_64.efi` (or legacy
        `share/sprout/sprout-x86_64.efi`; ignored when `efiBinaryPath` is set).
      '';
    };

    efiBinaryPath = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        Direct path to a built `philia093.efi` (or legacy `sprout.efi`) binary
        for Cyrene (`x86_64-unknown-uefi`).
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
      description = "Boot menu style written to `philia093.toml` (legacy `sprout.toml`).";
    };

    blsStrictMode = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Enable strict BLS / systemd-boot compatibility mode in PhiLia093 (formerly Sprout).";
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
      description = "UEFI drivers forwarded to the active PhiLia093 / Sprout module.";
    };

    extraProfiles = lib.mkOption {
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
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
      default = { };
      description = ''
        Additional signed boot profiles installed alongside Cyrene's NixOS Linux
        generations (for example, `extraProfiles.elysia` for dual-kernel Elysia boot).
      '';
    };

    settings = lib.mkOption {
      type = lib.types.attrs;
      default = { };
      description = "Additional configuration tables merged into generated `philia093.toml` (legacy `sprout.toml`).";
    };
  };
in
{
  options.cyrene.boot = {
    useSprout = lib.mkEnableOption ''
      legacy alias for PhiLia093 (formerly Sprout) UEFI bootloader on Cyrene in
      place of Lanzaboote (opt-in; keep false until bare-metal switchover is
      explicitly approved by the owner)
    '';

    usePhiLia093 = lib.mkEnableOption ''
      PhiLia093 (fork of Edera Sprout, Apache-2.0) UEFI bootloader on Cyrene in
      place of Lanzaboote (opt-in; keep false until bare-metal switchover is
      explicitly approved by the owner)
    '';

    philia093 = philiaOptions // {
      menuTheme = lib.mkOption {
        type = lib.types.enum [
          "elysia-crystalline"
          "elysia-high-contrast"
          "default"
        ];
        default = "elysia-crystalline";
        description = "Graphical bootmenu theme preset for PhiLia093.";
      };

      highContrast = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Enable WCAG AAA high-contrast rendering in PhiLia093's graphical bootmenu.";
      };
    };

    sprout = philiaOptions;
  };

  config = {
    assertions = [
      {
        assertion = !(cfg.useSprout && cfg.usePhiLia093);
        message = "Enable only one of `cyrene.boot.usePhiLia093` or legacy `cyrene.boot.useSprout` (not both).";
      }
    ];

    # Explicitly disable Lanzaboote so only PhiLia093/Sprout owns `system.build.installBootLoader`.
    boot.lanzaboote.enable = lib.mkIf useAny (lib.mkForce false);

    boot.sprout = lib.mkIf useAny {
      enable = true;
      pkiBundle = activeCfg.pkiBundle;
      configurationLimit = activeCfg.configurationLimit;
      menuStyle = activeCfg.menuStyle;
      blsStrictMode = activeCfg.blsStrictMode;
      package = lib.mkIf (activeCfg.package != null) activeCfg.package;
      efiBinaryPath = lib.mkIf (activeCfg.efiBinaryPath != null) activeCfg.efiBinaryPath;
      drivers = activeCfg.drivers;
      extraProfiles = activeCfg.extraProfiles;
      settings =
        activeCfg.settings
        // lib.optionalAttrs cfg.usePhiLia093 {
          menu.theme = {
            preset = cfg.philia093.menuTheme;
            high-contrast = cfg.philia093.highContrast || cfg.philia093.menuTheme == "elysia-high-contrast";
          };
        };
    };
  };
}
