{
  lib,
  ...
}:

let
  cyreneZfs = import ./lib.nix { inherit lib; };
  inherit (cyreneZfs)
    snapshotRetention
    unsnapshottedHomeDatasets
    agentsPoolCreated
    ;

  unsnapshottedSanoidEntries = lib.genAttrs unsnapshottedHomeDatasets (_: {
    autosnap = false;
    autoprune = false;
  });

  # Agent worktrees, read-only base origins, and host-owned audit logs are
  # snapshotted so bad edits or tampering can be inspected and rolled back.
  # Build output, CI scratch, caches, workers, and VM scratch are rebuildable
  # churn and are not snapshotted automatically.
  # While the pool is absent sanoid only warns about these, and the module's
  # `zfs allow` pre-steps are failure-tolerant, so rpool snapshots still run.
  agentsSanoidEntries = lib.optionalAttrs agentsPoolCreated (
    lib.genAttrs [ "agents/elysian/src" "agents/elysian/base" "agents/elysian/audit" ] (_: {
      autosnap = true;
      autoprune = true;
      hourly = 48;
      daily = 14;
      monthly = 0;
      yearly = 0;
    })
  )
  // lib.optionalAttrs agentsPoolCreated (
    lib.genAttrs
      [
        "agents/ccache"
        "agents/elysian/build"
        "agents/elysian/ci"
        "agents/elysian/host"
        "agents/elysian/workers"
        "agents/elysian/cache"
        "agents/elysian/vms"
      ]
      (_: {
        autosnap = false;
        autoprune = false;
      })
  );
in
{
  services.sanoid = {
    enable = true;
    interval = "hourly";

    datasets = unsnapshottedSanoidEntries // agentsSanoidEntries // {
      # Home: longer retention; recursive covers all per-user sub-datasets
      # automatically - no per-user entry needed when new users are added.
      "rpool/nixos/home" = {
        autoprune = true;
        autosnap = true;
        inherit (snapshotRetention)
          hourly
          daily
          monthly
          yearly
          ;
        recursive = true;
      };

      "rpool/nixos/tmp" = {
        autosnap = false;
        autoprune = false;
      };

      "rpool/nixos/root" = {
        autoprune = true;
        autosnap = true;
        inherit (snapshotRetention)
          hourly
          daily
          monthly
          yearly
          ;
      };

      "rpool/nixos/var" = {
        autoprune = true;
        autosnap = true;
        inherit (snapshotRetention)
          hourly
          daily
          monthly
          yearly
          ;
        recursive = true;
      };
    };
  };
}
