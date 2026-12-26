# Cyrene host configuration for hardened owner-only self-hosted KVM runners (DAB-810, DAB-1364, DAB-1474).
{ lib, inputs, ... }:
let
  agentsPoolCreated = (import ./zfs/lib.nix { inherit lib; }).agentsPoolCreated;
in
{
  imports = [ inputs.elysian-realm.nixosModules.elyos-github-runners ];

  services.elyosGithubRunners = {
    enable = true;
    gpuAccess = true;
    memoryMax = "12G";
    cpuQuota = "1000%";
    sccacheMaxSize = "128G";
    tokenFile = "/var/lib/github-runners/pat.token";
    # Keep `elysia` and `elysian-realm` suffixes intact so existing systemd units
    # (`github-runner-cyrene-elysia`, `github-runner-cyrene-elysian-realm`) do not rename.
    repos = {
      elysia = "https://github.com/tyler274/Elysia";
      elysia-2 = "https://github.com/tyler274/Elysia";
      elysia-3 = "https://github.com/tyler274/Elysia";
      elysian-realm = "https://github.com/tyler274/elysian-realm";
      elysian-realm-2 = "https://github.com/tyler274/elysian-realm";
      nixos = "https://github.com/tyler274/nixos";
      nixos-2 = "https://github.com/tyler274/nixos";
    };
  }
  // lib.optionalAttrs agentsPoolCreated {
    workDirRoot = "/agents/elysian/ci/github-runners";
    cacheDirRoot = "/agents/elysian/cache/github-runners";
    requiredUnits = [ "agents-pool.service" ];
  };
}
