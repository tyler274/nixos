# Moss Developer MCP Server (`.#curie-moss-dev-mcp`, M7.7c).
{
  lib,
  pkgs,
  curieAbiOracle,
  curieDistroOracle,
  curiePerfBench,
  curieQemuDebug,
  curieZfsOracle,
  curieRedteam,
  curieCyreneReadiness,
}:

let
  runner = pkgs.writeShellScriptBin "curie-moss-dev-mcp" ''
    export PATH="${
      lib.makeBinPath [
        curieAbiOracle
        curieDistroOracle
        curiePerfBench
        curieQemuDebug
        curieZfsOracle
        curieRedteam
        curieCyreneReadiness
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_ABI_ORACLE_BIN="''${CURIE_ABI_ORACLE_BIN:-${curieAbiOracle}/bin/curie-abi-oracle}"
    export CURIE_DISTRO_ORACLE_BIN="''${CURIE_DISTRO_ORACLE_BIN:-${curieDistroOracle}/bin/curie-distro-oracle}"
    export CURIE_PERF_BENCH_BIN="''${CURIE_PERF_BENCH_BIN:-${curiePerfBench}/bin/curie-perf-bench}"
    export CURIE_QEMU_DEBUG_BIN="''${CURIE_QEMU_DEBUG_BIN:-${curieQemuDebug}/bin/curie-qemu-debug}"
    export CURIE_ZFS_ORACLE_BIN="''${CURIE_ZFS_ORACLE_BIN:-${curieZfsOracle}/bin/curie-zfs-oracle}"
    export CURIE_REDTEAM_BIN="''${CURIE_REDTEAM_BIN:-${curieRedteam}/bin/curie-redteam}"
    export CURIE_CYRENE_READINESS_BIN="''${CURIE_CYRENE_READINESS_BIN:-${curieCyreneReadiness}/bin/curie-cyrene-readiness}"
    exec ${pkgs.python3}/bin/python3 -B ${./moss_dev_mcp.py} "$@"
  '';
in
{
  curie-moss-dev-mcp = runner;
}
