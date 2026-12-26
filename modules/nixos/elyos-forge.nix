# Declarative multi-host NixOS module for the self-hosted Rust forge stack
# (DAB-1018, DAB-1012, DAB-1482).
#
# Opt-in (`services.elyosForge.enable = false` by default). All 4 services run
# as a dedicated unprivileged user under ProtectSystem="strict" with a
# fail-closed findmnt mount guard ordered before mount namespacing, ZFS
# snapshot-on-push support on `agents/elysian/forge`, declarative
# `shadowMode = true` outbound-write blocking, and ConditionPathExists secret
# gating so enabling the module before secrets or packages are provisioned
# never breaks boot.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.elyosForge;
  allowedForges = [
    "github"
    "gitlab"
    "codeberg"
    "atomcode"
    "gitcode"
  ];

  commonServiceConfig = {
    User = cfg.user;
    Group = cfg.group;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
    CapabilityBoundingSet = "";
    AmbientCapabilities = "";
    RestrictSUIDSGID = true;
    RestrictNamespaces = true;
    LockPersonality = true;
    MemoryDenyWriteExecute = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectControlGroups = true;
    UMask = "0077";
    Restart = "on-failure";
    RestartSec = 5;
  };

  mkSecretPathOption =
    default: description:
    lib.mkOption {
      type = lib.types.str;
      inherit default description;
    };

  mkPackageOption =
    label:
    lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Optional package providing the ${label} binary. When null, the unit stays gated via ConditionPathExists until provided.";
    };

  isSafeAbsPath = p: lib.hasPrefix "/" p && !(lib.hasInfix ".." p);
  isSafeDataset = d: d != "" && !(lib.hasInfix ".." d) && !(lib.hasPrefix "/" d);

  placeholderBin = "/run/elyos-forge/bin-unconfigured";
  binPath = pkg: name: if pkg == null then placeholderBin else "${pkg}/bin/${name}";

  effectiveRequiredUnits =
    cfg.requiredUnits
    ++ lib.optional (
      cfg.requiredUnits == [ ] && lib.hasPrefix "/agents/" cfg.stateDir
    ) "agents-pool.service";
in
{
  options.services.elyosForge = {
    enable = lib.mkEnableOption "declarative multi-host self-hosted Rust forge stack (Git server, IronTomb DB/web/MCP, CI coordinator, and mirror daemon)";

    user = lib.mkOption {
      type = lib.types.str;
      default = "elyos-forge";
      description = "Dedicated unprivileged system user running forge services.";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "elyos-forge";
      description = "Primary system group for forge services and state directories.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/agents/elysian/forge";
      description = "Root persistent state directory for all forge services (default on dedicated agents ZFS pool).";
    };

    shadowMode = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "When true (default), hard-block outbound write-back so GitHub, Linear, and upstream C git remain authoritative.";
    };

    requiredUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Systemd units required before forge mount verification and services start. Automatically includes agents-pool.service when stateDir is under /agents/.";
    };

    zfs = {
      enable = lib.mkEnableOption "ZFS dataset layout metadata and snapshot-on-push hook configuration";

      pool = lib.mkOption {
        type = lib.types.str;
        default = "agents";
        description = "ZFS pool name hosting forge datasets.";
      };

      rootDataset = lib.mkOption {
        type = lib.types.str;
        default = "agents/elysian/forge";
        description = "Parent ZFS dataset for forge storage.";
      };

      reposDataset = lib.mkOption {
        type = lib.types.str;
        default = "agents/elysian/forge/repos";
        description = "ZFS dataset storing bare Git repositories (snapshot-on-push target).";
      };

      dbDataset = lib.mkOption {
        type = lib.types.str;
        default = "agents/elysian/forge/irontomb";
        description = "ZFS dataset storing canonical IronTomb SQLite database and backups.";
      };

      artifactsDataset = lib.mkOption {
        type = lib.types.str;
        default = "agents/elysian/forge/ci-artifacts";
        description = "ZFS dataset storing CI run logs and build artifacts.";
      };

      snapshotOnPush = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable atomic ZFS snapshot creation on accepted pushes.";
      };
    };

    secrets = {
      gitAllowedSignersFile = mkSecretPathOption "/agents/elysian/forge/secrets/allowed_signers" "Path to the ED25519 allowed_signers file for pre-receive verification.";
      gitHostKeyFile = mkSecretPathOption "/agents/elysian/forge/secrets/ssh_host_ed25519_key" "Path to the SSH ED25519 host key for the pure-Rust Git server.";
      irontombTokenFile = mkSecretPathOption "/agents/elysian/forge/secrets/irontomb.token" "Path to the IronTomb API/MCP bearer token file.";
      ciCoordinatorTokenFile = mkSecretPathOption "/agents/elysian/forge/secrets/ci-coordinator.token" "Path to the CI coordinator shared secret token file.";
      mirrorCredentialsFile = mkSecretPathOption "/agents/elysian/forge/secrets/mirror.env" "Path to the EnvironmentFile holding external forge mirror credentials.";
    };

    gitServer = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable the pure-Rust Git Smart HTTP and ED25519 SSH server.";
      };

      package = mkPackageOption "elysian-forge-git";

      httpListen = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1:8420";
        description = "Listen address for the Git Smart HTTP endpoint.";
      };

      sshListen = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1:2222";
        description = "Listen address for the ED25519 SSH Git endpoint.";
      };

      reposDir = lib.mkOption {
        type = lib.types.str;
        default = "/agents/elysian/forge/repos";
        description = "Directory containing bare Git repositories.";
      };
    };

    irontomb = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable the IronTomb canonical DB, web UI, and MCP server.";
      };

      package = mkPackageOption "irontomb-server";

      dataDir = lib.mkOption {
        type = lib.types.str;
        default = "/agents/elysian/forge/irontomb";
        description = "Directory containing the canonical IronTomb database.";
      };

      webListen = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1:8430";
        description = "Listen address for the IronTomb web UI and REST API.";
      };

      mcpSocket = lib.mkOption {
        type = lib.types.str;
        default = "/run/elyos-forge/irontomb-mcp.sock";
        description = "Unix domain socket path for the local IronTomb MCP endpoint.";
      };
    };

    ciCoordinator = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable the declarative CI coordinator service.";
      };

      package = mkPackageOption "elysian-forge-ci";

      workDir = lib.mkOption {
        type = lib.types.str;
        default = "/agents/elysian/forge/ci";
        description = "Working and artifact directory for the CI coordinator.";
      };

      listen = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1:8440";
        description = "Listen address for the CI coordinator API.";
      };
    };

    mirrorDaemon = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable the anti-loop multi-forge mirror daemon.";
      };

      package = mkPackageOption "elysian-forge-mirror";

      stateDir = lib.mkOption {
        type = lib.types.str;
        default = "/agents/elysian/forge/mirror";
        description = "Directory holding mirror watermarks and ETags.";
      };

      intervalSeconds = lib.mkOption {
        type = lib.types.int;
        default = 300;
        description = "Polling reconciliation interval in seconds (minimum 30).";
      };

      allowedForges = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "github"
          "gitlab"
          "codeberg"
        ];
        description = "Allowlisted external forge targets for canonical-outward mirroring.";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.user != "" && cfg.group != "";
        message = "services.elyosForge.user and services.elyosForge.group must be non-empty.";
      }
      {
        assertion = isSafeAbsPath cfg.stateDir;
        message = "services.elyosForge.stateDir must be an absolute path without '..'.";
      }
      {
        assertion = lib.all isSafeAbsPath [
          cfg.secrets.gitAllowedSignersFile
          cfg.secrets.gitHostKeyFile
          cfg.secrets.irontombTokenFile
          cfg.secrets.ciCoordinatorTokenFile
          cfg.secrets.mirrorCredentialsFile
          cfg.gitServer.reposDir
          cfg.irontomb.dataDir
          cfg.irontomb.mcpSocket
          cfg.ciCoordinator.workDir
          cfg.mirrorDaemon.stateDir
        ];
        message = "All services.elyosForge paths and secret files must be absolute paths without '..'.";
      }
      {
        assertion = cfg.mirrorDaemon.intervalSeconds >= 30;
        message = "services.elyosForge.mirrorDaemon.intervalSeconds must be at least 30.";
      }
      {
        assertion = lib.all (f: lib.elem f allowedForges) cfg.mirrorDaemon.allowedForges;
        message = "services.elyosForge.mirrorDaemon.allowedForges contains an unsupported forge target.";
      }
      {
        assertion =
          !cfg.zfs.enable
          || (
            isSafeDataset cfg.zfs.pool
            && isSafeDataset cfg.zfs.rootDataset
            && isSafeDataset cfg.zfs.reposDataset
            && isSafeDataset cfg.zfs.dbDataset
            && isSafeDataset cfg.zfs.artifactsDataset
          );
        message = "services.elyosForge.zfs dataset names must be relative, non-empty, and contain no '..'.";
      }
      {
        assertion =
          !cfg.zfs.enable
          || !lib.hasPrefix "/agents/" cfg.stateDir
          || (
            cfg.zfs.pool == "agents"
            && lib.hasPrefix "agents/" cfg.zfs.rootDataset
            && lib.hasPrefix "agents/" cfg.zfs.reposDataset
            && lib.hasPrefix "agents/" cfg.zfs.dbDataset
            && lib.hasPrefix "agents/" cfg.zfs.artifactsDataset
          );
        message = "services.elyosForge.zfs datasets must reside under the 'agents' pool when stateDir is under /agents/.";
      }
    ];

    users.groups.${cfg.group} = { };
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      home = cfg.stateDir;
      createHome = false;
      description = "Unprivileged self-hosted ElyOS Rust forge service user";
    };

    # Fail-closed mount guard + directory creation ordered after requiredUnits
    # (such as agents-pool.service) and before service mount namespacing runs.
    systemd.services = {
      elyos-forge-dirs = {
        description = "Verify ZFS mounts and prepare ElyOS Rust forge directories";
        after = [ "systemd-tmpfiles-setup.service" ] ++ effectiveRequiredUnits;
        requires = effectiveRequiredUnits;
        path = [
          pkgs.coreutils
          pkgs.util-linux
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          set -euo pipefail
          for target in \
            ${lib.escapeShellArg cfg.stateDir} \
            ${lib.escapeShellArg cfg.gitServer.reposDir} \
            ${lib.escapeShellArg cfg.irontomb.dataDir} \
            ${lib.escapeShellArg cfg.ciCoordinator.workDir} \
            ${lib.escapeShellArg cfg.mirrorDaemon.stateDir}; do
            case "$target" in
              /agents/*)
                probe="$target"
                while [ ! -e "$probe" ] && [ "$probe" != "/" ]; do
                  probe="$(dirname "$probe")"
                done
                src="$(findmnt -n -o SOURCE --target "$probe" || true)"
                case "$src" in
                  agents/*) ;;
                  *)
                    echo "elyos-forge-dirs: refusing to use unmounted /agents path '$target' (probe='$probe', source='$src')" >&2
                    exit 1
                    ;;
                esac
                ;;
            esac
          done
          install -d -m 0750 -o root -g ${lib.escapeShellArg cfg.group} \
            ${lib.escapeShellArg cfg.stateDir} \
            ${lib.escapeShellArg "${cfg.stateDir}/secrets"}
          install -d -m 0750 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
            ${lib.escapeShellArg cfg.gitServer.reposDir} \
            ${lib.escapeShellArg "${cfg.stateDir}/tmp-git"} \
            ${lib.escapeShellArg cfg.irontomb.dataDir} \
            ${lib.escapeShellArg "${cfg.stateDir}/tmp-irontomb"} \
            ${lib.escapeShellArg cfg.ciCoordinator.workDir} \
            ${lib.escapeShellArg "${cfg.stateDir}/tmp-ci"} \
            ${lib.escapeShellArg cfg.mirrorDaemon.stateDir} \
            ${lib.escapeShellArg "${cfg.stateDir}/tmp-mirror"}
        '';
      };
    }
    // lib.optionalAttrs cfg.gitServer.enable {
      elyos-forge-git = {
        description = "ElyOS pure-Rust Git server (Smart HTTP and ED25519 SSH)";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "systemd-tmpfiles-setup.service"
          "elyos-forge-dirs.service"
        ]
        ++ effectiveRequiredUnits;
        requires = [ "elyos-forge-dirs.service" ] ++ effectiveRequiredUnits;
        wants = [ "network-online.target" ];
        unitConfig.ConditionPathExists = [
          cfg.secrets.gitAllowedSignersFile
          cfg.secrets.gitHostKeyFile
        ]
        ++ lib.optional (cfg.gitServer.package == null) placeholderBin;
        environment = {
          ELYOS_FORGE_GIT_HTTP_LISTEN = cfg.gitServer.httpListen;
          ELYOS_FORGE_GIT_SSH_LISTEN = cfg.gitServer.sshListen;
          ELYOS_FORGE_GIT_REPOS_DIR = cfg.gitServer.reposDir;
          ELYOS_FORGE_GIT_ALLOWED_SIGNERS = cfg.secrets.gitAllowedSignersFile;
          ELYOS_FORGE_GIT_HOST_KEY = cfg.secrets.gitHostKeyFile;
          ELYOS_FORGE_SHADOW_MODE = lib.boolToString cfg.shadowMode;
          ELYOS_FORGE_ZFS_SNAPSHOT_ON_PUSH = lib.boolToString (cfg.zfs.enable && cfg.zfs.snapshotOnPush);
          TMPDIR = "${cfg.stateDir}/tmp-git";
        }
        // lib.optionalAttrs cfg.zfs.enable {
          ELYOS_FORGE_ZFS_REPOS_DATASET = cfg.zfs.reposDataset;
        };
        serviceConfig = commonServiceConfig // {
          ExecStart = binPath cfg.gitServer.package "elysian-forge-git";
          ReadWritePaths = [
            cfg.gitServer.reposDir
            "${cfg.stateDir}/tmp-git"
          ];
        };
      };
    }
    // lib.optionalAttrs cfg.irontomb.enable {
      elyos-forge-irontomb = {
        description = "ElyOS IronTomb canonical DB, web UI, and MCP server";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "systemd-tmpfiles-setup.service"
          "elyos-forge-dirs.service"
        ]
        ++ effectiveRequiredUnits;
        requires = [ "elyos-forge-dirs.service" ] ++ effectiveRequiredUnits;
        wants = [ "network-online.target" ];
        unitConfig.ConditionPathExists = [
          cfg.secrets.irontombTokenFile
        ]
        ++ lib.optional (cfg.irontomb.package == null) placeholderBin;
        environment = {
          IRONTOMB_DATA_DIR = cfg.irontomb.dataDir;
          IRONTOMB_WEB_LISTEN = cfg.irontomb.webListen;
          IRONTOMB_MCP_SOCKET = cfg.irontomb.mcpSocket;
          IRONTOMB_TOKEN_FILE = cfg.secrets.irontombTokenFile;
          ELYOS_FORGE_SHADOW_MODE = lib.boolToString cfg.shadowMode;
          TMPDIR = "${cfg.stateDir}/tmp-irontomb";
        }
        // lib.optionalAttrs cfg.zfs.enable {
          ELYOS_FORGE_ZFS_DB_DATASET = cfg.zfs.dbDataset;
        };
        serviceConfig = commonServiceConfig // {
          ExecStart = binPath cfg.irontomb.package "irontomb-server";
          RuntimeDirectory = "elyos-forge";
          RuntimeDirectoryMode = "0750";
          ReadWritePaths = [
            cfg.irontomb.dataDir
            "${cfg.stateDir}/tmp-irontomb"
          ];
        };
      };
    }
    // lib.optionalAttrs cfg.ciCoordinator.enable {
      elyos-forge-ci = {
        description = "ElyOS self-hosted forge CI coordinator";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "systemd-tmpfiles-setup.service"
          "elyos-forge-dirs.service"
        ]
        ++ effectiveRequiredUnits;
        requires = [ "elyos-forge-dirs.service" ] ++ effectiveRequiredUnits;
        wants = [ "network-online.target" ];
        unitConfig.ConditionPathExists = [
          cfg.secrets.ciCoordinatorTokenFile
        ]
        ++ lib.optional (cfg.ciCoordinator.package == null) placeholderBin;
        environment = {
          ELYOS_FORGE_CI_LISTEN = cfg.ciCoordinator.listen;
          ELYOS_FORGE_CI_WORK_DIR = cfg.ciCoordinator.workDir;
          ELYOS_FORGE_CI_TOKEN_FILE = cfg.secrets.ciCoordinatorTokenFile;
          ELYOS_FORGE_SHADOW_MODE = lib.boolToString cfg.shadowMode;
          TMPDIR = "${cfg.stateDir}/tmp-ci";
        }
        // lib.optionalAttrs cfg.zfs.enable {
          ELYOS_FORGE_ZFS_ARTIFACTS_DATASET = cfg.zfs.artifactsDataset;
        };
        serviceConfig = commonServiceConfig // {
          ExecStart = binPath cfg.ciCoordinator.package "elysian-forge-ci";
          ReadWritePaths = [
            cfg.ciCoordinator.workDir
            "${cfg.stateDir}/tmp-ci"
          ];
        };
      };
    }
    // lib.optionalAttrs cfg.mirrorDaemon.enable {
      elyos-forge-mirror = {
        description = "ElyOS anti-loop multi-forge mirror daemon";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "systemd-tmpfiles-setup.service"
          "elyos-forge-dirs.service"
        ]
        ++ effectiveRequiredUnits;
        requires = [ "elyos-forge-dirs.service" ] ++ effectiveRequiredUnits;
        wants = [ "network-online.target" ];
        unitConfig.ConditionPathExists = [
          cfg.secrets.mirrorCredentialsFile
        ]
        ++ lib.optional (cfg.mirrorDaemon.package == null) placeholderBin;
        environment = {
          ELYOS_FORGE_MIRROR_STATE_DIR = cfg.mirrorDaemon.stateDir;
          ELYOS_FORGE_MIRROR_INTERVAL_SECS = toString cfg.mirrorDaemon.intervalSeconds;
          ELYOS_FORGE_MIRROR_ALLOWED_FORGES = lib.concatStringsSep "," cfg.mirrorDaemon.allowedForges;
          ELYOS_FORGE_SHADOW_MODE = lib.boolToString cfg.shadowMode;
          SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
          TMPDIR = "${cfg.stateDir}/tmp-mirror";
        };
        serviceConfig = commonServiceConfig // {
          ExecStart = binPath cfg.mirrorDaemon.package "elysian-forge-mirror";
          EnvironmentFile = [ "-${cfg.secrets.mirrorCredentialsFile}" ];
          ReadWritePaths = [
            cfg.mirrorDaemon.stateDir
            "${cfg.stateDir}/tmp-mirror"
          ];
        };
      };
    };
  };
}
