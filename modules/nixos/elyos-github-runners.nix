# Hardened owner-only self-hosted KVM GitHub Actions runners for ElyOS repos (DAB-810).
#
# Defense-in-depth layers:
# 1. GitHub repo settings: fork-pr-contributor-approval = all_external_contributors,
#    protected `cyrene-kvm` environment, and CYRENE_KVM_ENABLED=false until armed.
# 2. Dedicated unprivileged `github-runner` user (only `kvm` extra group), ephemeral
#    single-job runners, strict systemd sandboxing, declarative tmpfiles directories
#    ordered before mount namespacing, and ConditionPathExists on tokenFile.
# 3. Root-owned immutable Nix-store pre-job hook (ACTIONS_RUNNER_HOOK_JOB_STARTED)
#    that fails closed before actions/checkout or any job step executes.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.elyosGithubRunners;
  hostSlug = lib.toLower config.networking.hostName;

  allowedRepos = [
    "tyler274/Elysia"
    "tyler274/elysian-realm"
    "tyler274/PhiLia093"
    "tyler274/ElyLD"
    "tyler274/ElyMalloc"
    "tyler274/nixos"
  ];

  # Standalone Python gate script (also tested directly by tests/test_github_runner_gate.py).
  preJobGateSource = ''
    #!${pkgs.python3}/bin/python3
    import json
    import os
    import sys

    ALLOWED_REPOS = frozenset(${builtins.toJSON allowedRepos})
    ALLOWED_ACTOR = ${builtins.toJSON cfg.allowedActor}
    ALLOWED_EVENTS = frozenset({
        "push",
        "pull_request",
        "workflow_dispatch",
        "repository_dispatch",
        "schedule",
    })
    ALLOWED_SCHEDULE_REFS = frozenset({
        "refs/heads/master",
        "refs/heads/main",
        "refs/heads/main3",
    })


    def deny(reason: str) -> int:
        print(f"cyrene-runner-gate: DENIED ({reason})", file=sys.stderr)
        return 1


    def evaluate_env(env: dict[str, str]) -> tuple[bool, str]:
        if not ALLOWED_ACTOR:
            return False, "allowed_actor_empty"

        repo = env.get("GITHUB_REPOSITORY", "")
        if repo not in ALLOWED_REPOS:
            return False, f"repo_not_allowed:{repo!r}"

        actor = env.get("GITHUB_ACTOR", "")
        if actor != ALLOWED_ACTOR:
            return False, f"actor_not_allowed:{actor!r}"

        triggering_actor = env.get("GITHUB_TRIGGERING_ACTOR", "")
        if triggering_actor and triggering_actor != ALLOWED_ACTOR:
            return False, f"triggering_actor_not_allowed:{triggering_actor!r}"

        event_name = env.get("GITHUB_EVENT_NAME", "")
        if event_name not in ALLOWED_EVENTS:
            return False, f"event_not_allowed:{event_name!r}"

        event_path = env.get("GITHUB_EVENT_PATH", "")
        if not event_path or not os.path.isfile(event_path):
            return False, "event_path_missing"

        try:
            with open(event_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError) as exc:
            return False, f"event_json_invalid:{exc.__class__.__name__}"

        if not isinstance(payload, dict):
            return False, "event_payload_not_object"

        if event_name == "pull_request":
            pr = payload.get("pull_request")
            sender = payload.get("sender")
            if not isinstance(pr, dict) or not isinstance(sender, dict):
                return False, "pr_payload_missing"
            head = pr.get("head")
            head_repo = head.get("repo") if isinstance(head, dict) else None
            head_full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
            if head_full_name != repo:
                return False, f"fork_pr_denied:{head_full_name!r}"
            pr_user = pr.get("user")
            pr_login = pr_user.get("login") if isinstance(pr_user, dict) else None
            if pr_login != ALLOWED_ACTOR:
                return False, f"pr_author_not_allowed:{pr_login!r}"
            sender_login = sender.get("login")
            if sender_login != ALLOWED_ACTOR:
                return False, f"pr_sender_not_allowed:{sender_login!r}"
            return True, "allow_pull_request"

        if event_name in ("push", "workflow_dispatch", "repository_dispatch"):
            sender = payload.get("sender")
            sender_login = sender.get("login") if isinstance(sender, dict) else None
            if sender_login != ALLOWED_ACTOR:
                return False, f"sender_not_allowed:{sender_login!r}"
            return True, f"allow_{event_name}"

        if event_name == "schedule":
            ref = env.get("GITHUB_REF", "")
            if ref not in ALLOWED_SCHEDULE_REFS:
                return False, f"schedule_ref_not_allowed:{ref!r}"
            if actor != ALLOWED_ACTOR:
                return False, f"schedule_actor_not_allowed:{actor!r}"
            return True, "allow_schedule"

        return False, "unhandled_event"


    def main() -> int:
        allowed, reason = evaluate_env(dict(os.environ))
        if not allowed:
            return deny(reason)
        print(f"cyrene-runner-gate: ALLOWED ({reason})", file=sys.stderr)
        return 0


    if __name__ == "__main__":
        sys.exit(main())
  '';

  preJobGatePy = pkgs.writeScript "cyrene-runner-pre-job-gate.py" preJobGateSource;

  # GitHub Actions Runner rejects hook scripts that do not end in `.sh`.
  preJobGateHook = pkgs.writeShellScript "cyrene-runner-pre-job-gate.sh" ''
    exec ${pkgs.python3}/bin/python3 ${preJobGatePy} "$@"
  '';

  # Fail-open post-job telemetry hook logging sccache hits/misses/non-cacheable
  # counts and actual SCCACHE_DIR disk usage without ever failing a CI job.
  postJobStatsHook = pkgs.writeShellScript "cyrene-runner-post-job-stats.sh" ''
    set +e
    echo "=== cyrene-runner sccache stats ==="
    ${pkgs.sccache}/bin/sccache --show-stats || true
    if [ -n "''${SCCACHE_DIR:-}" ] && [ -d "$SCCACHE_DIR" ]; then
      echo "=== cyrene-runner SCCACHE_DIR disk usage ==="
      ${pkgs.coreutils}/bin/du -sh "$SCCACHE_DIR" || true
    fi
    exit 0
  '';

  runnerPackages =
    with pkgs;
    [
      nix
      git
      gh
      qemu
      firecracker
      swtpm
      OVMF.fd
      e2fsprogs
      dosfstools
      mtools
      python3
      jq
      curl
      wget
      gawk
      diffutils
      findutils
      which
      util-linux
      procps
      bzip2
      openssh
      file
      zstd
      cacert
      unzip
      llvm
      lld
      gnumake
      gcc
      pkg-config
      rustup
      sccache
      coreutils
      gnutar
      xz
      yq-go
      bash
    ]
    # `pkgs.opensbi` only supports riscv64/riscv32 hostPlatform in nixpkgs.
    ++ lib.optional pkgs.stdenv.hostPlatform.isRiscV pkgs.opensbi
    ++ lib.optional cfg.gpuAccess pkgs.vulkan-tools;

  mkRunner = name: url: {
    enable = true;
    inherit url;
    tokenFile = cfg.tokenFile;
    ephemeral = true;
    replace = true;
    extraLabels = [
      "elyos-kvm"
      "${hostSlug}-kvm"
      "kvm"
      "x86_64"
    ]
    ++ lib.optionals cfg.gpuAccess [
      "${hostSlug}-gpu"
      "vulkan-hw"
    ];
    user = cfg.user;
    group = cfg.group;
    workDir = "${cfg.workDirRoot}/${name}";
    extraPackages = runnerPackages;
    extraEnvironment = {
      ACTIONS_RUNNER_HOOK_JOB_STARTED = "${preJobGateHook}";
      ACTIONS_RUNNER_HOOK_JOB_COMPLETED = "${postJobStatsHook}";
      SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      NIX_SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      # Disable incremental compilation so sccache can cache dev/test/clippy
      # rustc invocations (rustc -C incremental is non-cacheable by sccache).
      CARGO_INCREMENTAL = "0";
      CARGO_HOME = "${cfg.cacheDirRoot}/cargo";
      # Isolate RUSTUP_HOME per slot: rustup is not concurrent-writer safe
      # (parallel component installs race with Directory not empty / os error 39).
      RUSTUP_HOME = "${cfg.cacheDirRoot}/rustup-${name}";
      RUSTC_WRAPPER = "sccache";
      SCCACHE_DIR = "${cfg.cacheDirRoot}/sccache";
      SCCACHE_CACHE_SIZE = cfg.sccacheMaxSize;
      # Keep TMPDIR outside workDir: ephemeral runner restarts wipe workDir,
      # removing workDir/.tmp and causing ENOENT in sccache/rustc.
      TMPDIR = "${cfg.cacheDirRoot}/tmp-${name}";
      # Isolate each runner's sccache daemon on its own Unix socket inside PrivateTmp=true
      # so parallel slots never share default TCP 127.0.0.1:4226 (which causes cross-runner
      # EROFS under ProtectSystem=strict + per-slot ReadWritePaths).
      SCCACHE_SERVER_UDS = "/tmp/sccache-${name}.sock";
    }
    // lib.optionalAttrs config.programs.nix-ld.enable {
      NIX_LD = "/run/current-system/sw/share/nix-ld/lib/ld.so";
      NIX_LD_LIBRARY_PATH = "/run/current-system/sw/share/nix-ld/lib";
    }
    # Do not set VK_ICD_FILENAMES globally so cross-vendor tests can select
    # NVIDIA, AMD Radeon, or Lavapipe ICDs from this directory individually.
    // lib.optionalAttrs cfg.gpuAccess {
      ELYSIAN_VULKAN_ICD_DIR = "/run/opengl-driver/share/vulkan/icd.d";
    };
    serviceOverrides = {
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      # nixpkgs defaults PrivateDevices=true which hides /dev/kvm and
      # /dev/net/tun; DevicePolicy="closed" + explicit DeviceAllow below
      # enforces strict device whitelisting.
      PrivateDevices = lib.mkForce false;
      # nixpkgs defaults PrivateUsers=true which unmaps the supplementary kvm
      # group on hosts where /dev/kvm is 0660 root:kvm; NoNewPrivileges,
      # CapabilityBoundingSet="", RestrictSUIDSGID, RestrictNamespaces,
      # ProtectSystem="strict", and ProtectHome=true preserve confinement.
      PrivateUsers = lib.mkForce false;
      NoNewPrivileges = true;
      CapabilityBoundingSet = lib.mkForce "";
      DevicePolicy = "closed";
      DeviceAllow = [
        "/dev/kvm rw"
        "/dev/net/tun rw"
        "/dev/null rw"
        "/dev/zero rw"
        "/dev/urandom r"
        "/dev/random r"
        "char-pts rw"
      ]
      ++ lib.optionals cfg.gpuAccess [
        "/dev/dri/renderD128 rw"
        "/dev/dri/renderD129 rw"
        "/dev/nvidia0 rw"
        "/dev/nvidiactl rw"
        "/dev/nvidia-modeset rw"
        "/dev/nvidia-uvm rw"
        "/dev/nvidia-uvm-tools rw"
        "/dev/nvidia-caps/nvidia-cap1 r"
        "/dev/nvidia-caps/nvidia-cap2 r"
      ];
      MemoryMax = cfg.memoryMax;
      CPUQuota = cfg.cpuQuota;
      # nixpkgs sets Restart=on-success, which leaves the runner permanently
      # failed after transient GitHub session-conflict or registration-delete
      # exits (status=1/FAILURE). Always restart with a bounded burst limit.
      Restart = lib.mkForce "always";
      RestartSec = lib.mkForce "15s";
      ReadWritePaths = [
        "${cfg.workDirRoot}/${name}"
        "${cfg.cacheDirRoot}/cargo"
        "${cfg.cacheDirRoot}/rustup-${name}"
        "${cfg.cacheDirRoot}/tmp-${name}"
        "${cfg.cacheDirRoot}/sccache"
        "/nix/var/nix/daemon-socket"
      ];
      # Keep nixpkgs github-runner's stricter StateDirectoryMode = "0700" for
      # per-runner state; workDirRoot and cacheDirRoot are prepared by
      # elyos-github-runners-dirs.service (0750 root:<group>) so the runner user
      # cannot replace tokenFile or remove root dirs while traversing into slots.
    };
  };
in
{
  options.services.elyosGithubRunners = {
    enable = lib.mkEnableOption "hardened owner-only self-hosted KVM GitHub Actions runners for ElyOS repositories (inactive until tokenFile exists)";

    gpuAccess = lib.mkEnableOption "opt-in GPU render-node and NVIDIA Vulkan device access for hardware CUDA-over-Vulkan CI testing";

    tokenFile = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/github-runners/pat.token";
      description = "Path to the GitHub PAT or runner registration token file (never committed to git).";
    };

    workDirRoot = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/github-runners";
      description = "Root directory holding per-repo runner work directories.";
    };

    cacheDirRoot = lib.mkOption {
      type = lib.types.str;
      default = "${cfg.workDirRoot}/shared-cache";
      description = "Root directory holding persistent shared cargo/sccache caches and per-slot rustup/tmp directories.";
    };

    sccacheMaxSize = lib.mkOption {
      type = lib.types.str;
      default = "40G";
      description = "Maximum on-disk size for the shared sccache directory (SCCACHE_CACHE_SIZE).";
    };

    requiredUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Systemd units that must succeed before runner directory setup and runner services start.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "github-runner";
      description = "Dedicated unprivileged system user running the self-hosted GitHub Actions runners.";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "github-runner";
      description = "Primary group for the self-hosted GitHub Actions runner user and work directories.";
    };

    allowedActor = lib.mkOption {
      type = lib.types.str;
      default = "tyler274";
      description = "Exact GitHub login permitted to execute jobs on the self-hosted runners.";
    };

    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "16G";
      description = "Per-runner systemd MemoryMax limit.";
    };

    cpuQuota = lib.mkOption {
      type = lib.types.str;
      default = "800%";
      description = "Per-runner systemd CPUQuota limit.";
    };

    repos = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        elysia = "https://github.com/tyler274/Elysia";
        elysian-realm = "https://github.com/tyler274/elysian-realm";
      };
      description = "Mapping of runner name suffix to allowed GitHub repository URL. Optional entries may include philia093, elyld, and elymalloc.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = hostSlug != "";
        message = "services.elyosGithubRunners requires a non-empty networking.hostName.";
      }
      {
        assertion = cfg.allowedActor != "";
        message = "services.elyosGithubRunners.allowedActor must be non-empty.";
      }
      {
        assertion = lib.all (url: lib.any (repo: url == "https://github.com/${repo}") allowedRepos) (
          lib.attrValues cfg.repos
        );
        message = "services.elyosGithubRunners.repos may only target allowlisted tyler274 ElyOS repositories.";
      }
    ];

    users.groups.${cfg.group} = { };
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      extraGroups = [ "kvm" ] ++ lib.optional cfg.gpuAccess "render";
      home = cfg.workDirRoot;
      createHome = false;
      description = "Unprivileged self-hosted GitHub Actions KVM runner";
    };

    nix.settings.allowed-users = lib.mkAfter [ cfg.user ];
    programs.nix-ld.enable = lib.mkDefault true;

    # Keep tmpfiles managing only dirname(tokenFile) when it lives outside
    # workDirRoot (e.g. /var/lib/github-runners/pat.token while work/cache sit
    # on /agents/elysian/*).
    systemd.tmpfiles.rules =
      let
        tokenDir = builtins.dirOf cfg.tokenFile;
      in
      lib.optional (tokenDir != cfg.workDirRoot) "d ${tokenDir} 0750 root ${cfg.group} -";

    services.github-runners = lib.mapAttrs' (
      name: url: lib.nameValuePair "${hostSlug}-${name}" (mkRunner name url)
    ) cfg.repos;

    # Fail-closed mount guard + directory creation ordered after requiredUnits
    # (such as agents-pool.service) and before runner mount namespacing runs.
    systemd.services = {
      elyos-github-runners-dirs = {
        description = "Verify mounts and prepare ElyOS GitHub runner directories";
        after = [ "systemd-tmpfiles-setup.service" ] ++ cfg.requiredUnits;
        requires = cfg.requiredUnits;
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
          for target in ${lib.escapeShellArg cfg.workDirRoot} ${lib.escapeShellArg cfg.cacheDirRoot}; do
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
                    echo "elyos-github-runners-dirs: refusing to use unmounted /agents path '$target' (probe='$probe', source='$src')" >&2
                    exit 1
                    ;;
                esac
                ;;
            esac
          done
          install -d -m 0750 -o root -g ${lib.escapeShellArg cfg.group} \
            ${lib.escapeShellArg cfg.workDirRoot} \
            ${lib.escapeShellArg cfg.cacheDirRoot}
          install -d -m 0750 -o ${lib.escapeShellArg cfg.user} -g ${lib.escapeShellArg cfg.group} \
            ${lib.escapeShellArg "${cfg.cacheDirRoot}/cargo"} \
            ${lib.escapeShellArg "${cfg.cacheDirRoot}/sccache"} \
            ${lib.concatMapStringsSep " " (
              name:
              "${lib.escapeShellArg "${cfg.workDirRoot}/${name}"} ${lib.escapeShellArg "${cfg.cacheDirRoot}/rustup-${name}"} ${lib.escapeShellArg "${cfg.cacheDirRoot}/tmp-${name}"}"
            ) (lib.attrNames cfg.repos)}
        '';
      };
    }
    // lib.mapAttrs' (
      name: _url:
      lib.nameValuePair "github-runner-${hostSlug}-${name}" {
        requires = [ "elyos-github-runners-dirs.service" ] ++ cfg.requiredUnits;
        after = [ "elyos-github-runners-dirs.service" ] ++ cfg.requiredUnits;
        unitConfig = {
          ConditionPathExists = cfg.tokenFile;
          StartLimitIntervalSec = 300;
          StartLimitBurst = 10;
        };
      }
    ) cfg.repos;
  };
}
