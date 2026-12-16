# Differential Syscall Fuzzer (`.#curie-diff-fuzz`, M7.5b).
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;

  diffFuzzBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-diff-fuzz-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static ${./diff_fuzz_guest.c} -o curie-diff-fuzz-guest
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-diff-fuzz-guest $out/bin/curie-diff-fuzz-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  fuzzInit = pkgs.writeScript "curie-diff-fuzz-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=32m tmpfs /tmp
    chmod 1777 /tmp

    /bin/curie-diff-fuzz-guest
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-diff-fuzz-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${diffFuzzBin}/bin/curie-diff-fuzz-guest root/bin/curie-diff-fuzz-guest
        chmod 755 root/bin/curie-diff-fuzz-guest
        cp ${fuzzInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-diff-fuzz-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-diff-fuzz-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${diffFuzzBin}/bin/curie-diff-fuzz-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-diff-fuzz" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_DIFF_FUZZ_GUEST="''${CURIE_DIFF_FUZZ_GUEST:-${guest}}"
    export CURIE_DIFF_FUZZ_MOSS_ROOTFS="''${CURIE_DIFF_FUZZ_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_diff_fuzz.py} "$@"
  '';
in
{
  curie-diff-fuzz = runner;
  curie-diff-fuzz-guest = guest;
  curie-diff-fuzz-guest-bin = diffFuzzBin;
  curie-diff-fuzz-moss-rootfs = mossRootfs;
}
