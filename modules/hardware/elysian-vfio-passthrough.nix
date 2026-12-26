{
  config,
  lib,
  pkgs,
  ...
}:

# Standalone, opt-in VFIO & USB passthrough policy module for Cyrene cutover
# testing (DAB-1480, M28.6).
#
# Disabled by default. Permanently fail-closed against host-storage PCI IDs
# (144d:a80a, 144d:a80c) and any protected pool (rpool, agents, boot, recovery)
# backing BDF or USB block device. Never stores drive serials.
let
  cfg = config.hardware.elysianVfioPassthrough;

  deniedHostStorageIds = [
    "144d:a80a"
    "144d:a80c"
  ];

  pciIdRegex = "^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$";
  bdfRegex = "^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\\.[0-7]$";

  normalizeId = id: lib.toLower id;

  isValidPciId = id: builtins.match pciIdRegex id != null;
  isDeniedId = id: builtins.elem (normalizeId id) deniedHostStorageIds;
  isValidBdf = bdf: builtins.match bdfRegex bdf != null;

  usbOptInTable = [
    {
      enabled = cfg.usbPassthrough.rtl9210.enable;
      name = "rtl9210";
      id = "0bda:9210";
      backingProtected = cfg.usbPassthrough.rtl9210.backingProtectedStorage;
    }
    {
      enabled = cfg.usbPassthrough.scarlett4i4;
      name = "scarlett-4i4-gen4";
      id = "1235:821a";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.usbAudioAlt;
      name = "usb-audio-alt";
      id = "2972:0047";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.webcamC960;
      name = "emeet-c960";
      id = "328f:00e2";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.upsCyberPower;
      name = "cyberpower-ups";
      id = "0764:0601";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.wifiBtMt7925;
      name = "mt7925-wifi-bt";
      id = "0e8d:0717";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.hidMouse;
      name = "hid-mouse";
      id = "093a:2533";
      backingProtected = false;
    }
    {
      enabled = cfg.usbPassthrough.hidKeyboard;
      name = "hid-keyboard";
      id = "3434:0b60";
      backingProtected = false;
    }
  ];

  enabledUsbEntries = builtins.filter (entry: entry.enabled) usbOptInTable;
  enabledUsbIds = map (entry: entry.id) enabledUsbEntries;

  gpuIds = lib.optionals cfg.gpuVfio.enable (map normalizeId cfg.gpuVfio.pciIds);
  extraIds = map normalizeId cfg.extraVfioPciIds;
  activeVfioPciIds = lib.unique (gpuIds ++ extraIds);

  policyJson = builtins.toJSON {
    schema = "elysian-vfio-passthrough-policy/v1";
    iommuVendor = cfg.iommuVendor;
    deniedHostStorageIds = deniedHostStorageIds;
    hostBackingBdfs = map lib.toLower cfg.hostBackingBdfs;
    activeVfioPciIds = activeVfioPciIds;
    enabledUsbPassthrough = map (e: {
      name = e.name;
      id = e.id;
    }) enabledUsbEntries;
    gpuVfio = {
      enable = cfg.gpuVfio.enable;
      safeRestoreTrap = cfg.gpuVfio.safeRestoreTrap;
      hostRestoreDriver = cfg.gpuVfio.hostRestoreDriver;
      pciIds = gpuIds;
    };
  };

  gpuRestoreScript = pkgs.writeShellApplication {
    name = "elysian-vfio-gpu-restore";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.gnused
    ];
    text = ''
      set -euo pipefail
      DRIVER=${lib.escapeShellArg cfg.gpuVfio.hostRestoreDriver}
      DENY_IDS=(${lib.concatMapStringsSep " " lib.escapeShellArg deniedHostStorageIds})
      HOST_BDFS=(${lib.concatMapStringsSep " " lib.escapeShellArg (map lib.toLower cfg.hostBackingBdfs)})
      DRY_RUN="''${1:-}"

      restore_bdf() {
        local bdf="$1"
        local lc_bdf
        lc_bdf="$(printf '%s' "$bdf" | tr '[:upper:]' '[:lower:]')"
        for blocked in "''${HOST_BDFS[@]}"; do
          if [[ "$lc_bdf" == "$blocked" ]]; then
            echo "refusing to touch host-backing BDF: $lc_bdf" >&2
            exit 1
          fi
        done
        local sys_dev="/sys/bus/pci/devices/$lc_bdf"
        if [[ ! -d "$sys_dev" ]]; then
          echo "skip absent PCI device: $lc_bdf"
          return 0
        fi
        local vendor device id
        vendor="$(tr -d ' \n' < "$sys_dev/vendor" | sed 's/^0x//')"
        device="$(tr -d ' \n' < "$sys_dev/device" | sed 's/^0x//')"
        id="$(printf '%s:%s' "$vendor" "$device" | tr '[:upper:]' '[:lower:]')"
        for denied in "''${DENY_IDS[@]}"; do
          if [[ "$id" == "$denied" ]]; then
            echo "refusing denylisted host-storage PCI ID $id at $lc_bdf" >&2
            exit 1
          fi
        done
        if [[ "$DRY_RUN" == "--dry-run" ]]; then
          echo "would restore $lc_bdf ($id) to host driver $DRIVER"
          return 0
        fi
        if [[ -e "$sys_dev/driver_override" ]]; then
          printf '\n' > "$sys_dev/driver_override"
        fi
        if [[ -e "$sys_dev/driver/unbind" ]]; then
          printf '%s\n' "$lc_bdf" > "$sys_dev/driver/unbind" || true
        fi
        if [[ -e "/sys/bus/pci/drivers/$DRIVER/bind" ]]; then
          printf '%s\n' "$lc_bdf" > "/sys/bus/pci/drivers/$DRIVER/bind" || true
        fi
      }

      ${lib.concatMapStringsSep "\n" (bdf: "restore_bdf ${lib.escapeShellArg bdf}") cfg.gpuVfio.pciBdfs}
    '';
  };
in
{
  options.hardware.elysianVfioPassthrough = {
    enable = lib.mkEnableOption "opt-in VFIO and USB passthrough policy for Elysian cutover lab";

    iommuVendor = lib.mkOption {
      type = lib.types.enum [
        "amd"
        "intel"
      ];
      default = "amd";
      description = "Host IOMMU vendor parameter to enable when passthrough is active.";
    };

    hostBackingBdfs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Host PCI BDFs backing rpool, agents, boot, or recovery (fail-closed denylist).";
    };

    extraVfioPciIds = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional explicitly opted-in PCI VVVV:DDDD IDs for vfio-pci binding.";
    };

    gpuVfio = {
      enable = lib.mkEnableOption "opt-in RTX 4090 (10de:2684 + 10de:22ba) VFIO passthrough";

      pciIds = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "10de:2684"
          "10de:22ba"
        ];
        description = "Paired discrete GPU video and HDMI/DP audio PCI IDs.";
      };

      pciBdfs = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Paired discrete GPU PCI BDFs managed by the safe host restore trap.";
      };

      safeRestoreTrap = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Require a verified host-driver restore trap when GPU VFIO is enabled.";
      };

      hostRestoreDriver = lib.mkOption {
        type = lib.types.str;
        default = "nvidia";
        description = "Host kernel driver to rebind the GPU to on passthrough exit or failure.";
      };
    };

    usbPassthrough = {
      rtl9210 = {
        enable = lib.mkEnableOption "opt-in RTL9210 USB3 NVMe bridge passthrough (0bda:9210)";
        backingProtectedStorage = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "Set true if the RTL9210 bridge backs rpool, agents, boot, or recovery (blocks passthrough).";
        };
      };
      scarlett4i4 = lib.mkEnableOption "opt-in Focusrite Scarlett 4i4 Gen 4 USB audio (1235:821a)";
      usbAudioAlt = lib.mkEnableOption "opt-in secondary USB audio DAC (2972:0047)";
      webcamC960 = lib.mkEnableOption "opt-in EMEET SmartCam C960 webcam (328f:00e2)";
      upsCyberPower = lib.mkEnableOption "opt-in CyberPower UPS HID (0764:0601)";
      wifiBtMt7925 = lib.mkEnableOption "opt-in MediaTek Wi-Fi/BT adapter (0e8d:0717)";
      hidMouse = lib.mkEnableOption "opt-in HID mouse (093a:2533)";
      hidKeyboard = lib.mkEnableOption "opt-in HID keyboard (3434:0b60)";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.all isValidPciId activeVfioPciIds;
        message = "hardware.elysianVfioPassthrough: all PCI IDs must use VVVV:DDDD hex format.";
      }
      {
        assertion = !(builtins.any isDeniedId activeVfioPciIds);
        message = "hardware.elysianVfioPassthrough: host-storage IDs 144d:a80a and 144d:a80c are permanently denylisted.";
      }
      {
        assertion = !(builtins.any isDeniedId enabledUsbIds);
        message = "hardware.elysianVfioPassthrough: USB passthrough cannot include denylisted host-storage IDs.";
      }
      {
        assertion = builtins.all isValidBdf cfg.hostBackingBdfs;
        message = "hardware.elysianVfioPassthrough.hostBackingBdfs entries must use DDDD:BB:DD.F format.";
      }
      {
        assertion = builtins.all isValidBdf cfg.gpuVfio.pciBdfs;
        message = "hardware.elysianVfioPassthrough.gpuVfio.pciBdfs entries must use DDDD:BB:DD.F format.";
      }
      {
        assertion =
          !(builtins.any (
            b: builtins.elem (lib.toLower b) (map lib.toLower cfg.hostBackingBdfs)
          ) cfg.gpuVfio.pciBdfs);
        message = "hardware.elysianVfioPassthrough.gpuVfio.pciBdfs cannot overlap hostBackingBdfs.";
      }
      {
        assertion =
          !cfg.usbPassthrough.rtl9210.enable || !cfg.usbPassthrough.rtl9210.backingProtectedStorage;
        message = "hardware.elysianVfioPassthrough.usbPassthrough.rtl9210 cannot be enabled while backing protected host storage.";
      }
      {
        assertion = !cfg.gpuVfio.enable || cfg.gpuVfio.safeRestoreTrap;
        message = "hardware.elysianVfioPassthrough.gpuVfio.safeRestoreTrap must be true when GPU VFIO is enabled.";
      }
      {
        assertion = !cfg.gpuVfio.enable || (builtins.length cfg.gpuVfio.pciIds >= 2);
        message = "hardware.elysianVfioPassthrough.gpuVfio.pciIds must include both GPU video and HDMI/DP audio functions.";
      }
      {
        assertion =
          !cfg.gpuVfio.enable || (builtins.match "^[A-Za-z0-9_-]+$" cfg.gpuVfio.hostRestoreDriver != null);
        message = "hardware.elysianVfioPassthrough.gpuVfio.hostRestoreDriver must match ^[A-Za-z0-9_-]+$ when GPU VFIO is enabled.";
      }
      {
        assertion = !cfg.gpuVfio.enable || cfg.gpuVfio.pciBdfs != [ ];
        message = "hardware.elysianVfioPassthrough.gpuVfio.pciBdfs must be non-empty when GPU VFIO is enabled.";
      }
    ];

    boot.kernelModules = [
      "vfio"
      "vfio_iommu_type1"
      "vfio_pci"
    ];

    boot.kernelParams = [
      "iommu=pt"
      (if cfg.iommuVendor == "amd" then "amd_iommu=on" else "intel_iommu=on")
    ];

    boot.extraModprobeConfig = lib.mkIf (activeVfioPciIds != [ ]) ''
      options vfio-pci ids=${lib.concatStringsSep "," activeVfioPciIds}
    '';

    environment.etc."elysian-vfio/policy.json" = {
      mode = "0444";
      text = policyJson + "\n";
    };

    environment.systemPackages = lib.mkIf cfg.gpuVfio.enable [ gpuRestoreScript ];
  };
}
