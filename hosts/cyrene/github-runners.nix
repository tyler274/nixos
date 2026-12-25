# Cyrene host configuration for hardened owner-only self-hosted KVM runners (DAB-810).
{ ... }:
{
  imports = [ ../../modules/nixos/elyos-github-runners.nix ];

  services.elyosGithubRunners = {
    enable = true;
    gpuAccess = true;
    memoryMax = "24G";
    cpuQuota = "1600%";
  };
}
