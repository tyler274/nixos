# Cyrene Live USB Image (`M6.9a` / `DAB-453`)

Reusable hybrid UEFI/USB NixOS live image consuming `inputs.elysian-realm.nixosModules.live-usb` and exported from [`flake.nix`](../flake.nix) as:

- `nixosConfigurations.cyrene-live-usb`
- `packages.x86_64-linux.cyrene-live-iso`

The image is built on nixpkgs' `installer/cd-dvd/installation-cd-minimal.nix` with:

- Hybrid UEFI + USB boot (`isoImage.makeEfiBootable = true`, `isoImage.makeUsbBootable = true`)
- Filesystem support: `zfs`, `vfat`, `xfs`, `btrfs`, `ext4`
- Deterministic live-USB ZFS `hostId = "c0de1001"` (does not collide with Cyrene's installed `69e5e3ea`)
- `linux-firmware` + NetworkManager with `iwd` Wi-Fi backend + SSH rescue (`services.openssh.enable = true`)
- Rescue/install toolchain: `nixos-install-tools` (`nixos-install`), `zfs`, `cryptsetup`, `mdadm`, `parted`, `gptfdisk`, `sbctl`, `nvme-cli`, `smartmontools`, `git`, `curl`, `tmux`, `ripgrep`
- Deadlock-free swap tuning: `zswap` (`zstd` / `zsmalloc`, `maxPoolPercent = 25`) and `vm.swappiness = 10` (zero ZVOL swap by default)
- Optional Elysia + PhiLia093 demo staging hook: `elysian.liveUsb.elysiaDemoEfi` (backwards-compatible alias `cyrene.liveUsb.elysiaDemoEfi`, default `null`)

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

## Optional Elysia + PhiLia093 Demo Profile

To include a built Elysia + PhiLia093 demo `.efi` binary in the ISO, import `inputs.elysian-realm.nixosModules.live-usb` in a NixOS configuration and set `elysian.liveUsb.elysiaDemoEfi`:

```nix
{
  imports = [ inputs.elysian-realm.nixosModules.live-usb ];

  elysian.liveUsb = {
    elysiaDemoEfi = /path/to/elysia-demo.efi;
    elysiaDemoTitle = "Elysia Kernel Demo (x86_64 EFI)";
  };
}
```

Because nixpkgs' `iso-image.nix` keeps the El Torito FAT image (`boot/efi.img`) internal, `elysiaDemoEfi` is staged on the ISO9660 tree at `/EFI/elysia/elysia-demo.efi` alongside `/EFI/elysia/README.txt`. It can be chainloaded from a UEFI Shell or GRUB command line, or copied onto a FAT32 EFI System Partition. Automatic FAT ESP integration and a PhiLia093 menu entry are tracked under the follow-up `M6.9d`/`M6.9e` milestones.

## Automated QEMU + OVMF Oracle (`M6.9e` / `DAB-457`)

The automated live-USB QEMU/OVMF oracle and declarative ZFS provisioner have migrated to [`tyler274/elysian-realm`](https://github.com/tyler274/elysian-realm) (`nix run github:tyler274/elysian-realm#elysian-live-usb-oracle` and `#zfs-provision`). Passphrases and raw key files are never accepted on CLI argv or emitted in JSON reports; supply caller-managed files only via `--root-key-file` / `--agents-key-file` with mode `0600`.

## Relationship to M6.9

This image is **M6.9a** (`DAB-453`) of the [M6.9 architecture](https://linear.app/dabney-moe-website/document/m69-architecture-flashable-live-usb-zfs-provisioner-installer-and-boot-1e153a690360):

- **M6.9a** (`DAB-453`): Flashable hybrid UEFI Cyrene + optional Elysia demo live USB image (this document).
- **M6.9b**: Declarative ZFS & multi-pool storage provisioner (migrated to `tyler274/elysian-realm` `nix/packages/zfs-provision/`).
- **M6.9c**: Deadlock-free high-pressure swap (`zswap` + encrypted raw/RAID1 swap partition) and build-scratch provisioning.
- **M6.9d**: Read-only `#![no_std]` ZFS boot loader stage in `PhiLia093` behind a mirrored FAT32 Stage-1 ESP.
- **M6.9e** (`DAB-457`): End-to-end QEMU OVMF live-USB boot and automated ZFS install CI oracle (migrated to `tyler274/elysian-realm` `nix/packages/live-usb-oracle/`).
