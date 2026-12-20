# Browser & Electron Sandbox/Usability Oracle (`.#curie-browser-oracle`, DAB-273 / DAB-268 / DAB-253).
#
# Builds a 100% static musl x86_64 sandbox probe (`browser_sandbox_probe`) and
# packages:
#   - `curie-browser-oracle-guest`: pinned Linux Firecracker oracle (kernel + initrd)
#   - `curie-browser-oracle-moss-rootfs`: minimal 16 MiB ext4 rootfs with `/sbin/init`
#     pointing directly to the static probe for Moss Firecracker runs
#   - `curie-browser-oracle`: host orchestrator for `--host-probe`, `--linux-oracle`,
#     `--kernel <moss.elf>`, and `--dry-run` emitting `browser-oracle.json`
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;

  browserProbeBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-browser-sandbox-probe-static";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static -pthread ${./browser_sandbox_probe.c} -o browser_sandbox_probe
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp browser_sandbox_probe $out/bin/browser_sandbox_probe
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  oracleInit = pkgs.writeScript "curie-browser-oracle-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=64m tmpfs /tmp
    chmod 1777 /tmp

    stage=2
    if grep -q 'curie_browser_stage=1' /proc/cmdline; then
      stage=1
    fi
    /bin/browser_sandbox_probe --stage "$stage" --json
    rc="$?"
    echo "${sentinel}$rc"
    sync
    reboot -f
    sleep 5
    poweroff -f
  '';

  initrd =
    pkgs.runCommand "curie-browser-oracle-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
        ];
      }
      ''
        mkdir -p root/bin root/sbin root/proc root/sys root/dev root/tmp
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${browserProbeBin}/bin/browser_sandbox_probe root/bin/browser_sandbox_probe
        chmod 755 root/bin/browser_sandbox_probe
        cp ${oracleInit} root/init
        chmod 755 root/init
        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-browser-oracle-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  mossRootfs =
    pkgs.runCommand "curie-browser-oracle-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${browserProbeBin}/bin/browser_sandbox_probe rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        ln -s /sbin/init rootfs/bin/browser_sandbox_probe
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  runner = pkgs.writeShellScriptBin "curie-browser-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_BROWSER_PROBE_BIN="''${CURIE_BROWSER_PROBE_BIN:-${browserProbeBin}/bin/browser_sandbox_probe}"
    export CURIE_BROWSER_ORACLE_GUEST="''${CURIE_BROWSER_ORACLE_GUEST:-${guest}}"
    export CURIE_BROWSER_ORACLE_MOSS_ROOTFS="''${CURIE_BROWSER_ORACLE_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_BROWSER_ORACLE_RATCHET="''${CURIE_BROWSER_ORACLE_RATCHET:-${./browser-oracle-ratchet.json}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_browser_oracle.py} "$@"
  '';
in
{
  curie-browser-oracle = runner;
  curie-browser-oracle-guest = guest;
  curie-browser-oracle-guest-bin = browserProbeBin;
  curie-browser-oracle-moss-rootfs = mossRootfs;
}
