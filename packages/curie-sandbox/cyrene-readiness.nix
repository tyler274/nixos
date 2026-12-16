# Unified Cyrene Readiness & Compatibility Dashboard (`.#curie-cyrene-readiness`).
{
  lib,
  pkgs,
  curieAbiOracle,
  curieDistroOracle,
  curieRtBench,
  curieQemuDebug,
  curiePerfBench,
}:

let
  runner = pkgs.writeShellScriptBin "curie-cyrene-readiness" ''
    export PATH="${
      lib.makeBinPath [
        curieAbiOracle
        curieDistroOracle
        curieRtBench
        curieQemuDebug
        curiePerfBench
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_ABI_ORACLE_BIN="''${CURIE_ABI_ORACLE_BIN:-${curieAbiOracle}/bin/curie-abi-oracle}"
    export CURIE_DISTRO_ORACLE_BIN="''${CURIE_DISTRO_ORACLE_BIN:-${curieDistroOracle}/bin/curie-distro-oracle}"
    export CURIE_RT_BENCH_BIN="''${CURIE_RT_BENCH_BIN:-${curieRtBench}/bin/curie-rt-bench}"
    export CURIE_QEMU_DEBUG_BIN="''${CURIE_QEMU_DEBUG_BIN:-${curieQemuDebug}/bin/curie-qemu-debug}"
    export CURIE_PERF_BENCH_BIN="''${CURIE_PERF_BENCH_BIN:-${curiePerfBench}/bin/curie-perf-bench}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_cyrene_readiness.py} "$@"
  '';
in
{
  curie-cyrene-readiness = runner;
}
