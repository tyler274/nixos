{ pkgs }:

let
  fc = pkgs.callPackage ./firecracker.nix { };
in
{
  curie-firecracker = fc.runner;
  curie-firecracker-guest = fc.guest;
  curie-firecracker-check = fc.check;
  curie-qemu-debug = fc.qemuDebug;
  curie-symbolize = fc.symbolizeCli;
  curie-zfs-sandbox = fc.zfsSandbox;
  inherit (fc) mkStoreSquashfs mkFirecrackerInitrd;
}
