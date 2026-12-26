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
    p:
    p != ""
    && lib.hasPrefix "/" p
    && !(lib.hasInfix "\\" p)
    && !(lib.hasInfix "," p)
    && !(hasForbiddenSegment p);

  isSafeAgentsPath =
    p: isSafeAbsPath p && lib.hasPrefix "/agents/" p && !(lib.hasPrefix "/agents/.." p);

  isSafeSharedCachePath =
    p:
    isSafeAbsPath p
    && (p == "/agents/elysian/cache" || lib.hasPrefix "/agents/elysian/cache/" p)
    && !(lib.hasInfix "/./" p)
    && !(lib.hasInfix "//" p);

  isSafeAuthorizedKeysPath =
    let
      forbiddenExact = [
        "id_rsa"
        "id_ed25519"
        "id_ecdsa"
        "id_dsa"
        "pat.token"
      ];
      forbiddenSuffixes = [
        ".pem"
        ".key"
        ".token"
        "_key"
      ];
    in
    p:
    let
      base = lib.toLower (builtins.baseNameOf p);
    in
    isSafeAbsPath p
    && p != "/tmp"
    && !(lib.hasPrefix "/tmp/" p)
    && p != "/var/tmp"
    && !(lib.hasPrefix "/var/tmp/" p)
    && !(builtins.elem base forbiddenExact)
    && !(builtins.any (sfx: lib.hasSuffix sfx base) forbiddenSuffixes);

  ed25519KeyRegex = "(ssh-ed25519|sk-ssh-ed25519@openssh\\.com) [A-Za-z0-9+/]{20,}={0,2}( [A-Za-z0-9._@:+-][A-Za-z0-9._@:+ -]*)?";

  isValidEd25519PublicKey =
    k:
    !(lib.hasInfix "\n" k)
    && !(lib.hasInfix "\r" k)
    && !(lib.hasInfix "\t" k)
    && builtins.match ed25519KeyRegex k != null;

  hasSeed = cfg.authorizedKeys != [ ] || cfg.authorizedKeysFile != null;

  staticAuthorizedKeysFile = pkgs.writeText "elysian-l1-authorized-keys" (
    lib.concatMapStrings (k: k + "\n") cfg.authorizedKeys
  );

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
  virtiofsSocket = "${cfg.runtimeDir}/virtiofs-cache.sock";
  seedDir = "${cfg.runtimeDir}/seed";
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
  ++ lib.optionals (cfg.sshForwardPort != null) [
    "-netdev"
    "user,id=l1net,hostfwd=tcp:127.0.0.1:${toString cfg.sshForwardPort}-:22"
    "-device"
    "virtio-net-pci,netdev=l1net"
  ]
  ++ lib.optionals hasSeed [
    "-drive"
    "id=l1seed,if=none,format=raw,readonly=on,file=fat:ro:${seedDir}"
    "-device"
    "virtio-blk-pci,drive=l1seed"
  ]
  ++ lib.optionals (cfg.sharedCacheReadOnlyDir != null) [
    "-object"
    "memory-backend-memfd,id=mem,size=${toString cfg.memoryMiB}M,share=on"
    "-numa"
    "node,memdev=mem"
    "-chardev"
    "socket,id=chrcache,path=${virtiofsSocket}"
    "-device"
    "vhost-user-fs-pci,chardev=chrcache,tag=elysian-cache"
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

    sshForwardPort = lib.mkOption {
      type = lib.types.nullOr lib.types.port;
      default = 2222;
      description = "Loopback-only (127.0.0.1) host TCP port forwarded to guest SSH port 22 via QEMU SLIRP. Null disables user-mode networking.";
    };

    baseImagePackage = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Optional Nix package providing <diskImageName> (e.g. elysian-realm subhost-l1-image) auto-provisioned into baseDataset@baseSnapshot when absent.";
    };

    authorizedKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Declarative ssh-ed25519 / sk-ssh-ed25519 public keys staged at runtime into /run/elysian-subhost/seed/authorized_keys.";
    };

    authorizedKeysFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional host public authorized_keys path appended at runtime into read-only /run/elysian-subhost/seed/authorized_keys (never baked into /nix/store).";
    };

    sharedCacheReadOnlyDir = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional read-only host cache directory under /agents/elysian/cache shared into L1 via unprivileged virtiofsd --readonly (tag elysian-cache).";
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
        assertion =
          cfg.sshForwardPort == null || (cfg.sshForwardPort >= 1024 && cfg.sshForwardPort <= 65535);
        message = "services.elysianSubhostVm.sshForwardPort must be null or an unprivileged TCP port (1024..65535).";
      }
      {
        assertion = builtins.all isValidEd25519PublicKey cfg.authorizedKeys;
        message = "services.elysianSubhostVm.authorizedKeys may contain only plain ssh-ed25519 or sk-ssh-ed25519@openssh.com public keys without control characters or forced options.";
      }
      {
        assertion = cfg.authorizedKeysFile == null || isSafeAuthorizedKeysPath cfg.authorizedKeysFile;
        message = "services.elysianSubhostVm.authorizedKeysFile must be an absolute public-key path outside /tmp and /var/tmp without traversal, '.zfs', commas, or private-key/token names.";
      }
      {
        assertion = cfg.sharedCacheReadOnlyDir == null || isSafeSharedCachePath cfg.sharedCacheReadOnlyDir;
        message = "services.elysianSubhostVm.sharedCacheReadOnlyDir must be under /agents/elysian/cache (never rpool or /tmp) without traversal, '.zfs', or commas.";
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

    environment.systemPackages =
      lib.optional (cfg.sshForwardPort != null) (
        pkgs.writeShellApplication {
          name = "elysian-subhost-ssh";
          runtimeInputs = [ pkgs.openssh ];
          text = ''
            exec ssh -p ${toString cfg.sshForwardPort} -o StrictHostKeyChecking=accept-new elysian@127.0.0.1 "$@"
          '';
        }
      )
      ++ [
        (pkgs.writeShellApplication {
          name = "elysian-subhost-reset";
          runtimeInputs = [
            config.boot.zfs.package
            pkgs.coreutils
            pkgs.systemd
            pkgs.util-linux
          ];
          text = ''
            refresh_base=0
            if [ "$#" -gt 0 ]; then
              if [ "$#" -eq 1 ] && [ "$1" = "--refresh-base" ]; then
                refresh_base=1
              else
                echo "usage: elysian-subhost-reset [--refresh-base]" >&2
                exit 2
              fi
            fi

            probe=${lib.escapeShellArg cfg.vmDir}
            while [ ! -e "$probe" ] && [ "$probe" != "/" ]; do
              probe="$(dirname "$probe")"
            done
            src="$(findmnt -n -o SOURCE --target "$probe" || true)"
            case "$src" in
              agents/elysian/vms|agents/elysian/vms/*) ;;
              *)
                echo "elysian-subhost-reset: refusing unmounted agents/elysian/vms path (probe='$probe', source='$src')" >&2
                exit 1
                ;;
            esac

            active_ds=${lib.escapeShellArg cfg.activeDataset}
            base_snap=${lib.escapeShellArg "${cfg.baseDataset}@${cfg.baseSnapshot}"}

            systemctl stop elysian-subhost-vm.service || true
            ${lib.optionalString cfg.requireTpm2 "systemctl stop elysian-subhost-swtpm.service || true"}
            ${lib.optionalString (
              cfg.sharedCacheReadOnlyDir != null
            ) "systemctl stop elysian-subhost-virtiofsd.service || true"}
            systemctl stop elysian-subhost-prepare.service || true

            if zfs list -H "$active_ds" >/dev/null 2>&1; then
              zfs destroy "$active_ds"
            fi
            if [ "$refresh_base" -eq 1 ] && zfs list -H -t snapshot "$base_snap" >/dev/null 2>&1; then
              zfs destroy "$base_snap"
            fi

            systemctl start elysian-subhost-prepare.service
            systemctl start elysian-subhost-vm.service
          '';
        })
      ];

    systemd.services = {
      elysian-subhost-prepare = {
        description = "Verify agents pool, kvm_amd.nested, and ZFS CoW clone for L1 Elysian sub-host VM";
        requires = cfg.requiredUnits;
        after = [ "systemd-tmpfiles-setup.service" ] ++ cfg.requiredUnits;
        path = [
          config.boot.zfs.package
          pkgs.coreutils
          pkgs.gawk
          pkgs.gnugrep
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
          ${lib.optionalString (cfg.baseImagePackage != null) ''
            base_ds=${lib.escapeShellArg cfg.baseDataset}
            base_snap=${lib.escapeShellArg "${cfg.baseDataset}@${cfg.baseSnapshot}"}
            base_probe=${lib.escapeShellArg "/${cfg.baseDataset}"}
            while [ ! -e "$base_probe" ] && [ "$base_probe" != "/" ]; do
              base_probe="$(dirname "$base_probe")"
            done
            base_src="$(findmnt -n -o SOURCE --target "$base_probe" || true)"
            case "$base_src" in
              agents/elysian/vms|agents/elysian/vms/*) ;;
              *)
                echo "elysian-subhost-prepare: refusing unmounted base dataset parent (probe='$base_probe', source='$base_src')" >&2
                exit 1
                ;;
            esac
            if ! zfs list -H "$base_ds" >/dev/null 2>&1; then
              zfs create -o mountpoint=${lib.escapeShellArg "/${cfg.baseDataset}"} "$base_ds"
            fi
            if ! zfs list -H -t snapshot "$base_snap" >/dev/null 2>&1; then
              src_img=${lib.escapeShellArg "${cfg.baseImagePackage}/${cfg.diskImageName}"}
              if [ ! -f "$src_img" ]; then
                echo "elysian-subhost-prepare: baseImagePackage missing '$src_img'" >&2
                exit 1
              fi
              base_mnt="$(zfs get -H -o value mountpoint "$base_ds")"
              case "$base_mnt" in
                /agents/elysian/vms/*) ;;
                *)
                  echo "elysian-subhost-prepare: refusing unexpected base mountpoint '$base_mnt'" >&2
                  exit 1
                  ;;
              esac
              dst_img="$base_mnt/${cfg.diskImageName}"
              tmp_img="$dst_img.tmp.$$"
              trap 'rm -f "$tmp_img"' EXIT
              src_sha="$(sha256sum "$src_img" | awk '{print $1}')"
              cp --reflink=auto "$src_img" "$tmp_img"
              dst_sha="$(sha256sum "$tmp_img" | awk '{print $1}')"
              if [ "$src_sha" != "$dst_sha" ]; then
                echo "elysian-subhost-prepare: sha256 mismatch copying base image" >&2
                exit 1
              fi
              mv -f "$tmp_img" "$dst_img"
              trap - EXIT
              zfs snapshot -o org.elysian:image-path=${lib.escapeShellArg "${cfg.baseImagePackage}"} "$base_snap"
            fi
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
          if [ -L ${lib.escapeShellArg diskPath} ]; then
            echo "elysian-subhost-prepare: refusing symlink disk image '${diskPath}'" >&2
            exit 1
          fi
          if [ -f ${lib.escapeShellArg diskPath} ]; then
            chown ${lib.escapeShellArg "${cfg.user}:${cfg.group}"} ${lib.escapeShellArg diskPath}
            chmod 0640 ${lib.escapeShellArg diskPath}
          fi
          if [ ! -f ${lib.escapeShellArg varsFile} ]; then
            install -m 0640 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
              ${lib.escapeShellArg cfg.ovmfVarsTemplatePath} \
              ${lib.escapeShellArg varsFile}
          fi
          ${lib.optionalString (cfg.sharedCacheReadOnlyDir != null) ''
            cache_probe=${lib.escapeShellArg cfg.sharedCacheReadOnlyDir}
            while [ ! -e "$cache_probe" ] && [ "$cache_probe" != "/" ]; do
              cache_probe="$(dirname "$cache_probe")"
            done
            cache_src="$(findmnt -n -o SOURCE --target "$cache_probe" || true)"
            case "$cache_src" in
              agents/*) ;;
              *)
                echo "elysian-subhost-prepare: refusing unmounted cache share '${cfg.sharedCacheReadOnlyDir}' (probe='$cache_probe', source='$cache_src')" >&2
                exit 1
                ;;
            esac
            if [ ! -d ${lib.escapeShellArg cfg.sharedCacheReadOnlyDir} ]; then
              echo "elysian-subhost-prepare: sharedCacheReadOnlyDir '${cfg.sharedCacheReadOnlyDir}' does not exist" >&2
              exit 1
            fi
          ''}
          ${lib.optionalString hasSeed ''
            install -d -m 0750 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} ${lib.escapeShellArg seedDir}
            rm -f ${lib.escapeShellArg "${seedDir}/authorized_keys"}
            printf 'elysian-l1-seed\n' > ${lib.escapeShellArg "${seedDir}/seed.txt"}
            chown ${lib.escapeShellArg "${cfg.user}:${cfg.group}"} ${lib.escapeShellArg "${seedDir}/seed.txt"}
            chmod 0640 ${lib.escapeShellArg "${seedDir}/seed.txt"}
            : > ${lib.escapeShellArg "${seedDir}/authorized_keys"}
            ${lib.optionalString (cfg.authorizedKeys != [ ]) ''
              cat ${lib.escapeShellArg "${staticAuthorizedKeysFile}"} >> ${lib.escapeShellArg "${seedDir}/authorized_keys"}
            ''}
            ${lib.optionalString (cfg.authorizedKeysFile != null) ''
              if [ -L ${lib.escapeShellArg cfg.authorizedKeysFile} ]; then
                echo "elysian-subhost-prepare: WARNING refusing symlink authorizedKeysFile" >&2
              elif [ -f ${lib.escapeShellArg cfg.authorizedKeysFile} ]; then
                grep -E '^(ssh-ed25519|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/]{20,}={0,2}( [A-Za-z0-9._@:+-][A-Za-z0-9._@:+ -]*)?$' \
                  ${lib.escapeShellArg cfg.authorizedKeysFile} \
                  >> ${lib.escapeShellArg "${seedDir}/authorized_keys"} || true
              else
                echo "elysian-subhost-prepare: WARNING authorizedKeysFile not found yet; skipping seed key staging" >&2
              fi
            ''}
            chown ${lib.escapeShellArg "${cfg.user}:${cfg.group}"} ${lib.escapeShellArg "${seedDir}/authorized_keys"}
            chmod 0640 ${lib.escapeShellArg "${seedDir}/authorized_keys"}
          ''}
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

      elysian-subhost-virtiofsd = lib.mkIf (cfg.sharedCacheReadOnlyDir != null) {
        description = "Read-only virtiofsd cache share for L1 Elysian sub-host VM";
        requires = [ "elysian-subhost-prepare.service" ];
        after = [ "elysian-subhost-prepare.service" ];
        environment.TMPDIR = cfg.tmpDir;
        serviceConfig = {
          User = cfg.user;
          Group = cfg.group;
          RuntimeDirectory = runtimeDirName;
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = lib.escapeShellArgs [
            "${pkgs.virtiofsd}/bin/virtiofsd"
            "--socket-path=${virtiofsSocket}"
            "--shared-dir=${cfg.sharedCacheReadOnlyDir}"
            "--sandbox=none"
            "--readonly"
            "--seccomp=kill"
            "--cache=auto"
          ];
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
          BindReadOnlyPaths = [ cfg.sharedCacheReadOnlyDir ];
          ReadWritePaths = [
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
        ++ lib.optional cfg.requireTpm2 "elysian-subhost-swtpm.service"
        ++ lib.optional (cfg.sharedCacheReadOnlyDir != null) "elysian-subhost-virtiofsd.service";
        after = [
          "elysian-subhost-prepare.service"
        ]
        ++ lib.optional cfg.requireTpm2 "elysian-subhost-swtpm.service"
        ++ lib.optional (cfg.sharedCacheReadOnlyDir != null) "elysian-subhost-virtiofsd.service";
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
