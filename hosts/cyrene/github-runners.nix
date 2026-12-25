# Cyrene host configuration for hardened owner-only self-hosted KVM runners (DAB-810, DAB-1364).
{ ... }:
{
  imports = [ ../../modules/nixos/elyos-github-runners.nix ];

  services.elyosGithubRunners = {
    enable = true;
    gpuAccess = true;
    memoryMax = "12G";
    cpuQuota = "1000%";
    # Keep `elysia` and `elysian-realm` suffixes intact so existing systemd units
    # (`github-runner-cyrene-elysia`, `github-runner-cyrene-elysian-realm`) do not rename.
    repos = {
      elysia = "https://github.com/tyler274/Elysia";
      elysia-2 = "https://github.com/tyler274/Elysia";
      elysia-3 = "https://github.com/tyler274/Elysia";
      elysian-realm = "https://github.com/tyler274/elysian-realm";
      elysian-realm-2 = "https://github.com/tyler274/elysian-realm";
    };
  };
}
