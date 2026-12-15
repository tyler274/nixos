# Reusable space-conserving Nix builders for Curie Firecracker microVMs (TYL-139/140):
#
# - `mkStoreSquashfs`: builds a single immutable, zstd-compressed read-only
#   SquashFS containing only the closure of `storeContents`, mounted at
#   `/nix/store` across any number of concurrent Firecracker microVMs.
# - `mkFirecrackerInitrd`: builds a minimal busybox + decompressed `.ko`
#   initramfs supporting both Firecracker (`virtio_mmio`) and QEMU `--gdb`
#   fallback (`virtio_pci`), emitting a deterministic serial exit sentinel.
{
  lib,
  pkgs,
  pkgsStatic,
  linuxPackages,
  runCommand,
  writeScript,
  cpio,
  gzip,
  xz,
  zstd,
}:

let
  defaultKernel = linuxPackages.kernel;

  # Base modules needed by Firecracker (virtio_mmio) and SquashFS rootfs.
  coreModules = [
    "drivers/virtio/virtio_ring"
    "drivers/virtio/virtio"
    "drivers/virtio/virtio_mmio"
    "drivers/block/virtio_blk"
    "fs/squashfs/squashfs"
  ];

  # Optional PCI virtio modules loaded only when booting the same initrd under
  # QEMU `--gdb` fallback (where `virtio_mmio.device=` is absent from cmdline).
  qemuPciModules = [
    "drivers/virtio/virtio_pci_legacy_dev"
    "drivers/virtio/virtio_pci_modern_dev"
    "drivers/virtio/virtio_pci"
  ];
in
{
  mkStoreSquashfs =
    {
      fileName ? "curie-store.squashfs",
      storeContents,
      comp ? "zstd -Xcompression-level 3",
    }:
    pkgs.callPackage "${pkgs.path}/nixos/lib/make-squashfs.nix" {
      inherit fileName storeContents comp;
    };

  mkFirecrackerInitrd =
    {
      name ? "curie-fc-initrd",
      kernel ? defaultKernel,
      entrypoint,
      defaultSuite ? "smoke",
      sentinel ? "CURIE_FC_EXIT=",
      extraToolsPath ? "",
      tmpfsSize ? "75%",
    }:
    let
      kver = kernel.modDirVersion;
      busybox = pkgsStatic.busybox;

      decompressModule = required: modPath: ''
        mod_base=${lib.escapeShellArg (baseNameOf modPath)}
        src_base="${kernel.modules}/lib/modules/${kver}/kernel/${modPath}"
        if [ -f "$src_base.ko.xz" ]; then
          xz -dc "$src_base.ko.xz" > "root/lib/modules/$mod_base.ko"
        elif [ -f "$src_base.ko.zst" ]; then
          zstd -dc "$src_base.ko.zst" > "root/lib/modules/$mod_base.ko"
        elif [ -f "$src_base.ko" ]; then
          cp "$src_base.ko" "root/lib/modules/$mod_base.ko"
        ${lib.optionalString required ''
          else
            echo "missing required kernel module: $src_base.ko(.xz|.zst)" >&2
            exit 1
        ''}
        fi
      '';

      init = writeScript "curie-fc-init" ''
        #!/bin/busybox sh
        /bin/busybox --install -s /bin
        export PATH=/bin${lib.optionalString (extraToolsPath != "") ":${extraToolsPath}"}
        mkdir -p /proc /sys /dev /tmp /work /nix/store
        mount -t proc proc /proc
        mount -t sysfs sysfs /sys
        mount -t devtmpfs devtmpfs /dev
        mount -t tmpfs -o size=${tmpfsSize} tmpfs /tmp
        ln -sf /proc/self/fd /dev/fd 2>/dev/null || true

        finish() {
          echo "${sentinel}$1"
          sync
          reboot -f
          sleep 5
          poweroff -f
        }

        devs=""
        suite=""
        cmd_b64=""
        for token in $(cat /proc/cmdline); do
          case "$token" in
            virtio_mmio.device=*) devs="$devs device=''${token#virtio_mmio.device=}" ;;
            curie_suite=*) suite="''${token#curie_suite=}" ;;
            curie_cmd_b64=*) cmd_b64="''${token#curie_cmd_b64=}" ;;
          esac
        done

        insmod /lib/modules/virtio_ring.ko || finish 120
        insmod /lib/modules/virtio.ko || finish 120
        if [ -n "$devs" ]; then
          insmod /lib/modules/virtio_mmio.ko $devs || finish 120
        else
          for pm in virtio_pci_legacy_dev virtio_pci_modern_dev virtio_pci; do
            if [ -f "/lib/modules/$pm.ko" ]; then
              insmod "/lib/modules/$pm.ko" || true
            fi
          done
        fi
        insmod /lib/modules/virtio_blk.ko || finish 120
        insmod /lib/modules/squashfs.ko || finish 120

        i=0
        while [ ! -b /dev/vda ] && [ "$i" -lt 100 ]; do
          sleep 0.1
          i=$((i + 1))
        done
        mount -t squashfs -o ro /dev/vda /nix/store || finish 121

        if [ -b /dev/vdb ]; then
          export CURIE_SCRATCH_DEV=/dev/vdb
        fi

        if [ -n "$cmd_b64" ]; then
          decoded="$(printf '%s' "$cmd_b64" | base64 -d)" || finish 122
          /bin/sh -c "$decoded"
          finish $?
        fi

        ${entrypoint} "''${suite:-${defaultSuite}}"
        finish $?
      '';
    in
    runCommand name
      {
        nativeBuildInputs = [
          cpio
          gzip
          xz
          zstd
        ];
      }
      ''
        mkdir -p root/bin root/lib/modules
        cp ${busybox}/bin/busybox root/bin/busybox
        cp ${init} root/init
        chmod 755 root/init
        ${lib.concatMapStringsSep "\n" (decompressModule true) coreModules}
        ${lib.concatMapStringsSep "\n" (decompressModule false) qemuPciModules}
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > $out
      '';
}
