# 100% ElyLD guest OS + ElyMalloc + OpenZFS 2.4 + Linux 7.3 NixOS VM harness.
#
# Rebuilds the entire guest runtime stack with ElyLD (glibc, systemd, systemd
# initrd, bash, coreutils, python3, glib, zfs userspace & kernel module,
# Linux 7.3 kernel + in-tree modules, and ElyMalloc) while keeping pure host
# hypervisor / build-only compiler toolchains (qemu_kvm, virtiofsd, rustc,
# llvm, pandoc, go, ty, ruff) from stock nixpkgs so the VM builds in ~30 min
# instead of 3+ hours without excluding any guest runtime ELF.
#
# Usage (from the repo root):
#   nix build --impure --expr '(import ./tests/cyrene-elyld-guest-vm.nix { }).vm'
#   nix build --impure --expr '(import ./tests/cyrene-elyld-guest-vm.nix {
#     elyldFlake = builtins.getFlake "git+file:///path/to/wild";
#     elymallocFlake = builtins.getFlake "git+file:///path/to/mimalloc";
#   }).vm'
{
  nixosFlake ? builtins.getFlake (toString ../.),
  elyldFlake ? nixosFlake.inputs.elyld,
  elymallocFlake ? nixosFlake.inputs.elymalloc,
}:
let
  nixpkgs = nixosFlake.inputs.nixpkgs;
  lib = nixpkgs.lib;
  stockPkgs = import nixpkgs { system = "x86_64-linux"; };
  inputs = nixosFlake.inputs // {
    elyld = elyldFlake;
    elymalloc = elymallocFlake;
  };
  wildOverlay = import ../overlays/wild.nix inputs;

  # Build Cyrene's Linux 7.3 + ZFS 2.4 kernelPackages and ElyMalloc linked by
  # the exact same ElyLD + ElyMalloc inputs.
  baseCyrene = nixosFlake.nixosConfigurations.Cyrene.extendModules {
    modules = [
      (
        { lib, ... }:
        {
          nixpkgs.overlays = lib.mkAfter [
            wildOverlay
            (final: prev:
              builtins.removeAttrs (elymallocFlake.overlays.default final prev) [
                "mold-unwrapped"
              ]
            )
            (final: prev: {
              elymalloc = prev.elymalloc.overrideAttrs (old: {
                nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ final.elyld-ld ];
              });
              buildLinux =
                if !prev.stdenv.hostPlatform.isLinux || !prev.stdenv.hostPlatform.isx86_64 then
                  prev.buildLinux
                else
                  args:
                  let
                    kernelStdenv = args.stdenv or final.stdenv;
                    ccName = if kernelStdenv.cc.isClang then "clang" else "gcc";
                    extraCcArg = lib.optionalString kernelStdenv.cc.isClang " -Wno-unused-command-line-argument";
                    elyldKernelCc = final.writeTextFile {
                      name = "elyld-kernel-cc";
                      executable = true;
                      destination = "/bin/${ccName}";
                      text = ''
                        #!${final.runtimeShell}
                        exec ${lib.getExe kernelStdenv.cc.cc} -B${final.elyld-ld}/unwrapped-ld-prefix${extraCcArg} "$@"
                      '';
                    };
                  in
                  prev.buildLinux (
                    args
                    // {
                      extraMakeFlags = (args.extraMakeFlags or [ ]) ++ [
                        "CC=${elyldKernelCc}/bin/${ccName}"
                        "LD=${final.elyld-ld}/unwrapped-ld-prefix/ld"
                        "HOSTLD=${final.elyld-ld}/ld-prefix/ld"
                      ];
                    }
                  );
            })
          ];
        }
      )
    ];
  };

  sys = nixpkgs.lib.nixosSystem {
    system = "x86_64-linux";
    specialArgs = { inherit inputs; };
    modules = [
      (
        {
          lib,
          pkgs,
          modulesPath,
          ...
        }:
        {
          imports = [
            (modulesPath + "/virtualisation/qemu-vm.nix")
            ../modules/nixos/wild.nix
            elymallocFlake.nixosModules.malloc
            ../hosts/cyrene/zfs/boot.nix
            nixosFlake.inputs.lanzaboote.nixosModules.lanzaboote
          ];

          nixpkgs.overlays = [
            wildOverlay
            (import ../overlays/elfutils-fixes.nix)
            (final: prev: {
              elymalloc = baseCyrene.pkgs.elymalloc;
              # Keep pure host hypervisor / build-time-only toolchains cached.
              llvmPackages_21 = stockPkgs.llvmPackages_21;
              llvmPackages_22 = stockPkgs.llvmPackages_22;
              llvmPackages_23 = stockPkgs.llvmPackages_23;
              llvmPackages = stockPkgs.llvmPackages;
              bpftools = stockPkgs.bpftools;
              rustc = stockPkgs.rustc;
              cargo = stockPkgs.cargo;
              # Build guest Rust packages (e.g. nixos-init) against our ElyLD
              # stdenv + glibc while reusing cached rustc/cargo binaries.
              rustPlatform = final.makeRustPlatform {
                cargo = stockPkgs.cargo;
                rustc = stockPkgs.rustc;
              };
              virtiofsd = stockPkgs.virtiofsd;
              ty = stockPkgs.ty;
              ruff = stockPkgs.ruff;
              pandoc = stockPkgs.pandoc;
              pandoc-cli = stockPkgs.pandoc-cli;
              go = stockPkgs.go;
              go_1_27 = stockPkgs.go_1_27;
              # tzdata-2026f's `now.ck` compares zones against wall-clock `date +%s`
              # and fails once the system clock passes Nov 2026; pin the test clock
              # to 2026-01-01 so the check remains deterministic and still runs.
              tzdata = prev.tzdata.overrideAttrs (old: {
                postPatch =
                  (old.postPatch or "")
                  + ''
                    substituteInPlace Makefile --replace-fail 'CHECK_NOW_TIMESTAMP = $$(./date +%s)' 'CHECK_NOW_TIMESTAMP = 1767225600'
                  '';
              });
              systemd = prev.systemd.override {
                llvmPackages = stockPkgs.llvmPackages;
                bpftools = stockPkgs.bpftools;
                withEfi = false;
              };
            })
          ];

          networking.hostName = "Cyrene";
          environment.memoryAllocator.provider = "elymalloc";
          boot.kernelPackages = lib.mkForce baseCyrene.config.boot.kernelPackages;
          boot.lanzaboote.enable = lib.mkForce false;
          boot.loader.grub.enable = lib.mkForce false;
          boot.zfs.requestEncryptionCredentials = lib.mkForce false;
          boot.zswap.enable = lib.mkForce false;
          boot.kernel.sysctl."vm.min_free_kbytes" = lib.mkForce 65536;
          boot.kernelParams = lib.mkAfter [ "console=ttyS0,115200" ];
          services.qemuGuest.enable = lib.mkForce false;
          system.switch.enable = false;
          environment.stub-ld.enable = false;
          security.sudo.enable = lib.mkForce false;
          security.wrappers = lib.mkForce { };
          documentation.enable = lib.mkForce false;
          documentation.nixos.enable = lib.mkForce false;
          nix.enable = lib.mkForce false;
          programs.less.enable = lib.mkForce false;

          virtualisation = {
            memorySize = 2048;
            cores = 2;
            diskSize = 2048;
            graphics = false;
            qemu.package = stockPkgs.qemu_kvm;
          };

          # Deterministic in-guest strict verification service reporting to
          # /dev/ttyS0 and powering off cleanly on completion.
          systemd.services.cyrene-strict-verify = {
            description = "Strict Cyrene full-ElyLD + ElyMalloc boot verifier";
            after = [ "multi-user.target" ];
            wantedBy = [ "multi-user.target" ];
            path = with pkgs; [
              bashInteractive
              coreutils
              gnugrep
              gawk
              kmod
              zfs_2_4
              systemd
            ];
            serviceConfig = {
              Type = "oneshot";
              StandardOutput = "tty";
              StandardError = "tty";
              TTYPath = "/dev/ttyS0";
            };
            script = ''
              set -euo pipefail
              echo "=== CYRENE_FULL_ELYLD_VERIFY_START ==="
              cat /proc/version
              uname -a
              failed=$(systemctl --failed --no-legend --no-pager | grep -v cyrene-strict-verify || true)
              echo "FAILED_UNITS=$failed"
              test -z "$failed"
              ! journalctl -b -k --no-pager | grep -E 'Out of memory: Killed process|Kernel panic|Oops:|BUG: |Unknown symbol'
              modprobe zfs
              lsmod | grep -w zfs
              lsmod | grep -w spl
              zpool --version
              test -s /etc/ld-nix.so.preload
              cat /etc/ld-nix.so.preload
              grep -q 'malloc-provider-elymalloc' /etc/ld-nix.so.preload
              grep -q 'libmimalloc.so' /etc/ld-nix.so.preload
              grep -q 'libmimalloc-secure.so.3' /etc/ld-nix.so.preload
              grep -q 'malloc-provider-elymalloc/lib/libmimalloc.so' /proc/self/maps
              j_pid=$(systemctl show -p MainPID --value systemd-journald)
              test -n "$j_pid" && [ "$j_pid" -gt 1 ]
              grep -q 'malloc-provider-elymalloc/lib/libmimalloc.so' "/proc/$j_pid/maps"
              test "$(dd if=/dev/zero bs=24 count=1 2>/dev/null | wc -c)" = 24
              echo "BOOTED_SYSTEM=$(readlink -f /run/booted-system)"
              echo "SYSTEMD=$(readlink -f /run/booted-system/systemd/lib/systemd/systemd)"
              echo "BASH=$(readlink -f /run/current-system/sw/bin/bash)"
              echo "DD=$(readlink -f /run/current-system/sw/bin/dd)"
              echo "ZPOOL=$(readlink -f /run/current-system/sw/bin/zpool)"
              echo "LIBC=$(awk '/libc\.so\.6/{print $NF; exit}' /proc/self/maps)"
              echo "LDSO=$(awk '/ld-linux-x86-64\.so\.2/{print $NF; exit}' /proc/self/maps)"
              echo "ELYMALLOC=$(awk '/libmimalloc\.so/{print $NF; exit}' /proc/self/maps)"
              echo "KMOD_DIR=$(readlink -f /run/booted-system/kernel-modules)"
              echo "INITRD=$(readlink -f /run/booted-system/initrd)"
              echo "=== CYRENE_FULL_ELYLD_VERIFY_PASS ==="
              systemctl poweroff --no-block
            '';
          };

          system.stateVersion = "25.11";
        }
      )
    ];
  };
in
{
  inherit sys;
  glibc = sys.pkgs.glibc;
  systemd = sys.pkgs.systemd;
  bash = sys.pkgs.bashInteractive;
  zfsUser = sys.pkgs.zfs_2_4;
  elymalloc = baseCyrene.pkgs.elymalloc;
  kernelDev = baseCyrene.config.boot.kernelPackages.kernel.dev;
  vm = sys.config.system.build.vm;
}
