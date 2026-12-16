# Differential Performance Benchmark Suite (`.#curie-perf-bench`, M7.6c).
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;

  perfBenchBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-perf-bench-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static ${./perf_bench_guest.c} -o curie-perf-bench-guest
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-perf-bench-guest $out/bin/curie-perf-bench-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  perfInit = pkgs.writeScript "curie-perf-bench-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=32m tmpfs /tmp
    chmod 1777 /tmp

    /bin/curie-perf-bench-guest
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-perf-bench-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${perfBenchBin}/bin/curie-perf-bench-guest root/bin/curie-perf-bench-guest
        chmod 755 root/bin/curie-perf-bench-guest
        cp ${perfInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-perf-bench-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-perf-bench-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${perfBenchBin}/bin/curie-perf-bench-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-perf-bench" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_PERF_BENCH_GUEST="''${CURIE_PERF_BENCH_GUEST:-${guest}}"
    export CURIE_PERF_BENCH_MOSS_ROOTFS="''${CURIE_PERF_BENCH_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_PERF_RATCHET="''${CURIE_PERF_RATCHET:-${./perf-ratchet.json}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_perf_bench.py} "$@"
  '';
in
{
  curie-perf-bench = runner;
  curie-perf-bench-guest = guest;
  curie-perf-bench-guest-bin = perfBenchBin;
  curie-perf-bench-moss-rootfs = mossRootfs;
}
