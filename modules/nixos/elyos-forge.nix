# Declarative multi-host NixOS module for the self-hosted Rust forge stack
# (DAB-1018, DAB-1012).
#
# Opt-in (`services.elyosForge.enable = false` by default). All 4 services run
# as a dedicated unprivileged user under ProtectSystem="strict" with declarative
# tmpfiles ordering and ConditionPathExists secret gating so enabling the module
# before secrets or packages are provisioned never breaks boot.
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
      default = "/var/lib/elyos-forge";
      description = "Root persistent state directory for all forge services.";
    };

    zfs = {
      enable = lib.mkEnableOption "ZFS dataset layout metadata and snapshot-on-push hook configuration";

      pool = lib.mkOption {
        type = lib.types.str;
        default = "rpool";
        description = "ZFS pool name hosting forge datasets.";
      };

      rootDataset = lib.mkOption {
        type = lib.types.str;
        default = "rpool/elyos-forge";
        description = "Parent ZFS dataset for forge storage.";
      };

      reposDataset = lib.mkOption {
        type = lib.types.str;
        default = "rpool/elyos-forge/repos";
        description = "ZFS dataset storing bare Git repositories (snapshot-on-push target).";
      };

      dbDataset = lib.mkOption {
        type = lib.types.str;
        default = "rpool/elyos-forge/irontomb";
        description = "ZFS dataset storing canonical IronTomb SQLite database and backups.";
      };

      artifactsDataset = lib.mkOption {
        type = lib.types.str;
        default = "rpool/elyos-forge/ci-artifacts";
        description = "ZFS dataset storing CI run logs and build artifacts.";
      };

      snapshotOnPush = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable atomic ZFS snapshot creation on accepted pushes.";
      };
    };

    secrets = {
      gitAllowedSignersFile = mkSecretPathOption "/var/lib/elyos-forge/secrets/allowed_signers" "Path to the ED25519 allowed_signers file for pre-receive verification.";
      gitHostKeyFile = mkSecretPathOption "/var/lib/elyos-forge/secrets/ssh_host_ed25519_key" "Path to the SSH ED25519 host key for the pure-Rust Git server.";
      irontombTokenFile = mkSecretPathOption "/var/lib/elyos-forge/secrets/irontomb.token" "Path to the IronTomb API/MCP bearer token file.";
      ciCoordinatorTokenFile = mkSecretPathOption "/var/lib/elyos-forge/secrets/ci-coordinator.token" "Path to the CI coordinator shared secret token file.";
      mirrorCredentialsFile = mkSecretPathOption "/var/lib/elyos-forge/secrets/mirror.env" "Path to the EnvironmentFile holding external forge mirror credentials.";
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
        default = "/var/lib/elyos-forge/repos";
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
        default = "/var/lib/elyos-forge/irontomb";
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
        default = "/var/lib/elyos-forge/ci";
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
        default = "/var/lib/elyos-forge/mirror";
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
    ];

    users.groups.${cfg.group} = { };
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      home = cfg.stateDir;
      createHome = false;
      description = "Unprivileged self-hosted ElyOS Rust forge service user";
    };

    # Create state directories before systemd sets up ProtectSystem=strict
    # mount namespacing (which runs before ExecStartPre).
    systemd.tmpfiles.rules = [
      "d ${cfg.stateDir} 0750 root ${cfg.group} -"
      "d ${cfg.stateDir}/secrets 0750 root ${cfg.group} -"
      "d ${cfg.gitServer.reposDir} 0750 ${cfg.user} ${cfg.group} -"
      "d ${cfg.irontomb.dataDir} 0750 ${cfg.user} ${cfg.group} -"
      "d ${cfg.ciCoordinator.workDir} 0750 ${cfg.user} ${cfg.group} -"
      "d ${cfg.mirrorDaemon.stateDir} 0750 ${cfg.user} ${cfg.group} -"
    ];

    systemd.services =
      lib.optionalAttrs cfg.gitServer.enable {
        elyos-forge-git = {
          description = "ElyOS pure-Rust Git server (Smart HTTP and ED25519 SSH)";
          wantedBy = [ "multi-user.target" ];
          after = [
            "network-online.target"
            "systemd-tmpfiles-setup.service"
          ];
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
            ELYOS_FORGE_ZFS_SNAPSHOT_ON_PUSH = lib.boolToString (cfg.zfs.enable && cfg.zfs.snapshotOnPush);
          }
          // lib.optionalAttrs cfg.zfs.enable {
            ELYOS_FORGE_ZFS_REPOS_DATASET = cfg.zfs.reposDataset;
          };
          serviceConfig = commonServiceConfig // {
            ExecStart = binPath cfg.gitServer.package "elysian-forge-git";
            ReadWritePaths = [ cfg.gitServer.reposDir ];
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
          ];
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
          }
          // lib.optionalAttrs cfg.zfs.enable {
            ELYOS_FORGE_ZFS_DB_DATASET = cfg.zfs.dbDataset;
          };
          serviceConfig = commonServiceConfig // {
            ExecStart = binPath cfg.irontomb.package "irontomb-server";
            RuntimeDirectory = "elyos-forge";
            RuntimeDirectoryMode = "0750";
            ReadWritePaths = [ cfg.irontomb.dataDir ];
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
          ];
          wants = [ "network-online.target" ];
          unitConfig.ConditionPathExists = [
            cfg.secrets.ciCoordinatorTokenFile
          ]
          ++ lib.optional (cfg.ciCoordinator.package == null) placeholderBin;
          environment = {
            ELYOS_FORGE_CI_LISTEN = cfg.ciCoordinator.listen;
            ELYOS_FORGE_CI_WORK_DIR = cfg.ciCoordinator.workDir;
            ELYOS_FORGE_CI_TOKEN_FILE = cfg.secrets.ciCoordinatorTokenFile;
          }
          // lib.optionalAttrs cfg.zfs.enable {
            ELYOS_FORGE_ZFS_ARTIFACTS_DATASET = cfg.zfs.artifactsDataset;
          };
          serviceConfig = commonServiceConfig // {
            ExecStart = binPath cfg.ciCoordinator.package "elysian-forge-ci";
            ReadWritePaths = [ cfg.ciCoordinator.workDir ];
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
          ];
          wants = [ "network-online.target" ];
          unitConfig.ConditionPathExists = [
            cfg.secrets.mirrorCredentialsFile
          ]
          ++ lib.optional (cfg.mirrorDaemon.package == null) placeholderBin;
          environment = {
            ELYOS_FORGE_MIRROR_STATE_DIR = cfg.mirrorDaemon.stateDir;
            ELYOS_FORGE_MIRROR_INTERVAL_SECS = toString cfg.mirrorDaemon.intervalSeconds;
            ELYOS_FORGE_MIRROR_ALLOWED_FORGES = lib.concatStringsSep "," cfg.mirrorDaemon.allowedForges;
            SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
          };
          serviceConfig = commonServiceConfig // {
            ExecStart = binPath cfg.mirrorDaemon.package "elysian-forge-mirror";
            EnvironmentFile = [ "-${cfg.secrets.mirrorCredentialsFile}" ];
            ReadWritePaths = [ cfg.mirrorDaemon.stateDir ];
          };
        };
      };
  };
}
