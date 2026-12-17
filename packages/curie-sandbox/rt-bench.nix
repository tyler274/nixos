# Firecracker Real-Time Benchmark Harness (`.#curie-rt-bench`, P-TYL-17).
#
# Builds the glibc `curie-rt-bench-guest` C binary (real Linux FUTEX_LOCK_PI
# priority inheritance + CLOCK_MONOTONIC cyclictest jitter + SCHED_DEADLINE
# EDF periodic task) and packages a fast Firecracker KVM Linux oracle microVM
# plus the `curie-rt-bench` host CLI (supporting both `--linux-oracle` and
# `--kernel <moss.elf>`).
{
  lib,
  pkgs,
  curieFirecracker,
  linuxPackages ? pkgs.linuxPackages,
}:

let
  kernel = linuxPackages.kernel;
  kver = kernel.modDirVersion;

  rtBenchBin = pkgs.stdenv.mkDerivation {
    pname = "curie-rt-bench-guest-bin";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -pthread ${./rt_bench_guest.c} -o curie-rt-bench-guest -lrt
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-rt-bench-guest $out/bin/curie-rt-bench-guest
    '';
  };

  sentinel = "CURIE_FC_EXIT=";

  rtInit = pkgs.writeScript "curie-rt-bench-init" ''
    #!/bin/busybox sh
    /bin/busybox --install -s /bin
    export PATH="${rtBenchBin}/bin:/bin:/sbin"
    mkdir -p /proc /sys /dev /tmp /nix/store
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t devtmpfs devtmpfs /dev
    mount -t tmpfs -o size=64m tmpfs /tmp

    finish() {
      rc="$1"
      echo "${sentinel}$rc"
      sync
      reboot -f
      sleep 5
      poweroff -f
    }

    devs=""
    mode="rt"
    loops="300"
    interval_us="1000"
    pi_iters="60"
    dl_loops="40"
    for token in $(cat /proc/cmdline); do
      case "$token" in
        virtio_mmio.device=*) devs="$devs device=''${token#virtio_mmio.device=}" ;;
        curie_rt_mode=*) mode="''${token#curie_rt_mode=}" ;;
        curie_rt_loops=*) loops="''${token#curie_rt_loops=}" ;;
        curie_rt_interval_us=*) interval_us="''${token#curie_rt_interval_us=}" ;;
        curie_rt_pi_iters=*) pi_iters="''${token#curie_rt_pi_iters=}" ;;
        curie_rt_dl_loops=*) dl_loops="''${token#curie_rt_dl_loops=}" ;;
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

    mount -t squashfs -o ro /dev/vda /nix/store || finish 121

    if [ "$mode" = "cpu-load" ]; then
      ${rtBenchBin}/bin/curie-rt-bench-guest --cpu-load --loops "$loops" --interval-us "$interval_us"
      finish $?
    fi
    if [ "$mode" = "segv-recovery" ]; then
      ${rtBenchBin}/bin/curie-rt-bench-guest --segv-recovery
      finish $?
    fi
    if [ "$mode" = "cpu-features" ]; then
      ${rtBenchBin}/bin/curie-rt-bench-guest --cpu-features
      finish $?
    fi
    if [ "$mode" = "fault-policy" ]; then
      ${rtBenchBin}/bin/curie-rt-bench-guest --fault-policy
      finish $?
    fi
    if [ "$mode" = "pku-probe" ]; then
      ${rtBenchBin}/bin/curie-rt-bench-guest --pku-probe
      finish $?
    fi

    # Ensure RT throttling does not interfere with deterministic SCHED_FIFO/DEADLINE runs.
    echo -1 > /proc/sys/kernel/sched_rt_runtime_us 2>/dev/null || true

    ${rtBenchBin}/bin/curie-rt-bench-guest \
      --loops "$loops" \
      --interval-us "$interval_us" \
      --pi-iters "$pi_iters" \
      --dl-loops "$dl_loops"
    finish $?
  '';

  initrd =
    pkgs.runCommand "curie-rt-bench-initrd"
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
        cp ${rtInit} root/init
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

        roots = ["virtio_mmio", "virtio_blk", "squashfs"]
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
        PY

        (cd root && find . | sort | cpio -o -H newc --quiet -R 0:0) | gzip -9 > "$out"
      '';

  rootfs = pkgs.callPackage "${pkgs.path}/nixos/lib/make-squashfs.nix" {
    fileName = "curie-rt-bench-rootfs";
    storeContents = [ rtBenchBin ];
    comp = "zstd -Xcompression-level 3";
  };

  rtBenchStaticBin = pkgs.pkgsStatic.stdenv.mkDerivation {
    pname = "curie-rt-bench-guest-static";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      $CC -O2 -Wall -Wextra -Werror -static -pthread ${./rt_bench_guest.c} -o curie-rt-bench-guest -lrt
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp curie-rt-bench-guest $out/bin/curie-rt-bench-guest
    '';
  };

  mossRootfs =
    pkgs.runCommand "curie-rt-bench-moss-rootfs.ext4"
      {
        nativeBuildInputs = [ pkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc
        chmod 1777 rootfs/tmp
        cp ${rtBenchStaticBin}/bin/curie-rt-bench-guest rootfs/sbin/init
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init
        mkfs.ext4 -F -q -d rootfs "$out" 16M
      '';

  guest = pkgs.runCommand "curie-rt-bench-guest" { } ''
    mkdir -p $out
    ln -s ${kernel.dev}/vmlinux $out/vmlinux
    ln -s ${initrd} $out/initrd
    ln -s ${rootfs} $out/rootfs.squashfs
  '';

  runner = pkgs.writeShellScriptBin "curie-rt-bench" ''
    export PATH="${
      lib.makeBinPath [
        curieFirecracker
        pkgs.python3
        pkgs.coreutils
      ]
    }:$PATH"
    export CURIE_RT_BENCH_GUEST="''${CURIE_RT_BENCH_GUEST:-${guest}}"
    export CURIE_RT_BENCH_MOSS_ROOTFS="''${CURIE_RT_BENCH_MOSS_ROOTFS:-${mossRootfs}}"
    export CURIE_FC_RUNNER="''${CURIE_FC_RUNNER:-${curieFirecracker}/bin/curie-firecracker}"
    exec ${pkgs.python3}/bin/python3 -B ${./curie_rt_bench.py} "$@"
  '';
in
{
  curie-rt-bench = runner;
  curie-rt-bench-guest = guest;
  curie-rt-bench-guest-bin = rtBenchBin;
}
