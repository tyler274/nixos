# Full Cyrene software configuration with virtual hardware; not a Secure Boot,
# NVIDIA or physical ZFS-pool test. SSH inputs must already be accessible.
let
  flake = builtins.getFlake (toString ../.);
  host = flake.nixosConfigurations.Cyrene;
  sandboxCfg = host.config.services.elysianAgentSandbox;
  hasForbiddenSeg =
    p:
    builtins.any (
      s:
      let
        low = host.pkgs.lib.toLower s;
      in
      low == ".." || low == ".zfs"
    ) (host.pkgs.lib.splitString "/" p);
  # Verify negative cases trip the module assertions (.. , \, and case-insensitive .zfs)
  # without re-evaluating the full Cyrene host module graph per case.
  assertRejected =
    overrides:
    let
      lib = host.pkgs.lib;
      evald = lib.evalModules {
        modules = [
          flake.inputs.elysian-realm.nixosModules.elysian-agent-sandbox
          {
            options.assertions = lib.mkOption {
              type = lib.types.listOf lib.types.attrs;
              default = [ ];
            };
            options.systemd.tmpfiles.rules = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
            };
            options.environment.etc = lib.mkOption {
              type = lib.types.attrs;
              default = { };
            };
            options.environment.systemPackages = lib.mkOption {
              type = lib.types.listOf lib.types.package;
              default = [ ];
            };
            options.users.users = lib.mkOption {
              type = lib.types.attrs;
              default = { };
            };
            config._module.args = {
              inherit (host) pkgs;
            };
            config.services.elysianAgentSandbox = {
              enable = true;
            } // overrides;
          }
        ];
      };
    in
    builtins.any (a: !a.assertion) evald.config.assertions;
in
assert !(host.config.fileSystems ? "/home/luluco/.cache");
assert builtins.elem "d /home/luluco/.cache 0700 luluco users -" host.config.systemd.tmpfiles.rules;
assert host.config.cyrene.agentsPool.mounts."agents/elysian/host" == "/agents/elysian/host";
assert host.config.cyrene.agentsPool.mounts."agents/elysian/cache" == "/agents/elysian/cache";
assert !(host.config.cyrene.agentsPool.optionalMounts ? "agents/elysian/host");
assert !(host.config.cyrene.agentsPool.optionalMounts ? "agents/elysian/cache");
assert host.config.cyrene.agentsPool.optionalMounts."agents/elysian/vms" == "/agents/elysian/vms";
assert !(host.config.cyrene.agentsPool.optionalMounts ? "agents/coda/curie/base");
assert host.config.cyrene.agentsPool.keyFile == "/etc/zfs/keys/agents-elysian.key";
assert host.config.cyrene.agentsPool.legacyKeyFile == "/etc/zfs/keys/agents-coda.key";
assert sandboxCfg.exposeHostNixDaemon == false;
assert host.pkgs.lib.hasPrefix "/" sandboxCfg.root && !(hasForbiddenSeg sandboxCfg.root);
assert host.pkgs.lib.hasPrefix "/" sandboxCfg.auditDir && !(hasForbiddenSeg sandboxCfg.auditDir);
assert host.pkgs.lib.hasPrefix "/" sandboxCfg.spoolDir && !(hasForbiddenSeg sandboxCfg.spoolDir);
assert builtins.all (d: d != "" && !(host.pkgs.lib.hasPrefix "/" d) && !(hasForbiddenSeg d)) sandboxCfg.cacheDirs;
assert assertRejected { root = "/agents/.ZFS/root"; };
assert assertRejected { root = "/agents/../root"; };
assert assertRejected { root = "/agents/a\\b"; };
assert assertRejected { auditDir = "/agents/../audit"; };
assert assertRejected { auditDir = "/agents/.ZFS/snapshot/audit"; };
assert assertRejected { auditDir = "/agents/a\\..\\b"; };
assert assertRejected { spoolDir = "/agents/../spool"; };
assert assertRejected { spoolDir = "/agents/.zfs/spool"; };
assert assertRejected { cacheDirs = [ "../escape" ]; };
assert assertRejected { cacheDirs = [ ".ZFS/cache" ]; };
assert assertRejected { cacheDirs = [ "/abs/cache" ]; };
assert assertRejected { cacheDirs = [ "" ]; };
assert assertRejected { cacheDirs = [ "a\\b" ]; };
assert host.config.systemd.services ? "clean-stale-agent-targets";
assert !(host.config.systemd.services ? "clean-stale-coda-targets");
host.extendModules {
  modules = [ ({ lib, modulesPath, ... }: {
    imports = [ (modulesPath + "/virtualisation/qemu-vm.nix") ];
    virtualisation = { memorySize = 4096; cores = 2; diskSize = 8192; graphics = true; };
    services.xserver.videoDrivers = lib.mkOverride 40 [ "modesetting" ];
    hardware.nvidia-container-toolkit.enable = lib.mkForce false;
    environment.etc.crypttab.text = lib.mkForce "";
    boot.zswap.enable = lib.mkForce false;
    # The host's 2 GiB watermark starves a 4 GiB VM before SDDM can settle.
    boot.kernel.sysctl."vm.min_free_kbytes" = lib.mkForce 65536;
    zramSwap.enable = true;
    zramSwap.memoryPercent = 50;
    boot.zfs.requestEncryptionCredentials = lib.mkForce false;
    services.displayManager.autoLogin.enable = lib.mkForce false;
    services.smartd.enable = lib.mkForce false;
    power.ups.enable = lib.mkForce false;
    systemd.timers.docker-zfs-cleanup.enable = lib.mkForce false;
    # Isolated VM builds do not assume a host /var/cache/ccache mount.
    cyrene.worldRebuild.useCcache = lib.mkForce false;
    # Mirror kernel boot messages to serial.log alongside tty1 for headless diagnostics.
    boot.kernelParams = lib.mkAfter [ "console=ttyS0,115200" ];
  }) ];
}
