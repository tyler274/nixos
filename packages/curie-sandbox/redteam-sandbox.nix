# Sandboxed Exploit-Mitigation Red-Team Suite (`.#curie-redteam`, M7.8).
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;

  redteamBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-redteam-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static -pthread ${./redteam_guest.c} -o curie-redteam-guest
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-redteam-guest $out/bin/curie-redteam-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  redteamInit = pkgs.writeScript "curie-redteam-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=32m tmpfs /tmp
    chmod 1777 /tmp

    if grep -q 'curie_race_torture=1' /proc/cmdline; then
      /bin/curie-redteam-guest --race-torture
    else
      /bin/curie-redteam-guest
    fi
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-redteam-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${redteamBin}/bin/curie-redteam-guest root/bin/curie-redteam-guest
        chmod 755 root/bin/curie-redteam-guest
        cp ${redteamInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-redteam-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-redteam-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${redteamBin}/bin/curie-redteam-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-redteam" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_REDTEAM_GUEST="''${CURIE_REDTEAM_GUEST:-${guest}}"
    export CURIE_REDTEAM_MOSS_ROOTFS="''${CURIE_REDTEAM_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_REDTEAM_RATCHET="''${CURIE_REDTEAM_RATCHET:-${./security-ratchet.json}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_redteam.py} "$@"
  '';
in
{
  curie-redteam = runner;
  curie-redteam-guest = guest;
  curie-redteam-guest-bin = redteamBin;
  curie-redteam-moss-rootfs = mossRootfs;
}
