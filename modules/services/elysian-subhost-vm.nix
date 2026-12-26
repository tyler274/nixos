# Opt-in L1 Elysian sub-host lab VM module (DAB-1475, M28.1).
#
# Provides a hardened, default-disabled systemd lifecycle for booting an L1
# Elysian sub-host VM backed strictly by ZFS CoW clones under `agents/elysian/vms`
# (zero `/tmp` or `rpool` disk usage), with:
# - Fail-closed `agents/*` mount verification (`findmnt`) before touching `/agents`.
# - Fail-closed `kvm_amd.nested=1` check for L0 -> L1 -> L2 nested virtualization.
# - Secure Boot (`OVMF` dual-pflash + optional `PhiLia093` EFI bootloader) and
#   emulated TPM 2.0 via `swtpm`.
# - QMP control Unix socket strictly under `/run/elysian-subhost/`.
# - Dedicated unprivileged `elysian-subhost` user with strict systemd sandboxing.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.elysianSubhostVm;

  hasForbiddenSegment =
    p:
    let
      segments = map lib.toLower (lib.splitString "/" p);
    in
    builtins.any (s: s == ".." || s == ".zfs") segments;

  isSafeAbsPath =
    p: p != "" && lib.hasPrefix "/" p && !(lib.hasInfix "\\" p) && !(hasForbiddenSegment p);

  isSafeAgentsPath =
    p: isSafeAbsPath p && lib.hasPrefix "/agents/" p && !(lib.hasPrefix "/agents/.." p);

  isSafeRunPath = p: isSafeAbsPath p && lib.hasPrefix "/run/" p && p != "/run/";

  isSafeAgentsDataset =
    d:
    d != ""
    && lib.hasPrefix "agents/" d
    && !(lib.hasPrefix "rpool" d)
    && !(lib.hasInfix "\\" d)
    && !(hasForbiddenSegment d)
    && builtins.match "[A-Za-z0-9._/-]+" d != null;

  isSafeSnapshotName = s: s != "" && builtins.match "[A-Za-z0-9._-]+" s != null;

  isSafeFileName =
    n:
    n != ""
    && !(lib.hasInfix "/" n)
    && !(lib.hasInfix "\\" n)
    && n != "."
    && n != ".."
    && builtins.match "[A-Za-z0-9._-]+" n != null;

  qmpSocket = "${cfg.runtimeDir}/qmp.sock";
  swtpmSocket = "${cfg.runtimeDir}/swtpm.sock";
  tpmStateDir = "${cfg.vmDir}/tpm";
  efiDir = "${cfg.vmDir}/efi";
  varsFile = "${cfg.vmDir}/OVMF_VARS.fd";
  diskPath = "${cfg.vmDir}/${cfg.diskImageName}";
  runtimeDirName = lib.removePrefix "/run/" cfg.runtimeDir;

  qemuArgs = [
    "-name"
    "elysian-subhost-l1"
    "-enable-kvm"
    "-cpu"
    "host,svm=on"
    "-machine"
    "q35,accel=kvm,smm=on"
    "-smp"
    (toString cfg.vcpus)
    "-m"
    "${toString cfg.memoryMiB}M"
    "-nodefaults"
    "-nographic"
    "-serial"
    "stdio"
    "-drive"
    "if=pflash,format=raw,readonly=on,file=${cfg.ovmfCodePath}"
    "-drive"
    "if=pflash,format=raw,file=${varsFile}"
    "-drive"
    "file=${diskPath},format=raw,if=none,id=l1nvme,cache=none,aio=native"
    "-device"
    "nvme,serial=elysian-subhost-l1,drive=l1nvme"
    "-qmp"
    "unix:${qmpSocket},server=on,wait=off"
    "-device"
    "vhost-vsock-pci,guest-cid=${toString cfg.vsockCid}"
  ]
  ++ lib.optionals cfg.requireTpm2 [
    "-chardev"
    "socket,id=chrtpm,path=${swtpmSocket}"
    "-tpmdev"
    "emulator,id=tpm0,chardev=chrtpm"
    "-device"
    "tpm-tis,tpmdev=tpm0"
  ]
  ++ lib.optionals (cfg.philia093EfiPath != null) [
    "-drive"
    "id=philiaesp,if=none,format=raw,readonly=on,file=fat:ro:${efiDir}"
    "-device"
    "virtio-blk-pci,drive=philiaesp,bootindex=1"
  ]
  ++ cfg.extraQemuArgs;
in
{
  options.services.elysianSubhostVm = {
    enable = lib.mkEnableOption "opt-in L1 Elysian sub-host VM backed by ZFS CoW clones on agents/elysian/vms";

    autoStart = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Whether to start the L1 sub-host VM automatically on boot. Defaults to false (manual start).";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "elysian-subhost";
      description = "Dedicated unprivileged system user running the L1 sub-host VM and swtpm.";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "elysian-subhost";
      description = "Primary group owning the L1 sub-host VM runtime sockets and state.";
    };

    zfsDatasetRoot = lib.mkOption {
      type = lib.types.str;
      default = "agents/elysian/vms";
      description = "Parent ZFS dataset on the agents pool holding L1 VM base images and CoW clones (never rpool).";
    };

    baseDataset = lib.mkOption {
      type = lib.types.str;
      default = "agents/elysian/vms/base";
      description = "Read-only golden base ZFS dataset cloned for the L1 sub-host VM.";
    };

    baseSnapshot = lib.mkOption {
      type = lib.types.str;
      default = "golden";
      description = "Snapshot name on baseDataset used to create the active ZFS CoW clone.";
    };

    activeDataset = lib.mkOption {
      type = lib.types.str;
      default = "agents/elysian/vms/subhost-l1";
      description = "Active ZFS CoW clone dataset for the L1 sub-host VM.";
    };

    vmDir = lib.mkOption {
      type = lib.types.str;
      default = "/agents/elysian/vms/subhost-l1";
      description = "Host mount path of activeDataset on /agents/elysian/vms (never /tmp or rpool).";
    };

    tmpDir = lib.mkOption {
      type = lib.types.str;
      default = "/agents/elysian/vms/subhost-l1/.tmp";
      description = "Per-VM TMPDIR on /agents/elysian/vms so QEMU and swtpm never spill to /tmp or rpool.";
    };

    runtimeDir = lib.mkOption {
      type = lib.types.str;
      default = "/run/elysian-subhost";
      description = "Runtime directory under /run holding the QMP and swtpm Unix sockets.";
    };

    diskImageName = lib.mkOption {
      type = lib.types.str;
      default = "l1-root.raw";
      description = "Raw NVMe backing image filename inside vmDir.";
    };

    memoryMiB = lib.mkOption {
      type = lib.types.int;
      default = 32768;
      description = "Guest RAM allocation in MiB for the L1 sub-host VM.";
    };

    vcpus = lib.mkOption {
      type = lib.types.int;
      default = 8;
      description = "Number of vCPUs assigned to the L1 sub-host VM.";
    };

    vsockCid = lib.mkOption {
      type = lib.types.int;
      default = 3;
      description = "vhost-vsock guest CID for host-to-L1 control transport (must be >= 3).";
    };

    secureBoot = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Require Secure Boot OVMF firmware configuration (enforces requireTpm2 = true).";
    };

    requireTpm2 = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Attach an emulated TPM 2.0 device backed by swtpm.";
    };

    requireNestedVirt = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Fail closed during prepare if /sys/module/kvm_amd/parameters/nested is not enabled.";
    };

    enableKvmAmdNested = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Add options kvm_amd nested=1 to boot.extraModprobeConfig when this module is enabled.";
    };

    ovmfCodePath = lib.mkOption {
      type = lib.types.str;
      default = "${pkgs.OVMF.fd}/FV/OVMF_CODE.fd";
      description = "Read-only OVMF firmware code image path.";
    };

    ovmfVarsTemplatePath = lib.mkOption {
      type = lib.types.str;
      default = "${pkgs.OVMF.fd}/FV/OVMF_VARS.fd";
      description = "Template OVMF NVRAM variables image copied into vmDir on first clone setup.";
    };

    philia093EfiPath = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional PhiLia093 UEFI bootloader binary staged into a read-only FAT ESP for L1 Secure Boot.";
    };

    requiredUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "agents-pool.service" ];
      description = "Systemd units that must succeed before preparing or starting the L1 sub-host VM.";
    };

    extraQemuArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional QEMU command-line arguments appended after the hardened defaults.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = isSafeAgentsDataset cfg.zfsDatasetRoot;
        message = "services.elysianSubhostVm.zfsDatasetRoot must live under agents/ (never rpool) without traversal or '.zfs'.";
      }
      {
        assertion =
          isSafeAgentsDataset cfg.baseDataset && lib.hasPrefix "${cfg.zfsDatasetRoot}/" cfg.baseDataset;
        message = "services.elysianSubhostVm.baseDataset must be a child dataset of zfsDatasetRoot.";
      }
      {
        assertion =
          isSafeAgentsDataset cfg.activeDataset
          && lib.hasPrefix "${cfg.zfsDatasetRoot}/" cfg.activeDataset
          && cfg.activeDataset != cfg.baseDataset;
        message = "services.elysianSubhostVm.activeDataset must be a child dataset of zfsDatasetRoot distinct from baseDataset.";
      }
      {
        assertion = isSafeSnapshotName cfg.baseSnapshot;
        message = "services.elysianSubhostVm.baseSnapshot may contain only [A-Za-z0-9._-].";
      }
      {
        assertion = isSafeAgentsPath cfg.vmDir;
        message = "services.elysianSubhostVm.vmDir must live under /agents/ (never /tmp or rpool) without traversal or '.zfs'.";
      }
      {
        assertion = isSafeAgentsPath cfg.tmpDir;
        message = "services.elysianSubhostVm.tmpDir must live under /agents/ (never /tmp or rpool) without traversal or '.zfs'.";
      }
      {
        assertion = isSafeRunPath cfg.runtimeDir;
        message = "services.elysianSubhostVm.runtimeDir must live under /run/ without traversal.";
      }
      {
        assertion = isSafeFileName cfg.diskImageName;
        message = "services.elysianSubhostVm.diskImageName must be a plain filename without path separators.";
      }
      {
        assertion = cfg.memoryMiB >= 4096;
        message = "services.elysianSubhostVm.memoryMiB must be at least 4096 MiB.";
      }
      {
        assertion = cfg.vcpus >= 2;
        message = "services.elysianSubhostVm.vcpus must be at least 2.";
      }
      {
        assertion = cfg.vsockCid >= 3;
        message = "services.elysianSubhostVm.vsockCid must be >= 3.";
      }
      {
        assertion = !cfg.secureBoot || cfg.requireTpm2;
        message = "services.elysianSubhostVm.secureBoot requires requireTpm2 = true.";
      }
      {
        assertion =
          cfg.philia093EfiPath == null
          || (isSafeAbsPath cfg.philia093EfiPath && !(lib.hasPrefix "/tmp/" cfg.philia093EfiPath));
        message = "services.elysianSubhostVm.philia093EfiPath must be an absolute path outside /tmp without traversal.";
      }
    ];

    boot.extraModprobeConfig = lib.mkIf cfg.enableKvmAmdNested (lib.mkAfter "options kvm_amd nested=1");

    users.groups.${cfg.group} = { };
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      extraGroups = [ "kvm" ];
      home = cfg.vmDir;
      createHome = false;
      description = "Unprivileged L1 Elysian sub-host lab VM service user";
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.runtimeDir} 0750 ${cfg.user} ${cfg.group} -"
    ];

    systemd.services = {
      elysian-subhost-prepare = {
        description = "Verify agents pool, kvm_amd.nested, and ZFS CoW clone for L1 Elysian sub-host VM";
        requires = cfg.requiredUnits;
        after = [ "systemd-tmpfiles-setup.service" ] ++ cfg.requiredUnits;
        path = [
          config.boot.zfs.package
          pkgs.coreutils
          pkgs.util-linux
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          set -euo pipefail
          probe=${lib.escapeShellArg cfg.vmDir}
          while [ ! -e "$probe" ] && [ "$probe" != "/" ]; do
            probe="$(dirname "$probe")"
          done
          src="$(findmnt -n -o SOURCE --target "$probe" || true)"
          case "$src" in
            agents/*) ;;
            *)
              echo "elysian-subhost-prepare: refusing unmounted /agents path '${cfg.vmDir}' (probe='$probe', source='$src')" >&2
              exit 1
              ;;
          esac
          ${lib.optionalString cfg.requireNestedVirt ''
            if [ ! -r /sys/module/kvm_amd/parameters/nested ]; then
              echo "elysian-subhost-prepare: /sys/module/kvm_amd/parameters/nested missing" >&2
              exit 1
            fi
            nested_val="$(cat /sys/module/kvm_amd/parameters/nested)"
            case "$nested_val" in
              1|Y|y) ;;
              *)
                echo "elysian-subhost-prepare: kvm_amd.nested is '$nested_val', expected 1/Y" >&2
                exit 1
                ;;
            esac
          ''}
          if ! zfs list -H ${lib.escapeShellArg cfg.activeDataset} >/dev/null 2>&1; then
            snap=${lib.escapeShellArg "${cfg.baseDataset}@${cfg.baseSnapshot}"}
            if ! zfs list -H -t snapshot "$snap" >/dev/null 2>&1; then
              echo "elysian-subhost-prepare: golden snapshot '$snap' not found" >&2
              exit 1
            fi
            zfs clone -o mountpoint=${lib.escapeShellArg cfg.vmDir} "$snap" ${lib.escapeShellArg cfg.activeDataset}
          fi
          install -d -m 0750 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
            ${lib.escapeShellArg cfg.vmDir} \
            ${lib.escapeShellArg tpmStateDir} \
            ${lib.escapeShellArg efiDir} \
            ${lib.escapeShellArg cfg.tmpDir}
          if [ ! -f ${lib.escapeShellArg varsFile} ]; then
            install -m 0640 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
              ${lib.escapeShellArg cfg.ovmfVarsTemplatePath} \
              ${lib.escapeShellArg varsFile}
          fi
          ${lib.optionalString (cfg.philia093EfiPath != null) ''
            install -d -m 0750 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
              ${lib.escapeShellArg "${efiDir}/EFI/BOOT"}
            install -m 0644 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
              ${lib.escapeShellArg cfg.philia093EfiPath} \
              ${lib.escapeShellArg "${efiDir}/EFI/BOOT/BOOTX64.EFI"}
          ''}
        '';
      };

      elysian-subhost-swtpm = lib.mkIf cfg.requireTpm2 {
        description = "TPM 2.0 emulator (swtpm) for L1 Elysian sub-host VM";
        requires = [ "elysian-subhost-prepare.service" ];
        after = [ "elysian-subhost-prepare.service" ];
        environment.TMPDIR = cfg.tmpDir;
        serviceConfig = {
          User = cfg.user;
          Group = cfg.group;
          RuntimeDirectory = runtimeDirName;
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = "${pkgs.swtpm}/bin/swtpm socket --tpm2 --tpmstate dir=${tpmStateDir} --ctrl type=unixio,path=${swtpmSocket},mode=0660 --terminate";
          Restart = "on-failure";
          RestartSec = "5s";
          ProtectSystem = "strict";
          ProtectHome = true;
          PrivateTmp = true;
          PrivateDevices = true;
          NoNewPrivileges = true;
          CapabilityBoundingSet = "";
          RestrictSUIDSGID = true;
          RestrictNamespaces = true;
          ReadWritePaths = [
            tpmStateDir
            cfg.tmpDir
            cfg.runtimeDir
          ];
        };
      };

      elysian-subhost-vm = {
        description = "L1 Elysian sub-host lab VM (QEMU/KVM + ZFS CoW + QMP)";
        requires = [
          "elysian-subhost-prepare.service"
        ]
        ++ lib.optional cfg.requireTpm2 "elysian-subhost-swtpm.service";
        after = [
          "elysian-subhost-prepare.service"
        ]
        ++ lib.optional cfg.requireTpm2 "elysian-subhost-swtpm.service";
        wantedBy = lib.optional cfg.autoStart "multi-user.target";
        environment.TMPDIR = cfg.tmpDir;
        serviceConfig = {
          User = cfg.user;
          Group = cfg.group;
          RuntimeDirectory = runtimeDirName;
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = lib.escapeShellArgs ([ "${pkgs.qemu}/bin/qemu-system-x86_64" ] ++ qemuArgs);
          Restart = "no";
          TimeoutStopSec = "30s";
          ProtectSystem = "strict";
          ProtectHome = true;
          PrivateTmp = true;
          PrivateDevices = false;
          PrivateUsers = false;
          NoNewPrivileges = true;
          CapabilityBoundingSet = "";
          RestrictSUIDSGID = true;
          DevicePolicy = "closed";
          DeviceAllow = [
            "/dev/kvm rw"
            "/dev/vhost-vsock rw"
            "/dev/net/tun rw"
            "/dev/null rw"
            "/dev/zero rw"
            "/dev/urandom r"
            "/dev/random r"
            "char-pts rw"
          ];
          ReadWritePaths = [
            cfg.vmDir
            cfg.tmpDir
            cfg.runtimeDir
          ];
        };
      };
    };
  };
}
