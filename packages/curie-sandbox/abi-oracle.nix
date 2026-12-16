# Differential Userspace ABI Oracle (`.#curie-abi-oracle`, M7.1 / P-TYL-15).
#
# Builds a 100% static musl x86_64 POSIX/Linux ABI conformance battery
# (`curie-abi-oracle-guest-bin`) and packages:
#   - `curie-abi-oracle-guest`: pinned Linux Firecracker oracle (kernel + initrd)
#   - `curie-abi-oracle-moss-rootfs`: minimal 16 MiB ext4 rootfs with `/sbin/init`
#     pointing directly to the static battery for Moss Firecracker runs
#   - `curie-abi-oracle`: host differential runner + monotonic `oracle-ratchet.json`
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;
  kver = kernel.modDirVersion;

  # 100% static musl ELF so the exact same binary executes identically inside
  # Linux initrd and Moss minimal ext4 rootfs with zero shared libraries.
  abiOracleBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-abi-oracle-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static -pthread ${./abi_oracle_guest.c} -o curie-abi-oracle-guest
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-abi-oracle-guest $out/bin/curie-abi-oracle-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  oracleInit = pkgs.writeScript "curie-abi-oracle-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=64m tmpfs /tmp
    chmod 1777 /tmp

    if grep -q 'curie_cap_sandbox=1' /proc/cmdline; then
      /bin/curie-abi-oracle-guest --capability-sandbox
    else
      /bin/curie-abi-oracle-guest
    fi
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-abi-oracle-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${abiOracleBin}/bin/curie-abi-oracle-guest root/bin/curie-abi-oracle-guest
        chmod 755 root/bin/curie-abi-oracle-guest
        cp ${oracleInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-abi-oracle-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-abi-oracle-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${abiOracleBin}/bin/curie-abi-oracle-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        ln -s /sbin/init rootfs/bin/curie-abi-oracle-guest
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-abi-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_ABI_ORACLE_GUEST="''${CURIE_ABI_ORACLE_GUEST:-${guest}}"
    export CURIE_ABI_ORACLE_MOSS_ROOTFS="''${CURIE_ABI_ORACLE_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_ABI_ORACLE_RATCHET="''${CURIE_ABI_ORACLE_RATCHET:-${./oracle-ratchet.json}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_abi_oracle.py} "$@"
  '';
in
{
  curie-abi-oracle = runner;
  curie-abi-oracle-guest = guest;
  curie-abi-oracle-guest-bin = abiOracleBin;
  curie-abi-oracle-moss-rootfs = mossRootfs;
}
