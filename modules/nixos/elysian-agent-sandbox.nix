{
  config,
  lib,
  pkgs,
  ...
}:

# Reusable declarative Elysian agent sandbox module (Cyrene and laptops).
# Default-denies raw host /nix/var/nix/daemon-socket exposure to untrusted
# worker sandboxes and writes a read-only policy descriptor under
# /etc/elysian-sandbox/policy.json for host-side broker/sandbox tooling.
let
  cfg = config.services.elysianAgentSandbox;

  # Reject path traversal (".."), backslash escapes, and case-insensitive
  # ".zfs" snapshot directory segments anywhere in a path.
  hasForbiddenSegment =
    p:
    let
      segments = map lib.toLower (lib.splitString "/" p);
    in
    builtins.any (s: s == ".." || s == ".zfs") segments;

  isSafeAbsPath = p: lib.hasPrefix "/" p && !(lib.hasInfix "\\" p) && !(hasForbiddenSegment p);

  isSafeRelCacheDir =
    p: p != "" && !(lib.hasPrefix "/" p) && !(lib.hasInfix "\\" p) && !(hasForbiddenSegment p);

  policyJson = builtins.toJSON {
    schema = "elysian.agent_sandbox_policy.v1";
    root = cfg.root;
    dataset = cfg.dataset;
    user = cfg.user;
    exposeHostNixDaemon = cfg.exposeHostNixDaemon;
    workerQuota = cfg.workerQuota;
    workerRefquota = cfg.workerRefquota;
    memoryMax = cfg.memoryMax;
    memoryHigh = cfg.memoryHigh;
    cacheDirs = cfg.cacheDirs;
    auditDir = cfg.auditDir;
    spoolDir = cfg.spoolDir;
    allowedHostTcpPorts = cfg.allowedHostTcpPorts;
    datasets = {
      base = "${cfg.dataset}/base";
      workers = "${cfg.dataset}/workers";
      cache = "${cfg.dataset}/cache";
      vms = "${cfg.dataset}/vms";
      audit = "${cfg.dataset}/audit";
      src = "${cfg.dataset}/src";
      build = "${cfg.dataset}/build";
      ci = "${cfg.dataset}/ci";
      host = "${cfg.dataset}/host";
    };
  };
in
{
  options.services.elysianAgentSandbox = {
    enable = lib.mkEnableOption "the reusable Elysian agent sandbox policy and dataset layout";

    user = lib.mkOption {
      type = lib.types.str;
      default = "luluco";
      description = "Host user owning agent sandbox sessions.";
    };

    dataset = lib.mkOption {
      type = lib.types.str;
      default = "agents/elysian";
      description = "Encrypted root ZFS dataset holding sandbox trees.";
    };

    root = lib.mkOption {
      type = lib.types.str;
      default = "/agents/elysian";
      description = "Host mount root for the Elysian sandbox hierarchy.";
    };

    exposeHostNixDaemon = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Whether to expose the raw host /nix/var/nix/daemon-socket inside
        untrusted agent sandboxes. Defaults to false (fail-closed) so workers
        cannot escalate privileges or poison host store roots through the
        daemon socket.
      '';
    };

    workerQuota = lib.mkOption {
      type = lib.types.str;
      default = "32G";
      description = "Per-worker ZFS quota default.";
    };

    workerRefquota = lib.mkOption {
      type = lib.types.str;
      default = "16G";
      description = "Per-worker ZFS refquota default.";
    };

    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "24G";
      description = "Hard cgroup memory ceiling for sandboxed workers.";
    };

    memoryHigh = lib.mkOption {
      type = lib.types.str;
      default = "20G";
      description = "High cgroup memory throttle threshold for sandboxed workers.";
    };

    cacheDirs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "elynix-cargo-cas"
        "sccache"
        "shaders"
      ];
      description = "Shared CAS-gated cache subdirectories under <root>/cache.";
    };

    auditDir = lib.mkOption {
      type = lib.types.str;
      default = "${cfg.root}/audit";
      description = "Host-owned append-only audit log directory.";
    };

    spoolDir = lib.mkOption {
      type = lib.types.str;
      default = "${cfg.root}/ci/spool";
      description = "Drop-only (1733) bundle submission spool directory.";
    };

    allowedHostTcpPorts = lib.mkOption {
      type = lib.types.listOf lib.types.port;
      default = [ ];
      description = "Explicitly allowlisted host TCP ports reachable from the sandbox veth.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = isSafeAbsPath cfg.root;
        message = "services.elysianAgentSandbox.root must be an absolute path without '..', '\\', or '.zfs' segments.";
      }
      {
        assertion = isSafeAbsPath cfg.auditDir;
        message = "services.elysianAgentSandbox.auditDir must be an absolute path without '..', '\\', or '.zfs' segments.";
      }
      {
        assertion = isSafeAbsPath cfg.spoolDir;
        message = "services.elysianAgentSandbox.spoolDir must be an absolute path without '..', '\\', or '.zfs' segments.";
      }
      {
        assertion = builtins.all isSafeRelCacheDir cfg.cacheDirs;
        message = "services.elysianAgentSandbox.cacheDirs entries must be non-empty relative paths without '..', '\\', or '.zfs' segments.";
      }
      {
        assertion = !cfg.exposeHostNixDaemon || config.users.users ? ${cfg.user};
        message = "services.elysianAgentSandbox.exposeHostNixDaemon requires a declared host user.";
      }
    ];

    # Never expose raw host /nix/var/nix/daemon-socket by default to sandboxes.
    # Host-owned audit directory (0700 root:root) and drop-only spool (1733).
    systemd.tmpfiles.rules = [
      "d ${cfg.auditDir} 0700 root root -"
      "d ${cfg.spoolDir} 1733 root root -"
    ];

    environment.etc."elysian-sandbox/policy.json" = {
      mode = "0444";
      text = policyJson + "\n";
    };

    # Provide a read-only inspection helper without touching any host datasets.
    environment.systemPackages = [
      (pkgs.writeShellApplication {
        name = "elysian-sandbox-policy-status";
        runtimeInputs = [ pkgs.coreutils ];
        text = ''
          cat /etc/elysian-sandbox/policy.json
        '';
      })
    ];
  };
}
