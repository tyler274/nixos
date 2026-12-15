# Firecracker OpenZFS ZTS Oracle (`.#curie-zfs-oracle`, P-TYL-16 / Moss-ZFS).
#
# Boots a minimal Linux + OpenZFS (`zfs.ko` + `spl.ko` + `zpool`/`zfs`/`zdb`)
# microVM in Firecracker attached to a temporary writable ext4 exchange disk
# (`/dev/vdb`) so `generate` and `verify` run with ZERO host root privileges.
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;
  kver = kernel.modDirVersion;
  zfsMod = linuxPackages.zfs_2_4;
  zfsTools = pkgs.zfs_2_4;

  # Merge kernel modules + out-of-tree OpenZFS modules with a unified modules.dep.
  aggregatedModules = pkgs.aggregateModules [
    kernel.modules
    zfsMod
  ];

  pyLib = pkgs.runCommand "curie-zfs-oracle-pylib" { } ''
    mkdir -p $out
    cp ${./curie_zfs_oracle.py} $out/curie_zfs_oracle.py
    cp ${./zfs_oracle_guest.py} $out/zfs_oracle_guest.py
  '';

  guestTools = pkgs.buildEnv {
    name = "curie-zfs-oracle-guest-tools";
    paths = [
      zfsTools
      pkgs.python3
      pkgs.util-linux
      pkgs.coreutils
      pkgs.bash
      pkgs.gnugrep
    ];
    ignoreCollisions = true;
  };

  sentinel = "CURIE_FC_EXIT=";

  oracleInit = pkgs.writeScript "curie-zfs-oracle-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="${guestTools}/bin:/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp /run /exchange /nix/store /etc/zfs
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=75% tmpfs /tmp
    mount -t tmpfs -o size=64m tmpfs /run
    ln -sf /proc/self/fd /dev/fd 2>/dev/null || true
    ln -sf /proc/self/mounts /etc/mtab 2>/dev/null || true

    finish() {
      rc="$1"
      sync
      umount /exchange 2>/dev/null || true
      echo "${sentinel}$rc"
      sync
      reboot -f
      sleep 5
      poweroff -f
    }

    devs=""
    for token in $(cat /proc/cmdline); do
      case "$token" in
        virtio_mmio.device=*) devs="$devs device=''${token#virtio_mmio.device=}" ;;
      esac
    done

    while IFS= read -r mod; do
      [ -z "$mod" ] && continue
      case "$mod" in
        virtio_mmio) insmod "/lib/modules/$mod.ko" $devs || finish 120 ;;
        spl) insmod "/lib/modules/$mod.ko" spl_hostid=0x00bab10c || finish 120 ;;
        *) insmod "/lib/modules/$mod.ko" || finish 120 ;;
      esac
    done < /lib/modules/load-order.txt

    i=0
    while [ ! -b /dev/vdb ] && [ "$i" -lt 100 ]; do
      sleep 0.1
      i=$((i + 1))
    done

    mount -t squashfs -o ro /dev/vda /nix/store || finish 121
    mount -t ext4 -o rw /dev/vdb /exchange || finish 122

    # Ensure loop device nodes exist for losetup inside minimal devtmpfs.
    for n in 0 1 2 3 4 5 6 7; do
      [ -b "/dev/loop$n" ] || mknod -m 660 "/dev/loop$n" b 7 "$n" 2>/dev/null || true
    done

    ${pkgs.python3}/bin/python3 -B ${pyLib}/zfs_oracle_guest.py
    finish $?
  '';

  initrd =
    pkgs.runCommand "curie-zfs-oracle-initrd"
      {
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.gzip
          pkgs.xz
          pkgs.zstd
          pkgs.python3
        ];
      }
      ''
        mkdir -p root/bin root/lib/modules
        cp ${pkgs.pkgsStatic.busybox}/bin/busybox root/bin/busybox
        cp ${oracleInit} root/init
        chmod 755 root/init

        python3 - "${aggregatedModules}/lib/modules/${kver}" "root/lib/modules" <<'PY'
        from pathlib import Path
        import shutil
        import subprocess
        import sys

        mod_dir = Path(sys.argv[1])
        out_dir = Path(sys.argv[2])
        dep_map: dict[str, list[str]] = {}
        name_to_rel: dict[str, str] = {}

        for line in (mod_dir / "modules.dep").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            target, deps = line.split(":", 1)
            target = target.strip()
            dep_list = [d.strip() for d in deps.split() if d.strip()]
            dep_map[target] = dep_list
            stem = Path(target).name.split(".ko", 1)[0]
            name_to_rel[stem] = target

        roots = ["virtio_mmio", "virtio_blk", "squashfs", "ext4", "loop", "zfs"]
        visited: set[str] = set()
        order: list[str] = []

        def dfs(rel: str) -> None:
            if rel in visited:
                return
            visited.add(rel)
            for dep in dep_map.get(rel, []):
                dfs(dep)
            order.append(rel)

        for r in roots:
            assert r in name_to_rel, f"required module missing in modules.dep: {r}"
            dfs(name_to_rel[r])

        names: list[str] = []
        for rel in order:
            src = mod_dir / rel
            stem = src.name.split(".ko", 1)[0]
            dst = out_dir / f"{stem}.ko"
            if src.name.endswith(".ko.xz"):
                with dst.open("wb") as fh:
                    subprocess.run(["xz", "-dc", str(src)], stdout=fh, check=True)
            elif src.name.endswith(".ko.zst"):
                with dst.open("wb") as fh:
                    subprocess.run(["zstd", "-dc", str(src)], stdout=fh, check=True)
            else:
                shutil.copyfile(src, dst)
            names.append(stem)

        (out_dir / "load-order.txt").write_text("\n".join(names) + "\n", encoding="utf-8")
        print("ZFS oracle initrd load order:", " ".join(names))
        PY

        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  rootfs = pkgs.callPackage "${pkgs.path}/nixos/lib/make-squashfs.nix" {
    fileName = "curie-zfs-oracle-rootfs";
    storeContents = [
      guestTools
      pyLib
    ];
    comp = "zstd -Xcompression-level 3";
  };

  guest = pkgs.runCommand "curie-zfs-oracle-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
    ln -s ${rootfs} $out/rootfs.squashfs
  '';

  runner = pkgs.writeShellScriptBin "curie-zfs-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.e2fsprogs
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_ZFS_ORACLE_GUEST="''${CURIE_ZFS_ORACLE_GUEST:-${guest}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_zfs_oracle.py "$@"
  '';
in
{
  curie-zfs-oracle = runner;
  curie-zfs-oracle-guest = guest;
}
