# Cyrene Live USB Image (`M6.9a` / `DAB-453`)

Reusable hybrid UEFI/USB NixOS live image defined in [`modules/nixos/live-usb.nix`](../modules/nixos/live-usb.nix) and exported from [`flake.nix`](../flake.nix) as:

- `nixosConfigurations.cyrene-live-usb`
- `packages.x86_64-linux.cyrene-live-iso`

The image is built on nixpkgs' `installer/cd-dvd/installation-cd-minimal.nix` with:

- Hybrid UEFI + USB boot (`isoImage.makeEfiBootable = true`, `isoImage.makeUsbBootable = true`)
- Filesystem support: `zfs`, `vfat`, `xfs`, `btrfs`, `ext4`
- Deterministic live-USB ZFS `hostId = "c0de1001"` (does not collide with Cyrene's installed `69e5e3ea`)
- `linux-firmware` + NetworkManager with `iwd` Wi-Fi backend + SSH rescue (`services.openssh.enable = true`)
- Rescue/install toolchain: `nixos-install-tools` (`nixos-install`), `zfs`, `cryptsetup`, `mdadm`, `parted`, `gptfdisk`, `sbctl`, `nvme-cli`, `smartmontools`, `git`, `curl`, `tmux`, `ripgrep`
- Deadlock-free swap tuning: `zswap` (`zstd` / `zsmalloc`, `maxPoolPercent = 25`) and `vm.swappiness = 10` (zero ZVOL swap by default)
- Optional Elysia + Sprout demo staging hook: `cyrene.liveUsb.elysiaDemoEfi` (default `null`; legacy alias `cyrene.liveUsb.mossDemoEfi` retained)

## Build

Evaluate the derivation without building the multi-GB ISO:

```bash
nix eval --no-write-lock-file .#packages.x86_64-linux.cyrene-live-iso.drvPath
```

Build the full hybrid ISO image:

```bash
nix build .#packages.x86_64-linux.cyrene-live-iso
ls -lh result/iso/
```

## Verify Before Flashing

Generate or check SHA-256 and inspect the hybrid partition table / EFI boot entry:

```bash
sha256sum result/iso/nixos-cyrene-live-*.iso
fdisk -l result/iso/nixos-cyrene-live-*.iso
```

## Flash to USB

Identify the target removable device carefully (verify model/size with `lsblk`), unmount any mounted partitions, and write the raw hybrid ISO:

```bash
lsblk -o NAME,SIZE,TRAN,MODEL,MOUNTPOINTS
sudo dd if=result/iso/nixos-cyrene-live-*.iso of=/dev/sdX bs=4M status=progress oflag=sync
sync
```

> Replace `/dev/sdX` with the actual USB block device. Never write to an internal NVMe drive.

## Boot & Rescue

1. Boot the target machine from the USB stick in **UEFI mode** (disable Secure Boot or enroll keys matching your image).
2. The live console logs in automatically as `nixos` (passwordless `sudo`).
3. Connect to networking if needed:
   - Wired: automatic via NetworkManager.
   - Wi-Fi (`iwd` backend): run `nmtui` or `nmcli device wifi connect <SSID> --ask`.
4. To enable SSH rescue login, either set a password (`passwd` / `sudo passwd`) or add your SSH public key to `~/.ssh/authorized_keys` / `/root/.ssh/authorized_keys`.
5. When rescuing Cyrene's encrypted `rpool`, always import with `-f` because the live USB uses a distinct `hostId` (`c0de1001`):

```bash
sudo zpool import -N -R /mnt -f rpool
sudo zfs load-key rpool
```

See [`hosts/cyrene/rescue.sh`](../hosts/cyrene/rescue.sh) for the existing mount/enter/install/umount rescue helper.

## Optional Moss + Sprout Demo Profile

To include a built Moss + Sprout demo `.efi` binary in the ISO, import `modules/nixos/live-usb.nix` in a NixOS configuration and set `cyrene.liveUsb.mossDemoEfi`:

```nix
{
  imports = [ ./modules/nixos/live-usb.nix ];

  cyrene.liveUsb = {
    mossDemoEfi = /path/to/moss-demo.efi;
    mossDemoTitle = "Moss Kernel Demo (x86_64 EFI)";
  };
}
```

Because nixpkgs' `iso-image.nix` keeps the El Torito FAT image (`boot/efi.img`) internal, `mossDemoEfi` is staged on the ISO9660 tree at `/EFI/moss/moss-demo.efi` alongside `/EFI/moss/README.txt`. It can be chainloaded from a UEFI Shell or GRUB command line, or copied onto a FAT32 EFI System Partition. Automatic FAT ESP integration and a Sprout menu entry are tracked under the follow-up `M6.9d`/`M6.9e` milestones.

## Automated QEMU + OVMF Oracle (`M6.9e` / `DAB-457`)

`packages.x86_64-linux.curie-live-usb-oracle` wraps `packages/curie-live-usb-oracle/curie_live_usb_oracle.py` to automate end-to-end live-USB and ZFS installer verification across three modes:

- `--mode plan`: host-only dry-run check. Builds the virtual disk topology (`2x rpool` mirror + `1x agents`, optional dedicated swap disk for `--swap-backend partition`), constructs headless QEMU/OVMF `q35` command lines, creates ephemeral `0600` key files (wiped on exit), verifies `cyrene-zfs-provision` refuses ZVOL swap by default, validates the generated plan JSON and `hardware-storage.nix`, and emits a structured JSON report.
- `--mode install`: boots `cyrene-live-iso` under QEMU + OVMF, drives `cyrene-zfs-provision --apply` over serial console using `0600` guest key files, runs a synthetic memory-pressure check confirming active encrypted partition/RAID1 swap + `zswap` (`zstd`/`zsmalloc`) without ZVOL deadlock, and validates canary persistence across pool export and re-import.
- `--mode full`: runs `install`, powers off the live ISO cleanly, reboots QEMU/OVMF without the ISO to boot from the installed target's mirrored FAT32 ESP, and verifies target boot health markers.

```bash
# Host-only plan & hygiene check (no ISO/KVM required)
nix run --no-write-lock-file .#curie-live-usb-oracle -- --mode plan

# Full live QEMU + OVMF run against a built ISO
nix run --no-write-lock-file .#curie-live-usb-oracle -- \
  --mode install \
  --iso result/iso/nixos-cyrene-live-*.iso \
  --disk-bus nvme \
  --swap-backend mdadm-raid1 \
  --report-out /tmp/live-usb-oracle-report.json
```

Passphrases and raw key files are never accepted on CLI argv or emitted in JSON reports; supply caller-managed files only via `--root-key-file` / `--agents-key-file` with mode `0600`.

## Relationship to M6.9

This image is **M6.9a** (`DAB-453`) of the [M6.9 architecture](https://linear.app/dabney-moe-website/document/m69-architecture-flashable-live-usb-zfs-provisioner-installer-and-boot-1e153a690360):

- **M6.9a** (`DAB-453`): Flashable hybrid UEFI Cyrene + optional Moss demo live USB image (this document).
- **M6.9b**: Declarative ZFS & multi-pool storage provisioner (`packages/cyrene-zfs-provision/`) — mirrors, RAIDZ1/2/3, encrypted root + child encryption roots, dataset policy.
- **M6.9c**: Deadlock-free high-pressure swap (`zswap` + encrypted raw/RAID1 swap partition) and build-scratch provisioning.
- **M6.9d**: Read-only `#![no_std]` `moss-zfs` boot loader stage in Sprout behind a mirrored FAT32 Stage-1 ESP.
- **M6.9e** (`DAB-457`): End-to-end QEMU OVMF live-USB boot and automated ZFS install CI oracle (`packages/curie-live-usb-oracle/`).
