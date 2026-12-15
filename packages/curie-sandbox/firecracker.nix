# Sub-second Firecracker x86_64 microVM guest and host runner for Curie (TYL-139/140).
#
# Builds:
#   - `guest`: nixpkgs vmlinux + busybox initrd + zstd read-only /nix/store SquashFS
#   - `runner`: `curie-firecracker` CLI with serial capture, sentinel exit codes,
#               hard timeout, and `--gdb` QEMU fallback
#   - `zfsSandbox`: `curie-zfs-sandbox` space-conserving ZFS CoW clone CLI
#   - `check`: KVM-gated derivation that boots the smoke guest end-to-end
{
  lib,
  pkgs,
  callPackage,
  linuxPackages,
  firecracker,
  qemu_kvm,
  python3,
  coreutils,
  bash,
  gnugrep,
  binutils-unwrapped,
  llvmPackages,
  buildEnv,
  runCommand,
  writeShellScriptBin,
  vcpus ? 2,
  memMib ? 512,
  defaultSuite ? "smoke",
  sentinel ? "CURIE_FC_EXIT=",
}:

let
  storeLib = callPackage ./squashfs-store.nix { inherit linuxPackages; };
  kernel = linuxPackages.kernel;
  vmlinux = "${kernel.dev}/vmlinux";

  guestTools = buildEnv {
    name = "curie-fc-guest-tools";
    paths = [
      bash
      coreutils
      gnugrep
    ];
    ignoreCollisions = true;
  };

  smokeSuite = writeShellScriptBin "curie-fc-suite" ''
    set -euo pipefail
    export PATH="${guestTools}/bin:$PATH"
    suite="''${1:-${defaultSuite}}"
    echo "==> curie-fc-suite=$suite kernel=$(uname -r) arch=$(uname -m)"

    case "$suite" in
      smoke)
        # Verify /nix/store is mounted read-only SquashFS and /tmp is writable tmpfs.
        grep -q ' /nix/store squashfs ro,' /proc/mounts
        grep -q ' /tmp tmpfs rw,' /proc/mounts
        if touch /nix/store/.curie-ro-check 2>/dev/null; then
          echo "FAIL: /nix/store is unexpectedly writable" >&2
          exit 1
        fi
        printf 'curie-smoke-ok\n' > /tmp/curie-rw-check
        test "$(cat /tmp/curie-rw-check)" = "curie-smoke-ok"
        echo "PASS: read-only /nix/store SquashFS + writable /tmp tmpfs verified"
        ;;
      *)
        echo "FAIL: unknown curie suite: $suite" >&2
        exit 2
        ;;
    esac
  '';

  rootfs = storeLib.mkStoreSquashfs {
    fileName = "curie-fc-rootfs";
    storeContents = [
      smokeSuite
      guestTools
    ];
  };

  initrd = storeLib.mkFirecrackerInitrd {
    inherit kernel defaultSuite sentinel;
    entrypoint = "${smokeSuite}/bin/curie-fc-suite";
    extraToolsPath = "${guestTools}/bin";
  };

  guest = runCommand "curie-firecracker-guest" { } ''
    mkdir -p $out
    ln -s ${vmlinux} $out/vmlinux
    ln -s ${initrd} $out/initrd
    ln -s ${rootfs} $out/rootfs.squashfs
    printf '%s\n' ${lib.escapeShellArg defaultSuite} > $out/default-suite
    printf '%s\n' ${lib.escapeShellArg sentinel} > $out/sentinel
  '';

  # Keep all sandbox Python modules in one directory so relative imports
  # (`import symbolize`) and `gdb_moss.py` paths resolve reliably from the store.
  pyLib = runCommand "curie-sandbox-pylib" { } ''
    mkdir -p $out
    cp ${./curie_firecracker.py} $out/curie_firecracker.py
    cp ${./symbolize.py} $out/symbolize.py
    cp ${./curie_qemu_debug.py} $out/curie_qemu_debug.py
    cp ${./gdb_moss.py} $out/gdb_moss.py
    cp ${./zfs_cow_sandbox.py} $out/zfs_cow_sandbox.py
  '';

  symbolizerBins = [
    llvmPackages.bintools-unwrapped
    binutils-unwrapped
  ];

  runner = writeShellScriptBin "curie-firecracker" ''
    export PATH="${
      lib.makeBinPath (
        [
          python3
          firecracker
          qemu_kvm
          coreutils
        ]
        ++ symbolizerBins
      )
    }:$PATH"
    export CURIE_FC_GUEST="''${CURIE_FC_GUEST:-${guest}}"
    export CURIE_FC_VCPUS="''${CURIE_FC_VCPUS:-${toString vcpus}}"
    export CURIE_FC_MEM_MIB="''${CURIE_FC_MEM_MIB:-${toString memMib}}"
    exec ${python3}/bin/python3 -B ${pyLib}/curie_firecracker.py "$@"
  '';

  qemuDebug = writeShellScriptBin "curie-qemu-debug" ''
    export PATH="${
      lib.makeBinPath (
        [
          python3
          qemu_kvm
          coreutils
        ]
        ++ symbolizerBins
      )
    }:$PATH"
    exec ${python3}/bin/python3 -B ${pyLib}/curie_qemu_debug.py --gdb-script ${pyLib}/gdb_moss.py "$@"
  '';

  symbolizeCli = writeShellScriptBin "curie-symbolize" ''
    export PATH="${lib.makeBinPath ([ python3 ] ++ symbolizerBins)}:$PATH"
    exec ${python3}/bin/python3 -B ${pyLib}/symbolize.py "$@"
  '';

  zfsSandbox = writeShellScriptBin "curie-zfs-sandbox" ''
    export PATH="${lib.makeBinPath [ python3 ]}:$PATH"
    exec ${python3}/bin/python3 -B ${pyLib}/zfs_cow_sandbox.py "$@"
  '';
in
{
  inherit
    guest
    initrd
    rootfs
    runner
    qemuDebug
    symbolizeCli
    zfsSandbox
    ;
  inherit (storeLib) mkStoreSquashfs mkFirecrackerInitrd;

  check = runCommand "curie-firecracker-smoke-check" { requiredSystemFeatures = [ "kvm" ]; } ''
    mkdir -p $out
    ${runner}/bin/curie-firecracker --timeout 30 --log "$out/serial.log"
  '';
}
