{ lib, inputs, ... }:

{
  cyrene.agentsPool = {
    enable = (import ./lib.nix { inherit lib; }).agentsPoolCreated;
    disk = "/dev/disk/by-id/nvme-Samsung_SSD_980_PRO_2TB_S6B0NL0TA08502B";
    dataset = "agents/elysian";
    keyFile = "/etc/zfs/keys/agents-elysian.key";
    legacyKeyFile = "/etc/zfs/keys/agents-coda.key";
    mounts = {
      "agents/ccache" = "/var/cache/ccache";
      "agents/elysian/src" = "/agents/elysian/src";
      "agents/elysian/build" = "/agents/elysian/build";
      "agents/elysian/ci" = "/agents/elysian/ci";
      "agents/elysian/cache" = "/agents/elysian/cache";
      "agents/elysian/host" = "/agents/elysian/host";
    };
    optionalMounts = {
      # Declarative agents/elysian/* hierarchy (see cutover-agents-elysian.sh).
      # Optional so boot/mount succeeds before the one-time dataset creation.
      "agents/elysian/base" = "/agents/elysian/base";
      "agents/elysian/workers" = "/agents/elysian/workers";
      "agents/elysian/vms" = "/agents/elysian/vms";
      "agents/elysian/audit" = "/agents/elysian/audit";
    };
  };

  imports = [
    inputs.elysian-realm.nixosModules.agents-pool
    ./boot.nix
    ./filesystems.nix
    ./game-home.nix
    ./maintenance.nix
    ./sanoid.nix
    ./syncoid.nix
    ./home.nix
  ];
}
