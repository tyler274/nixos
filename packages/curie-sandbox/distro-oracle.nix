# Multi-Distro Firecracker Oracle (`.#curie-distro-oracle`, M7.3 / P-TYL-15).
#
# Boots arbitrary unpacked OCI/rootfs directories or tarballs (Debian, Ubuntu,
# Fedora, Bazzite, CachyOS, NixOS) on Firecracker KVM with either the pinned
# Linux 6.18.67 oracle or a Moss kernel ELF, plus a built-in zero-network
# pure-Nix glibc+coreutils sample rootfs for CI and offline verification.
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;
  kver = kernel.modDirVersion;

  sentinel = "CURIE_FC_EXIT=";

  distroInit = pkgs.writeScript "curie-distro-oracle-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp /newroot
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=64m tmpfs /tmp

    finish() {
      rc="$1"
      sync
      umount /newroot/dev 2>/dev/null || true
      umount /newroot/sys 2>/dev/null || true
      umount /newroot/proc 2>/dev/null || true
      umount /newroot 2>/dev/null || true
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
        *) insmod "/lib/modules/$mod.ko" || finish 120 ;;
      esac
    done < /lib/modules/load-order.txt

    i=0
    while [ ! -b /dev/vda ] && [ "$i" -lt 100 ]; do
      sleep 0.05
      i=$((i + 1))
    done

    mount -t ext4 -o rw /dev/vda /newroot || finish 121
    mkdir -p /newroot/proc /newroot/sys /newroot/dev /newroot/tmp
    mount -t proc proc /newroot/proc || true
    mount -t sysfs sysfs /newroot/sys || true
    mount -t devtmpfs devtmpfs /newroot/dev || true

    chroot /newroot /bin/sh /curie-distro-probe.sh
    finish $?
  '';

  initrd =
    pkgs.runCommand "curie-distro-oracle-initrd"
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
        cp ${distroInit} root/init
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
            dep_map[target] = [d.strip() for d in deps.split() if d.strip()]
            name_to_rel[Path(target).name.split(".ko", 1)[0]] = target

        roots = ["virtio_mmio", "virtio_blk", "ext4"]
        opt_roots = ["overlay"]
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
        for r in opt_roots:
            if r in name_to_rel:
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
        PY

        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  guest = pkgs.runCommand "curie-distro-oracle-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
  '';

  # Dynamically linked glibc profile probe (`debian`, `fedora`, `bazzite`, `cachyos`)
  profileProbeBin = pkgs.stdenv.mkDerivation {
    pname = "curie-distro-profile-probe";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -pthread ${./distro_profile_probe.c} -o curie-distro-profile-probe
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-distro-profile-probe $out/bin/curie-distro-profile-probe
    '';
  };

  # Pure Nix-built, zero-network self-contained glibc + bash + coreutils + gnugrep + gnused
  # + dynamically-linked curie-distro-profile-probe rootfs directory for offline & CI verification.
  sampleTools = pkgs.buildEnv {
    name = "curie-distro-sample-tools";
    paths = [
      pkgs.bash
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.gnused
      profileProbeBin
    ];
    ignoreCollisions = true;
  };

  sampleClosure = pkgs.closureInfo { rootPaths = [ sampleTools ]; };

  sampleRootfs = pkgs.runCommand "curie-distro-oracle-sample-rootfs" { } ''
    mkdir -p $out/bin $out/usr/bin $out/etc $out/lib64 $out/tmp $out/proc $out/sys $out/dev $out/nix/store
    while IFS= read -r p; do
      cp -a "$p" "$out/nix/store/$(basename "$p")"
    done < ${sampleClosure}/store-paths

    ln -s ${pkgs.glibc}/lib/ld-linux-x86-64.so.2 $out/lib64/ld-linux-x86-64.so.2
    ln -s ${pkgs.bash}/bin/bash $out/bin/sh
    ln -s ${pkgs.bash}/bin/bash $out/bin/bash
    for tool in ${sampleTools}/bin/*; do
      name="$(basename "$tool")"
      [ -e "$out/bin/$name" ] || ln -s "$tool" "$out/bin/$name"
    done

    cat > $out/etc/os-release <<'EOF'
    NAME="NixOS Curie Sample"
    ID=nixos-curie-sample
    VERSION_ID="26.05"
    PRETTY_NAME="NixOS Curie Sample glibc Rootfs"
    EOF
  '';

  runner = pkgs.writeShellScriptBin "curie-distro-oracle" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.e2fsprogs
        pkgs.gnutar
        pkgs.gzip
        pkgs.xz
        pkgs.zstd
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_DISTRO_ORACLE_GUEST="''${CURIE_DISTRO_ORACLE_GUEST:-${guest}}"
    export CURIE_DISTRO_ORACLE_SAMPLE_ROOTFS="''${CURIE_DISTRO_ORACLE_SAMPLE_ROOTFS:-${sampleRootfs}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_distro_oracle.py} "$@"
  '';

  matrixRunner = pkgs.writeShellScriptBin "curie-distro-matrix" ''
    exec ${runner}/bin/curie-distro-oracle --distro-matrix all "$@"
  '';
in
{
  curie-distro-oracle = runner;
  curie-distro-matrix = matrixRunner;
  curie-distro-oracle-guest = guest;
  curie-distro-oracle-profile-probe = profileProbeBin;
  curie-distro-oracle-sample-rootfs = sampleRootfs;
}
