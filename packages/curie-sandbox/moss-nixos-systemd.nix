# Minimal NixOS x86_64 systemd (PID 1) guest closure and Firecracker runner for
# moss-kernel TYL-163 bring-up.
#
# Builds:
#   - `moss-nixos-systemd-squashfs`: uncompressed SquashFS 4.0 (`/nix/store`)
#     carrying `systemdMinimal` (PID 1 + systemctl + journald), glibc, bash,
#     coreutils, gnugrep, util-linux, `elymalloc` (`libmimalloc.so`), and the
#     `ElyLD`-linked `moss-elyld-probe`.
#   - `moss-nixos-systemd-rootfs`: minimal ext4 rootfs (`vda`) with declarative
#     `/etc/systemd/system/{moss-smoke.target,moss-stage2-smoke.service}`,
#     `/sbin/stage1-init` (stage-1 mount + progress banner -> exec systemd PID 1),
#     and `/sbin/init` -> direct `systemd` symlink.
#   - `moss-nixos-systemd-manifest`: JSON metadata of exact store paths and layout.
#   - `moss-nixos-systemd-runner`: Firecracker runner supporting both Moss
#     (`--kernel <moss.elf>`) and `--linux-oracle` (boots the exact same dual-disk
#     ext4 + SquashFS images under nixpkgs Linux to validate the systemd closure).
{
  pkgs,
  nixpkgs,
  inputs,
  curieFirecracker,
  mossElyldProbe,
  system ? "x86_64-linux",
}:

let
  guestPkgs = import nixpkgs {
    inherit system;
    config.allowUnfree = true;
    overlays = [
      inputs.elymalloc.overlays.default
    ];
  };

  systemdPkg = guestPkgs.systemdMinimal;
  elymallocPkg = guestPkgs.elymalloc.overrideAttrs (_: {
    doCheck = false;
  });

  guestTools = guestPkgs.buildEnv {
    name = "moss-nixos-systemd-tools";
    paths = [
      systemdPkg
      guestPkgs.bash
      guestPkgs.coreutils
      guestPkgs.gnugrep
      guestPkgs.util-linux
      mossElyldProbe
    ];
    ignoreCollisions = true;
  };

  stage2Script = guestPkgs.writeShellScriptBin "moss-systemd-stage2" ''
    set -euo pipefail
    export PATH="${guestTools}/bin:${systemdPkg}/bin:/bin:/sbin"
    export HOME=/tmp
    export TMPDIR=/tmp

    echo "MOSS_SYSTEMD_STAGE2_START pid=$$ ppid=$PPID"
    pid1_comm="$(cat /proc/1/comm 2>/dev/null || echo unknown)"
    echo "==> PID 1 comm=$pid1_comm"
    if [ "$pid1_comm" != "systemd" ]; then
      echo "FAIL: expected PID 1 comm=systemd, got $pid1_comm" >&2
      echo "CURIE_FC_EXIT=20"
      exit 20
    fi

    uname -a
    systemctl --version | head -n 2
    echo "==> /nix/store entries: $(ls -1 /nix/store | wc -l)"

    echo "==> running ElyLD-linked probe (glibc malloc)"
    moss-elyld-probe

    elymalloc_so="${elymallocPkg}/lib/libmimalloc.so"
    echo "==> running ElyLD-linked probe with LD_PRELOAD=$elymalloc_so"
    LD_PRELOAD="$elymalloc_so" moss-elyld-probe --require-elymalloc

    echo "MOSS_NIXOS_SYSTEMD_PASS"
    echo "CURIE_FC_EXIT=0"
    sync || true
    # Cleanly terminate Firecracker (reboot=k) across both Linux and Moss.
    systemctl --force --force reboot 2>/dev/null || reboot -f 2>/dev/null || true
    if [ -w /proc/sysrq-trigger ]; then
      echo b > /proc/sysrq-trigger 2>/dev/null || true
    fi
    exit 0
  '';

  stage1Script = guestPkgs.writeShellScriptBin "moss-systemd-stage1" ''
    set -eu
    export PATH="${guestTools}/bin:${systemdPkg}/bin:/bin:/sbin"

    mkdir -p /proc /sys /dev /run /tmp /var/log /var/lib/systemd /sys/fs/cgroup
    mountpoint -q /proc 2>/dev/null || mount -t proc proc /proc 2>/dev/null || true
    mountpoint -q /sys 2>/dev/null || mount -t sysfs sysfs /sys 2>/dev/null || true
    mountpoint -q /dev 2>/dev/null || mount -t devtmpfs devtmpfs /dev 2>/dev/null || true
    mountpoint -q /run 2>/dev/null || mount -t tmpfs tmpfs /run 2>/dev/null || true
    mountpoint -q /tmp 2>/dev/null || mount -t tmpfs tmpfs /tmp 2>/dev/null || true
    mountpoint -q /sys/fs/cgroup 2>/dev/null || mount -t cgroup2 none /sys/fs/cgroup 2>/dev/null || true

    echo "MOSS_SYSTEMD_STAGE1_OK pid=$$ systemd=${systemdPkg}/lib/systemd/systemd"
    exec "${systemdPkg}/lib/systemd/systemd" \
      --unit=moss-smoke.target \
      --log-target=console \
      --log-level=info \
      --show-status=yes \
      --crash-reboot=yes \
      "$@"
  '';

  storeContents = [
    stage1Script
    stage2Script
    guestTools
    systemdPkg
    elymallocPkg
    mossElyldProbe
  ];

  closureInfo = guestPkgs.closureInfo { rootPaths = storeContents; };

  # Uncompressed SquashFS 4.0 (128 KiB blocks) matching Moss's pure no_std
  # SquashFS v4 reader.
  systemdSquashfs =
    guestPkgs.runCommand "moss-nixos-systemd-store.squashfs"
      {
        nativeBuildInputs = [
          guestPkgs.squashfsTools
          guestPkgs.python3
        ];
      }
      ''
        mkdir -p stage
        while IFS= read -r path; do
          base="$(basename "$path")"
          cp -a "$path" "stage/$base"
        done < ${closureInfo}/store-paths

        mksquashfs stage "$out" \
          -noI -noD -noF -noX \
          -no-exports \
          -noappend \
          -b 131072 \
          -all-root

        python3 - "$out" <<'PY'
        import struct
        import sys

        with open(sys.argv[1], "rb") as fh:
            sb = fh.read(96)
        magic, inodes, _mtime, block_size, _frags, _comp, _block_log, flags, _no_ids, major, minor = struct.unpack_from(
            "<IIIIIHHHHHH", sb, 0
        )
        assert magic == 0x73717368, f"unexpected magic: {hex(magic)}"
        assert (major, minor) == (4, 0), f"unexpected version: {(major, minor)}"
        assert block_size == 131072, f"unexpected block_size: {block_size}"
        assert (flags & 0x0001) and (flags & 0x0002) and (flags & 0x0008), f"expected uncompressed flags: {hex(flags)}"
        print(f"OK systemd SquashFS 4.0 uncompressed: inodes={inodes} block_size={block_size}")
        PY
      '';

  # Minimal ext4 rootfs with declarative systemd units and empty /nix/store mountpoint.
  systemdRootfs =
    guestPkgs.runCommand "moss-nixos-systemd-rootfs.ext4"
      {
        nativeBuildInputs = [ guestPkgs.e2fsprogs ];
      }
      ''
        mkdir -p \
          rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys \
          rootfs/sys/fs/cgroup rootfs/run rootfs/var/log rootfs/var/lib/systemd \
          rootfs/etc/systemd/system/moss-smoke.target.wants rootfs/lib64 rootfs/nix/store
        chmod 1777 rootfs/tmp

        ln -s ${guestPkgs.bash}/bin/bash rootfs/bin/sh
        ln -s ${guestPkgs.bash}/bin/bash rootfs/bin/bash
        ln -s ${guestPkgs.glibc}/lib/ld-linux-x86-64.so.2 rootfs/lib64/ld-linux-x86-64.so.2
        ln -s ${systemdPkg}/lib/systemd/systemd rootfs/sbin/init
        ln -s ${stage1Script}/bin/moss-systemd-stage1 rootfs/sbin/stage1-init
        ln -s /sbin/stage1-init rootfs/bin/init
        ln -s /proc/mounts rootfs/etc/mtab

        cat > rootfs/etc/os-release <<'EOF'
        NAME="NixOS (Moss systemd Guest)"
        ID=nixos
        VERSION_ID="27.05"
        PRETTY_NAME="NixOS x86_64 minimal systemd closure for Moss"
        EOF

        cat > rootfs/etc/machine-id <<'EOF'
        00000000000000000000000000000163
        EOF

        cat > rootfs/etc/hostname <<'EOF'
        moss-systemd
        EOF

        : > rootfs/etc/fstab

        cat > rootfs/etc/passwd <<'EOF'
        root:x:0:0:root:/root:/bin/sh
        nobody:x:65534:65534:Nobody:/nonexistent:/bin/sh
        EOF

        cat > rootfs/etc/group <<'EOF'
        root:x:0:
        tty:x:5:
        nogroup:x:65534:
        EOF

        cat > rootfs/etc/systemd/system.conf <<'EOF'
        [Manager]
        LogLevel=info
        LogTarget=console
        ShowStatus=yes
        DefaultStandardOutput=journal+console
        DefaultStandardError=journal+console
        DefaultTimeoutStartSec=15s
        DefaultTimeoutStopSec=5s
        EOF

        cat > rootfs/etc/systemd/system/moss-stage2-smoke.service <<'EOF'
        [Unit]
        Description=Moss NixOS systemd Stage-2 Smoke Verification
        DefaultDependencies=no

        [Service]
        Type=oneshot
        ExecStart=${stage2Script}/bin/moss-systemd-stage2
        StandardOutput=tty
        StandardError=inherit
        TTYPath=/dev/console
        RemainAfterExit=yes
        EOF

        cat > rootfs/etc/systemd/system/moss-smoke.target <<'EOF'
        [Unit]
        Description=Moss NixOS systemd Smoke Target
        DefaultDependencies=no
        AllowIsolate=yes
        Requires=moss-stage2-smoke.service
        After=moss-stage2-smoke.service
        EOF

        ln -s moss-smoke.target rootfs/etc/systemd/system/default.target
        ln -s ../moss-stage2-smoke.service rootfs/etc/systemd/system/moss-smoke.target.wants/moss-stage2-smoke.service

        mkfs.ext4 -F -q -d rootfs "$out" 24M
      '';

  # Reference Linux oracle initrd that boots the exact same dual-disk ext4 `vda`
  # + RO SquashFS `vdb` image and calls `switch_root /newroot /sbin/stage1-init`.
  kernel = pkgs.linuxPackages.kernel;
  kver = kernel.modDirVersion;
  oracleInit = pkgs.writeScript "moss-systemd-oracle-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH=/bin
    mkdir -p /proc /sys /dev /newroot
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev

    devs=""
    for token in $(cat /proc/cmdline); do
      case "$token" in
        virtio_mmio.device=*) devs="$devs device=''${token#virtio_mmio.device=}" ;;
      esac
    done

    while IFS= read -r mod; do
      [ -z "$mod" ] && continue
      case "$mod" in
        virtio_mmio) insmod "/lib/modules/$mod.ko" $devs || { echo "CURIE_FC_EXIT=120"; reboot -f; } ;;
        *) insmod "/lib/modules/$mod.ko" || { echo "CURIE_FC_EXIT=120"; reboot -f; } ;;
      esac
    done < /lib/modules/load-order.txt

    i=0
    while [ ! -b /dev/vdb ] && [ "$i" -lt 100 ]; do
      sleep 0.1
      i=$((i + 1))
    done

    mount -t ext4 -o rw /dev/vda /newroot || { echo "CURIE_FC_EXIT=121"; reboot -f; }
    mount -t squashfs -o ro /dev/vdb /newroot/nix/store || { echo "CURIE_FC_EXIT=122"; reboot -f; }

    umount /proc /sys /dev 2>/dev/null || true
    exec switch_root /newroot /sbin/stage1-init
  '';

  oracleInitrd =
    pkgs.runCommand "moss-systemd-oracle-initrd"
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

        python3 - "${kernel.modules}/lib/modules/${kver}" "root/lib/modules" <<'PY'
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

        roots = ["virtio_mmio", "virtio_blk", "ext4", "squashfs"]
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
        print("Oracle initrd module load order:", " ".join(names))
        PY

        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  systemdManifest = guestPkgs.writeText "moss-nixos-systemd-manifest.json" (
    builtins.toJSON {
      squashfs = "${systemdSquashfs}";
      rootfs = "${systemdRootfs}";
      systemd = "${systemdPkg}/lib/systemd/systemd";
      systemctl = "${systemdPkg}/bin/systemctl";
      stage1_init = "/sbin/stage1-init";
      direct_init = "/sbin/init";
      stage2_smoke = "${stage2Script}/bin/moss-systemd-stage2";
      elymalloc_so = "${elymallocPkg}/lib/libmimalloc.so";
      elyld_probe = "${mossElyldProbe}/bin/moss-elyld-probe";
      target = "moss-smoke.target";
      squashfs_format = {
        version = "4.0";
        compression = "uncompressed";
        block_size = 131072;
        mountpoint = "/nix/store";
      };
    }
  );

  systemdRunner = pkgs.writeShellScriptBin "moss-nixos-systemd-runner" ''
    set -euo pipefail
    kernel=""
    linux_oracle=0
    direct_pid1=0
    vcpus=4
    mem_mib=512
    timeout_s=45
    extra_fc_args=()

    while [ "$#" -gt 0 ]; do
      case "$1" in
        --kernel) kernel="$2"; shift 2 ;;
        --linux-oracle) linux_oracle=1; shift ;;
        --direct-pid1) direct_pid1=1; shift ;;
        --vcpus) vcpus="$2"; shift 2 ;;
        --mem-mib) mem_mib="$2"; shift 2 ;;
        --timeout) timeout_s="$2"; shift 2 ;;
        *) extra_fc_args+=("$1"); shift ;;
      esac
    done

    if [ "$linux_oracle" -eq 0 ] && [ -z "$kernel" ]; then
      echo "Usage: moss-nixos-systemd-runner (--kernel <moss.elf> [--direct-pid1] | --linux-oracle) [--vcpus N] [--mem-mib N] [--timeout S] [curie-firecracker args...]" >&2
      exit 2
    fi

    work="$(mktemp -d "''${TMPDIR:-/tmp}/moss-systemd-run.XXXXXX")"
    trap 'rm -rf "$work"' EXIT
    cp "${systemdRootfs}" "$work/rootfs.ext4"
    chmod u+w "$work/rootfs.ext4"

    if [ "$linux_oracle" -eq 1 ]; then
      "${curieFirecracker}/bin/curie-firecracker" \
        --kernel "${kernel.dev}/vmlinux" \
        --initrd "${oracleInitrd}" \
        --no-rootfs \
        --rw-rootfs "$work/rootfs.ext4" \
        --ro-drive "${systemdSquashfs}" \
        --vcpus "$vcpus" \
        --mem-mib "$mem_mib" \
        --timeout "$timeout_s" \
        --expect-pattern "MOSS_NIXOS_SYSTEMD_PASS" \
        "''${extra_fc_args[@]}"
    else
      init_path="/sbin/stage1-init"
      if [ "$direct_pid1" -eq 1 ]; then
        init_path="/sbin/init"
      fi
      "${curieFirecracker}/bin/curie-firecracker" \
        --kernel "$kernel" \
        --no-initrd \
        --no-rootfs \
        --rw-rootfs "$work/rootfs.ext4" \
        --ro-drive "${systemdSquashfs}" \
        --vcpus "$vcpus" \
        --mem-mib "$mem_mib" \
        --timeout "$timeout_s" \
        --expect-pattern "MOSS_NIXOS_SYSTEMD_PASS" \
        --extra-boot-args="--init=$init_path --rootfs=ext4fs --automount=/dev,devfs --automount=/tmp,tmpfs --automount=/proc,procfs --automount=/sys,sysfs --automount=/nix/store,squashfs" \
        "''${extra_fc_args[@]}"
    fi
  '';
in
{
  moss-nixos-systemd-squashfs = systemdSquashfs;
  moss-nixos-systemd-rootfs = systemdRootfs;
  moss-nixos-systemd-manifest = systemdManifest;
  moss-nixos-systemd-runner = systemdRunner;
}
