# Reproducible NixOS x86_64 glibc userspace guest images for moss-kernel (TYL-162):
#
#   - `moss-nixos-squashfs`: uncompressed SquashFS 4.0 image (`-noI -noD -noF -noX
#     -no-exports -noappend`, 128 KiB blocks) containing the full `/nix/store`
#     closure of dynamically linked NixOS glibc `bash`, `coreutils`, `gnugrep`,
#     `elymalloc` (`libmimalloc.so`), and an `ElyLD`-linked probe binary
#     (`moss-elyld-probe`). Mounting at `/nix/store` exposes `/nix/store/<hash>-...`.
#   - `moss-nixos-rootfs`: minimal ext4 rootfs image (`vda`) with `/dev`, `/tmp`,
#     `/proc`, `/sys`, `/etc`, empty `/nix/store` mountpoint, `/bin/sh`, and
#     `/sbin/init` (`/bin/init`) running the NixOS glibc + ElyLD + ElyMalloc
#     smoke suite and printing `MOSS_NIXOS_SMOKE_PASS`.
#   - `moss-nixos-rootfs-combined`: single-disk ext4 variant with the same
#     `/nix/store` closure baked directly into `/nix/store` for fast single-disk
#     glibc debugging.
#   - `moss-nixos-manifest`: JSON manifest of exact store paths and image metadata.
{
  pkgs,
  nixpkgs,
  inputs,
  curieFirecracker ? null,
  system ? "x86_64-linux",
}:

let
  lib = nixpkgs.lib;

  guestPkgs = import nixpkgs {
    inherit system;
    config.allowUnfree = true;
    overlays = [
      inputs.elymalloc.overlays.default
      inputs.elyld.overlays.default
    ];
  };

  elymallocPkg = guestPkgs.elymalloc.overrideAttrs (_: {
    doCheck = false;
  });

  # Small dynamically linked C binary linked with ElyLD against NixOS glibc.
  # Exercises heap allocation (verifying ElyMalloc LD_PRELOAD interposition via
  # `mi_version` / `mi_usable_size`), uname(), getpid(), and clock_gettime().
  elyldProbeSrc = guestPkgs.writeText "moss-elyld-probe.c" ''
    #define _GNU_SOURCE
    #include <dlfcn.h>
    #include <stdint.h>
    #include <stdio.h>
    #include <stdlib.h>
    #include <string.h>
    #include <sys/utsname.h>
    #include <time.h>
    #include <unistd.h>

    typedef int (*mi_version_fn)(void);
    typedef size_t (*mi_usable_size_fn)(const void *);

    static int verify_alloc(size_t sz, uint8_t pat) {
        uint8_t *p = (uint8_t *)malloc(sz);
        if (!p) return 1;
        memset(p, pat, sz);
        for (size_t i = 0; i < sz; i++) {
            if (p[i] != pat) {
                free(p);
                return 2;
            }
        }
        uint8_t *q = (uint8_t *)realloc(p, sz * 2);
        if (!q) {
            free(p);
            return 3;
        }
        for (size_t i = 0; i < sz; i++) {
            if (q[i] != pat) {
                free(q);
                return 4;
            }
        }
        free(q);
        return 0;
    }

    int main(int argc, char **argv) {
        int require_elymalloc = 0;
        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--require-elymalloc") == 0) {
                require_elymalloc = 1;
            }
        }

        struct utsname uts;
        if (uname(&uts) != 0) {
            perror("uname");
            return 10;
        }

        struct timespec ts;
        if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
            perror("clock_gettime");
            return 11;
        }

        const size_t sizes[] = { 32, 4096, 65536, 262144 };
        for (size_t i = 0; i < sizeof(sizes) / sizeof(sizes[0]); i++) {
            int rc = verify_alloc(sizes[i], (uint8_t)(0xA0 + i));
            if (rc != 0) {
                fprintf(stderr, "alloc check failed size=%zu rc=%d\n", sizes[i], rc);
                return 20 + rc;
            }
        }

        mi_version_fn mi_ver = (mi_version_fn)dlsym(RTLD_DEFAULT, "mi_version");
        mi_usable_size_fn mi_usable = (mi_usable_size_fn)dlsym(RTLD_DEFAULT, "mi_usable_size");
        int elymalloc_active = (mi_ver != NULL);
        int ver = elymalloc_active ? mi_ver() : 0;

        if (elymalloc_active && mi_usable != NULL) {
            void *probe = malloc(128);
            if (!probe) return 30;
            size_t usable = mi_usable(probe);
            free(probe);
            if (usable < 128) {
                fprintf(stderr, "mi_usable_size(%zu) < 128\n", usable);
                return 31;
            }
        }

        if (require_elymalloc && !elymalloc_active) {
            fprintf(stderr, "FAIL: --require-elymalloc set but mi_version symbol not interposed\n");
            return 32;
        }

        printf(
            "ELYLD_PROBE_OK pid=%ld sys=%s rel=%s arch=%s elymalloc=%s mi_version=%d alloc_check=ok\n",
            (long)getpid(),
            uts.sysname,
            uts.release,
            uts.machine,
            elymalloc_active ? "yes" : "no",
            ver
        );
        fflush(stdout);
        return 0;
    }
  '';

  elyldProbe = guestPkgs.runCommand "moss-elyld-probe"
    {
      nativeBuildInputs = [
        guestPkgs.stdenv.cc
        guestPkgs.elyld-ld
        guestPkgs.binutils-unwrapped
      ];
    }
    ''
      mkdir -p "$out/bin"
      $CC -O2 -Wall -Wextra -Werror \
        -B${guestPkgs.elyld-ld}/ld-prefix \
        ${elyldProbeSrc} -ldl -o "$out/bin/moss-elyld-probe"
      readelf -p .comment "$out/bin/moss-elyld-probe" | grep -q "Linker: ElyLD "
      # Quick host sanity check that the dynamically linked binary executes cleanly.
      "$out/bin/moss-elyld-probe"
    '';

  guestTools = guestPkgs.buildEnv {
    name = "moss-nixos-tools";
    paths = [
      guestPkgs.bash
      guestPkgs.coreutils
      guestPkgs.gnugrep
      elyldProbe
    ];
    ignoreCollisions = true;
  };

  smokeScript = guestPkgs.writeShellScriptBin "moss-nixos-smoke" ''
    set -euo pipefail
    export PATH="${guestTools}/bin:/bin:/sbin"
    export HOME=/tmp
    export TMPDIR=/tmp

    echo "==> moss-nixos-smoke starting (pid=$$)"
    uname -a

    store_count="$(ls -1 /nix/store | wc -l)"
    echo "==> /nix/store entries: $store_count"
    if [ "$store_count" -lt 3 ]; then
      echo "FAIL: /nix/store appears empty or unmounted (count=$store_count)" >&2
      exit 10
    fi

    echo "moss-nixos-glibc-ok" | grep -q '^moss-nixos-glibc-ok$'

    printf 'tmp-rw-ok\n' > /tmp/moss-nixos-tmp-check
    grep -q '^tmp-rw-ok$' /tmp/moss-nixos-tmp-check

    echo "==> running ElyLD-linked probe (glibc malloc)"
    moss-elyld-probe

    elymalloc_so="${elymallocPkg}/lib/libmimalloc.so"
    if [ ! -r "$elymalloc_so" ]; then
      echo "FAIL: missing ElyMalloc library at $elymalloc_so" >&2
      exit 11
    fi
    echo "==> running ElyLD-linked probe with LD_PRELOAD=$elymalloc_so"
    LD_PRELOAD="$elymalloc_so" moss-elyld-probe --require-elymalloc

    echo "MOSS_NIXOS_SMOKE_PASS"
    exit 0
  '';

  storeContents = [
    smokeScript
    guestTools
    elymallocPkg
  ];

  closureInfo = guestPkgs.closureInfo { rootPaths = storeContents; };

  # Uncompressed SquashFS 4.0 (`-noI -noD -noF -noX -no-exports -noappend`,
  # 128 KiB block size) so Moss's pure no_std SquashFS v4 reader mounts `/nix/store`
  # directly without needing an in-kernel decompressor.
  mossNixosSquashfs =
    guestPkgs.runCommand "moss-nixos-store.squashfs"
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

        # Verify SquashFS 4.0 superblock magic ('hsqs'), version 4.0, and uncompressed flags.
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
        # Bits 0..3: UNCOMPRESSED_INODES, UNCOMPRESSED_DATA, (reserved), UNCOMPRESSED_FRAGMENTS
        assert (flags & 0x0001) and (flags & 0x0002) and (flags & 0x0008), f"expected uncompressed flags, got {hex(flags)}"
        print(f"OK SquashFS 4.0 uncompressed: inodes={inodes} block_size={block_size} flags={hex(flags)}")
        PY
      '';

  initScript = ''
    #!${guestPkgs.bash}/bin/bash
    exec ${smokeScript}/bin/moss-nixos-smoke "$@"
  '';

  mkExt4Rootfs =
    {
      name,
      embedStore,
      sizeMb,
    }:
    guestPkgs.runCommand name
      {
        nativeBuildInputs = [ guestPkgs.e2fsprogs ];
      }
      ''
        mkdir -p rootfs/bin rootfs/sbin rootfs/dev rootfs/tmp rootfs/proc rootfs/sys rootfs/etc rootfs/lib64 rootfs/nix/store
        chmod 1777 rootfs/tmp

        ln -s ${guestPkgs.bash}/bin/bash rootfs/bin/sh
        ln -s ${guestPkgs.bash}/bin/bash rootfs/bin/bash
        ln -s ${guestPkgs.glibc}/lib/ld-linux-x86-64.so.2 rootfs/lib64/ld-linux-x86-64.so.2

        cat > rootfs/sbin/init <<'EOF'
        ${initScript}
        EOF
        chmod 0755 rootfs/sbin/init
        ln -s /sbin/init rootfs/bin/init

        cat > rootfs/etc/os-release <<'EOF'
        NAME="NixOS (Moss Guest)"
        ID=nixos
        PRETTY_NAME="NixOS x86_64 minimal closure on Moss"
        EOF
        cat > rootfs/etc/passwd <<'EOF'
        root:x:0:0:root:/root:/bin/sh
        EOF
        cat > rootfs/etc/group <<'EOF'
        root:x:0:
        EOF

        ${lib.optionalString embedStore ''
          while IFS= read -r path; do
            base="$(basename "$path")"
            cp -a "$path" "rootfs/nix/store/$base"
          done < ${closureInfo}/store-paths
        ''}

        mkfs.ext4 -F -q -d rootfs "$out" ${toString sizeMb}M
      '';

  mossNixosRootfs = mkExt4Rootfs {
    name = "moss-nixos-rootfs.ext4";
    embedStore = false;
    sizeMb = 16;
  };

  mossNixosRootfsCombined = mkExt4Rootfs {
    name = "moss-nixos-rootfs-combined.ext4";
    embedStore = true;
    sizeMb = 256;
  };

  mossNixosManifest = guestPkgs.writeText "moss-nixos-manifest.json" (
    builtins.toJSON {
      squashfs = "${mossNixosSquashfs}";
      rootfs = "${mossNixosRootfs}";
      rootfs_combined = "${mossNixosRootfsCombined}";
      init = "/sbin/init";
      bash = "${guestPkgs.bash}/bin/bash";
      glibc_ld = "${guestPkgs.glibc}/lib/ld-linux-x86-64.so.2";
      elymalloc_so = "${elymallocPkg}/lib/libmimalloc.so";
      elyld_probe = "${elyldProbe}/bin/moss-elyld-probe";
      smoke_script = "${smokeScript}/bin/moss-nixos-smoke";
      squashfs_format = {
        version = "4.0";
        compression = "uncompressed";
        block_size = 131072;
        mountpoint = "/nix/store";
      };
    }
  );
  mossNixosRunner =
    if curieFirecracker == null then
      null
    else
      pkgs.writeShellScriptBin "moss-nixos-runner" ''
        set -euo pipefail
        kernel=""
        combined=0
        vcpus=4
        mem_mib=512
        timeout_s=30
        init_path="/sbin/init"
        extra_fc_args=()

        while [ "$#" -gt 0 ]; do
          case "$1" in
            --kernel) kernel="$2"; shift 2 ;;
            --combined) combined=1; shift ;;
            --vcpus) vcpus="$2"; shift 2 ;;
            --mem-mib) mem_mib="$2"; shift 2 ;;
            --timeout) timeout_s="$2"; shift 2 ;;
            --init) init_path="$2"; shift 2 ;;
            *) extra_fc_args+=("$1"); shift ;;
          esac
        done

        if [ -z "$kernel" ]; then
          echo "Usage: moss-nixos-runner --kernel <moss-x86_64.elf> [--combined] [--vcpus N] [--mem-mib N] [--timeout S] [--gdb ...]" >&2
          exit 2
        fi

        work="$(mktemp -d "''${TMPDIR:-/tmp}/moss-nixos-run.XXXXXX")"
        trap 'rm -rf "$work"' EXIT

        if [ "$combined" -eq 1 ]; then
          cp "${mossNixosRootfsCombined}" "$work/rootfs.ext4"
          chmod u+w "$work/rootfs.ext4"
          "${curieFirecracker}/bin/curie-firecracker" \
            --kernel "$kernel" \
            --no-initrd \
            --no-rootfs \
            --rw-rootfs "$work/rootfs.ext4" \
            --vcpus "$vcpus" \
            --mem-mib "$mem_mib" \
            --timeout "$timeout_s" \
            --expect-pattern "MOSS_NIXOS_SMOKE_PASS" \
            --extra-boot-args="--init=$init_path --rootfs=ext4fs --automount=/dev,devfs --automount=/tmp,tmpfs --automount=/proc,procfs --automount=/sys,sysfs" \
            "''${extra_fc_args[@]}"
        else
          cp "${mossNixosRootfs}" "$work/rootfs.ext4"
          chmod u+w "$work/rootfs.ext4"
          "${curieFirecracker}/bin/curie-firecracker" \
            --kernel "$kernel" \
            --no-initrd \
            --no-rootfs \
            --rw-rootfs "$work/rootfs.ext4" \
            --ro-drive "${mossNixosSquashfs}" \
            --vcpus "$vcpus" \
            --mem-mib "$mem_mib" \
            --timeout "$timeout_s" \
            --expect-pattern "MOSS_NIXOS_SMOKE_PASS" \
            --extra-boot-args="--init=$init_path --rootfs=ext4fs --automount=/dev,devfs --automount=/tmp,tmpfs --automount=/proc,procfs --automount=/sys,sysfs --automount=/nix/store,squashfs" \
            "''${extra_fc_args[@]}"
        fi
      '';
in
{
  moss-nixos-squashfs = mossNixosSquashfs;
  moss-nixos-rootfs = mossNixosRootfs;
  moss-nixos-rootfs-combined = mossNixosRootfsCombined;
  moss-nixos-manifest = mossNixosManifest;
  moss-elyld-probe = elyldProbe;
  moss-nixos-runner = mossNixosRunner;
}
