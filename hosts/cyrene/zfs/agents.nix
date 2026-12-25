{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.cyrene.agentsPool;
in
{
  # Pool `agents` holds the ccache and the sandboxed Elysian agent and CI trees.
  # It must never be able to delay or fail boot, so it is NOT in
  # boot.zfs.extraPools (that adds a 60s-retry import unit that every mount on
  # the pool requires, and would not load the agents/elysian key anyway) and has
  # no fileSystems entries. One late unit imports, unlocks and mounts it after
  # boot instead. If the disk or the key is missing, only this unit and the
  # units that require it (the sandbox containers) fail.
  #
  # Datasets use real mountpoints, not legacy, so `zfs mount` places them.
  # cachefile=none keeps any other import path from picking the pool up early.
  #
  # One-time creation (destroys whatever is on the disk):
  #   disk=<cfg.disk>; key=<cfg.keyFile>
  #   sudo wipefs -a "$disk"-part1; sudo sgdisk --zap-all "$disk"
  #   sudo zpool create -o ashift=12 -o autotrim=on -o cachefile=none \
  #     -O compression=zstd -O atime=off -O xattr=sa -O acltype=posix \
  #     -O mountpoint=none -O canmount=off agents "$disk"
  #   sudo zfs create -o mountpoint=/var/cache/ccache agents/ccache
  #   sudo install -d -m 0700 "$(dirname "$key")"
  #   sudo dd if=/dev/urandom of="$key" bs=32 count=1; sudo chmod 0400 "$key"
  #   sudo zfs create -o encryption=aes-256-gcm -o keyformat=raw \
  #     -o keylocation=file://"$key" -o canmount=off -o mountpoint=none agents/elysian
  #   for d in src build ci host base workers cache vms audit; do
  #     sudo zfs create -o mountpoint=/agents/elysian/$d agents/elysian/$d
  #   done
  #
  # Existing hosts migrating from agents/coda should run the dry-run helper:
  #   sudo bash hosts/cyrene/zfs/cutover-agents-elysian.sh
  # and then re-run with --apply once verified.
  # Back the key file up offline; without it agents/elysian is unreadable.
  options.cyrene.agentsPool = {
    enable = lib.mkEnableOption "the post-boot import of the agents ZFS pool";
    disk = lib.mkOption {
      type = lib.types.str;
      description = "Stable path of the pool's only disk; the import is skipped while it is absent.";
    };
    dataset = lib.mkOption {
      type = lib.types.str;
      default = "agents/elysian";
      description = "Encrypted root ZFS dataset holding Elysian agent sandboxes.";
    };
    keyFile = lib.mkOption {
      type = lib.types.str;
      default = "/etc/zfs/keys/agents-elysian.key";
      description = "Primary raw key for agents/elysian, stored on the root pool.";
    };
    legacyKeyFile = lib.mkOption {
      type = lib.types.str;
      default = "/etc/zfs/keys/agents-coda.key";
      description = ''
        Fallback raw key checked only when keyFile is absent during one-time
        cutover, so an encrypted dataset cannot be locked out by a partial switch.
      '';
    };
    mounts = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        "agents/elysian/src" = "/agents/elysian/src";
        "agents/elysian/build" = "/agents/elysian/build";
        "agents/elysian/ci" = "/agents/elysian/ci";
      };
      description = "Datasets that must be mounted at these paths before the pool counts as ready.";
    };
    optionalMounts = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = ''
        Datasets mounted at these paths when they exist. A missing one only
        logs a warning, so it cannot fail the unit the sandbox requires.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.agents-pool = {
      description = "Import, unlock and mount the agents ZFS pool";
      wantedBy = [ "multi-user.target" ];
      after = [
        "zfs-import.target"
        "zfs-mount.service"
        "local-fs.target"
      ];
      unitConfig.ConditionPathExists = cfg.disk;
      path = [
        config.boot.zfs.package
        pkgs.util-linux
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        TimeoutStartSec = "90s";
      };
      script = ''
        if ! zpool list -H agents >/dev/null 2>&1; then
          zpool import -N -d "$(dirname ${cfg.disk})" -o cachefile=none agents
        fi
        key_file=${lib.escapeShellArg cfg.keyFile}
        if [ ! -r "$key_file" ] && [ -r ${lib.escapeShellArg cfg.legacyKeyFile} ]; then
          echo "<4>using fallback key ${cfg.legacyKeyFile}; copy to ${cfg.keyFile} to complete cutover"
          key_file=${lib.escapeShellArg cfg.legacyKeyFile}
        fi
        if [ "$(zfs get -H -o value keystatus ${cfg.dataset})" != available ]; then
          zfs load-key -L "file://$key_file" ${cfg.dataset}
        fi
        ${lib.concatStrings (
          lib.mapAttrsToList (dataset: mountpoint: ''
            if [ "$(findmnt -rn -M ${mountpoint} -o SOURCE)" != ${dataset} ]; then
              zfs mount ${dataset}
            fi
            test "$(findmnt -rn -M ${mountpoint} -o SOURCE)" = ${dataset}
          '') cfg.mounts
        )}
        ${lib.concatStrings (
          lib.mapAttrsToList (dataset: mountpoint: ''
            if ! zfs list -H ${dataset} >/dev/null 2>&1; then
              echo "<4>optional dataset ${dataset} does not exist; ${mountpoint} not mounted"
            elif [ "$(findmnt -rn -M ${mountpoint} -o SOURCE)" != ${dataset} ]; then
              zfs mount ${dataset} || echo "<4>could not mount ${dataset} at ${mountpoint}"
            fi
          '') cfg.optionalMounts
        )}
      '';
    };
  };
}
