# Cyrene L1 nested-SVM Elysian sub-host lab VM activation (DAB-1531, M28.7).
#
# Enables the hardened `services.elysianSubhostVm` unit definitions with manual
# lifecycle only (`autoStart = false`), backed strictly by ZFS CoW clones under
# `agents/elysian/vms` (zero `/tmp` or `rpool` disk usage). All 7 existing
# Cyrene host CI runners (`./github-runners.nix`) remain untouched.
{
  services.elysianSubhostVm = {
    enable = true;
    autoStart = false;
    vcpus = 8;
    memoryMiB = 32768;
    vsockCid = 3;
    requireNestedVirt = true;
    requireTpm2 = true;
  };
}
