# Automated verification derivations for Cyrene's opt-in Sprout switchover (TYL-155):
#
#   - `evalCheck`: evaluates Cyrene-shaped NixOS configurations with
#     `cyrene.boot.useSprout = false` (default Lanzaboote) and `= true`
#     (Sprout + ZFS rpool encryption + configurationLimit=20 + extraProfiles.moss),
#     asserting module contracts and exporting the evaluated `sprout-nixos-static.json`.
#   - `elyldToolCheck`: builds `sprout-nixos-tool` from `inputs.sprout` with
#     Cyrene's `elyld-ld` stdenv linker overlay and verifies `Linker: ElyLD ` in `.comment`.
#   - `ovmfTest`: wrapped `cyrene-sprout-ovmf-test` runner that exercises
#     `sprout-nixos-tool` + headless OVMF enforcing Secure Boot + `swtpm` using
#     strictly ephemeral test keys (never touching `/var/lib/sbctl`).
{
  pkgs,
  nixpkgs,
  inputs,
  system ? "x86_64-linux",
}:

let
  lib = nixpkgs.lib;

  dummySproutEfi = pkgs.writeText "dummy-sprout-x86_64.efi" "placeholder-sprout";
  dummyMossEfi = pkgs.writeText "dummy-moss-x86_64.efi" "placeholder-moss";

  mkCyreneBootConfig =
    extraModule:
    nixpkgs.lib.nixosSystem {
      inherit system;
      specialArgs = { inherit inputs; };
      modules = [
        inputs.lanzaboote.nixosModules.lanzaboote
        inputs.sprout.nixosModules.sprout
        ../hosts/cyrene/zfs/sprout.nix
        (
          { config, lib, ... }:
          {
            fileSystems."/" = {
              device = "rpool/nixos/root";
              fsType = "zfs";
            };
            fileSystems."/boot" = {
              device = "/dev/disk/by-label/EFI";
              fsType = "vfat";
            };
            networking.hostId = "69e5e3ea";
            boot.supportedFilesystems = [ "zfs" ];
            boot.initrd.supportedFilesystems = [ "zfs" ];
            boot.zfs.forceImportRoot = true;
            boot.zfs.requestEncryptionCredentials = [ "rpool" ];
            boot.kernelParams = [ "console=tty1" ];
            boot.loader = {
              efi = {
                efiSysMountPoint = "/boot";
                canTouchEfiVariables = true;
              };
              systemd-boot = {
                enable = lib.mkForce false;
                configurationLimit = 20;
              };
            };
            boot.lanzaboote = {
              enable = lib.mkDefault (!config.cyrene.boot.useSprout);
              pkiBundle = "/var/lib/sbctl";
            };
            system.stateVersion = "25.11";
          }
        )
        extraModule
      ];
    };

  defaultOffSystem = mkCyreneBootConfig { };

  sproutEnabledSystem = mkCyreneBootConfig {
    cyrene.boot = {
      useSprout = true;
      sprout = {
        efiBinaryPath = dummySproutEfi;
        pkiBundle = "/var/lib/sbctl";
        configurationLimit = 20;
        menuStyle = "simple";
        extraProfiles.moss = {
          title = "Moss Kernel (x86_64)";
          efiBinary = dummyMossEfi;
          sortKey = "moss";
          options = [ "console=ttyS0" ];
        };
      };
    };
  };

  evalCheck =
    assert defaultOffSystem.config.cyrene.boot.useSprout == false;
    assert defaultOffSystem.config.boot.lanzaboote.enable == true;
    assert defaultOffSystem.config.boot.sprout.enable == false;
    assert sproutEnabledSystem.config.cyrene.boot.useSprout == true;
    assert sproutEnabledSystem.config.boot.lanzaboote.enable == false;
    assert sproutEnabledSystem.config.boot.sprout.enable == true;
    assert sproutEnabledSystem.config.boot.loader.systemd-boot.enable == false;
    assert sproutEnabledSystem.config.boot.sprout.pkiBundle == "/var/lib/sbctl";
    assert sproutEnabledSystem.config.boot.sprout.configurationLimit == 20;
    assert sproutEnabledSystem.config.boot.sprout.menuStyle == "simple";
    assert sproutEnabledSystem.config.boot.zfs.forceImportRoot == true;
    assert sproutEnabledSystem.config.boot.zfs.requestEncryptionCredentials == [ "rpool" ];
    assert sproutEnabledSystem.config.boot.sprout.extraProfiles ? moss;
    pkgs.runCommand "cyrene-sprout-eval-check"
      {
        nativeBuildInputs = [ pkgs.python3 ];
      }
      ''
        mkdir -p "$out"
        installer="${sproutEnabledSystem.config.system.build.installBootLoader}"
        test -x "$installer"
        python3 - "$installer" "$out/sprout-nixos-static.json" <<'PY'
        import json
        from pathlib import Path
        import re
        import shutil
        import sys

        installer_text = Path(sys.argv[1]).read_text(encoding="utf-8")
        m = re.search(r"(/nix/store/[a-z0-9]+-sprout-nixos-static\.json)", installer_text)
        assert m, "Could not locate sprout-nixos-static.json reference in installBootLoader"
        static_path = Path(m.group(1))
        data = json.loads(static_path.read_text(encoding="utf-8"))
        assert data["arch"] == "x86_64", data
        assert data["configuration_limit"] == 20, data
        assert data["menu_style"] == "simple", data
        profiles = {p["id"]: p for p in data["extra_profiles"]}
        assert "moss" in profiles, data
        assert profiles["moss"]["title"] == "Moss Kernel (x86_64)", profiles["moss"]
        assert profiles["moss"]["options"] == ["console=ttyS0"], profiles["moss"]
        shutil.copyfile(static_path, sys.argv[2])
        print("PASS: Cyrene-shaped Sprout NixOS evaluation + static manifest verified")
        PY
      '';

  # Verify sprout-nixos-tool builds, passes tests, and links cleanly under
  # ElyLD (`inputs.elyld.overlays.default` -> `elyld-ld` setup-hook).
  pkgsWithElyld = import nixpkgs {
    inherit system;
    config.allowUnfree = true;
    overlays = [
      inputs.elyld.overlays.default
    ];
  };

  sproutNixosToolElyld = pkgsWithElyld.rustPlatform.buildRustPackage {
    pname = "sprout-nixos-tool-elyld";
    version = "0.0.31";
    src = "${inputs.sprout}/crates/nixos-tool";
    cargoLock.lockFile = "${inputs.sprout}/crates/nixos-tool/Cargo.lock";
    nativeBuildInputs = [ pkgsWithElyld.elyld-ld ];
    # Matches Cyrene's modules/nixos/wild.nix collect2 `-B` linker injection.
    NIX_CFLAGS_LINK = "-B${pkgsWithElyld.elyld-ld}/ld-prefix";
    NIX_CFLAGS_LINK_FOR_BUILD = "-B${pkgsWithElyld.elyld-ld}/ld-prefix";
  };

  elyldToolCheck =
    pkgsWithElyld.runCommand "sprout-nixos-tool-elyld-check"
      {
        nativeBuildInputs = [ pkgsWithElyld.binutils-unwrapped ];
      }
      ''
        bin="${sproutNixosToolElyld}/bin/sprout-nixos-tool"
        test -x "$bin"
        "$bin" --help >/dev/null
        readelf -p .comment "$bin" | tee "$out"
        grep -q "Linker: ElyLD " "$out"
      '';

  ovmfTest = pkgs.writeShellScriptBin "cyrene-sprout-ovmf-test" ''
    export PATH="${
      lib.makeBinPath [
        inputs.sprout.packages.${system}.sprout-nixos-tool
        pkgs.python3
        pkgs.python3Packages.virt-firmware
        pkgs.qemu_kvm
        pkgs.swtpm
        pkgs.sbsigntool
        pkgs.sbctl
        pkgs.dosfstools
        pkgs.mtools
        pkgs.parted
        pkgs.openssl
        pkgs.coreutils
      ]
    }:$PATH"
    export CYRENE_SPROUT_STATIC_JSON="''${CYRENE_SPROUT_STATIC_JSON:-${evalCheck}/sprout-nixos-static.json}"
    export OVMF_CODE_PATH="''${OVMF_CODE_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_CODE.fd}"
    export OVMF_VARS_PATH="''${OVMF_VARS_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_VARS.fd}"
    exec ${pkgs.python3}/bin/python3 -B ${./cyrene-sprout-ovmf.py} "$@"
  '';
in
{
  inherit
    evalCheck
    elyldToolCheck
    sproutNixosToolElyld
    ovmfTest
    ;
}
