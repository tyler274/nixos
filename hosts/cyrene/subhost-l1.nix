# Cyrene L1 nested-SVM Elysian developer environment (DAB-1848, M45.4).
#
# Imports the upstream `elysianDevEnv` module from `elysian-realm`, eliminating
# the duplicated local `modules/services/elysian-subhost-vm.nix`. Preserves
# Cyrene's M28.6 storage denylist (`144d:a80a`, `144d:a80c`, `rpool`),
# Polkit single-sudo L0 delegation, read-only `virtiofsd` cache share under
# `/agents/elysian/cache`, and leaves all existing Cyrene CI runners untouched.
{
  config,
  inputs,
  pkgs,
  ...
}:
{
  imports = [
    inputs.elysian-realm.nixosModules.elysianDevEnv
  ];

  services.elysianDevEnv = {
    enable = true;
    devUsers = [ "luluco" ];
    stateDir = "/agents/elysian/vms";
    vcpus = 8;
    memoryMiB = 32768;
    # Decoupled self-booting L1 via l1-root.raw's writable GPT/ESP PhiLia093 partition
    # (bootindex=1 on l1nvme, Elysia 7.4.0 default + Linux 6.18 fallback); avoids
    # direct-mutable's unseeded boot/current failure on first boot while keeping
    # elysian-subhost-update-boot available for optional mutable boot-slot updates.
    bootMode = "uefi-philia093";
  };

  services.elysianSubhostVm = {
    autoStart = false;
    tmpDir = "/agents/elysian/vms/.tmp";
    vsockCid = 3;
    baseImagePackage =
      inputs.elysian-realm.packages.${pkgs.stdenv.hostPlatform.system}.subhost-l1-image;
    authorizedKeys = config.services.mole-sandbox.authorizedKeys ++ [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGrRFYG3kN1QpM3wReZrLNlOxxD8xAfkJghEBAzU6iym luluco@cyrene"
    ];
    authorizedKeysFile = "/agents/elysian/vms/authorized_keys";
    sshForwardPort = 2222;
    sharedCacheReadOnlyDir = "/agents/elysian/cache";
    requireNestedVirt = true;
    requireTpm2 = true;
    enablePolkitDelegation = true;
  };

  # Least-privilege read-only access for `elysian-dev-env logs` without sudo
  # (agents/elysian/vms uses ZFS acltype=posix, xattr=sa). Grants traverse-only
  # on stateDir and recursive read/traverse + default inheritance on logs, so
  # luluco cannot read l1-root.raw, authorized_keys, or TPM state.
  systemd.tmpfiles.rules = [
    "a+ /agents/elysian/vms - - - - u:luluco:--x"
    "a+ /agents/elysian/vms/logs - - - - d:u:luluco:r-x"
    "A+ /agents/elysian/vms/logs - - - - u:luluco:r-X"
  ];
}
