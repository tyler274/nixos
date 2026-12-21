# Vulkan 1.4 / VK_KHR_cooperative_matrix & wgpu/Burn/CubeCL GPU oracle
# (`.#curie-gpu-vulkan-oracle`, DAB-623).
{
  lib,
  pkgs,
  curieFirecracker,
}:

let
  pyLib = pkgs.runCommand "curie-gpu-vulkan-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_gpu_vulkan_oracle.py} $out/curie_gpu_vulkan_oracle.py
  '';

  runner = pkgs.writeShellScriptBin "curie-gpu-vulkan-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_gpu_vulkan_oracle.py "$@"
  '';
in
{
  curie-gpu-vulkan-oracle = runner;
  curie-gpu-vulkan-oracle-pylib = pyLib;
}
