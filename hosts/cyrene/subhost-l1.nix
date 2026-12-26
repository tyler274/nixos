# Cyrene L1 nested-SVM Elysian sub-host lab VM activation (DAB-1531, DAB-1540).
#
# Declaratively wires the hardened `services.elysianSubhostVm` units with manual
# lifecycle only (`autoStart = false`), automatic golden base provisioning from
# `elysian-realm`'s `subhost-l1-image`, declarative ED25519 SSH public keys,
# loopback-only SSH forwarding, and a read-only `virtiofsd` host cache share
# under `/agents/elysian/cache`. All 7 existing Cyrene host CI runners remain
# untouched.
{
  config,
  inputs,
  pkgs,
  ...
}:
{
  services.elysianSubhostVm = {
    enable = true;
    autoStart = false;
    vcpus = 8;
    memoryMiB = 32768;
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
  };
}
