# Storage & RT-Faults Chaos Monkey (`.#curie-chaos-monkey`, M7.5c).
{
  lib,
  pkgs,
  curieFirecracker,
  curieZfsOracle,
  curieQemuDebug,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;

  chaosGuestBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-chaos-monkey-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static -pthread ${./chaos_monkey_guest.c} -o curie-chaos-monkey-guest
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-chaos-monkey-guest $out/bin/curie-chaos-monkey-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  chaosInit = pkgs.writeScript "curie-chaos-monkey-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=32m tmpfs /tmp
    chmod 1777 /tmp

    /bin/curie-chaos-monkey-guest
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-chaos-monkey-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${chaosGuestBin}/bin/curie-chaos-monkey-guest root/bin/curie-chaos-monkey-guest
        chmod 755 root/bin/curie-chaos-monkey-guest
        cp ${chaosInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-chaos-monkey-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-chaos-monkey-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${chaosGuestBin}/bin/curie-chaos-monkey-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-chaos-monkey" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        curieZfsOracle
        curieQemuDebug
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_CHAOS_GUEST="''${CURIE_CHAOS_GUEST:-${guest}}"
    export CURIE_CHAOS_MOSS_ROOTFS="''${CURIE_CHAOS_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    export CURIE_ZFS_ORACLE_BIN="''${CURIE_ZFS_ORACLE_BIN:-${curieZfsOracle}/bin/curie-zfs-oracle}"
    export CURIE_QEMU_DEBUG_BIN="''${CURIE_QEMU_DEBUG_BIN:-${curieQemuDebug}/bin/curie-qemu-debug}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_chaos_monkey.py} "$@"
  '';
in
{
  curie-chaos-monkey = runner;
  curie-chaos-monkey-guest = guest;
  curie-chaos-monkey-guest-bin = chaosGuestBin;
  curie-chaos-monkey-moss-rootfs = mossRootfs;
}
