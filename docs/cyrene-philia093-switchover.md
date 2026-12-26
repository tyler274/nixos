# Cyrene PhiLia093 Bootloader Switchover & Rollback Runbook (TYL-155)

Cyrene's bootloader switchover from Lanzaboote to [PhiLia093 (derived from Edera Sprout)](https://github.com/tyler274/PhiLia093) is strictly **opt-in** behind `cyrene.boot.usePhiLia093 = false;` (`hosts/cyrene/zfs/philia093.nix`; legacy alias `cyrene.boot.useSprout` retained via `lib.mkRenamedOptionModule`). Leaving it `false` keeps Cyrene's bare-metal Lanzaboote configuration unchanged.

## 1. Architecture Summary

- **`hosts/cyrene/zfs/philia093.nix`** (imported by `hosts/cyrene/zfs/boot.nix`):
  - Default (`cyrene.boot.usePhiLia093 = false`): `boot.lanzaboote.enable = true`, `boot.philia093.enable = false`.
  - Enabled (`cyrene.boot.usePhiLia093 = true`): disables `boot.lanzaboote`, enables `boot.philia093`, reuses Cyrene's existing `/var/lib/sbctl` PKI store (`pkiBundle = "/var/lib/sbctl"`), keeps `configurationLimit = 20`, preserves `boot.zfs.requestEncryptionCredentials = [ "rpool" ]` and `boot.zfs.forceImportRoot = true`, and exposes `cyrene.boot.philia093.extraProfiles` (defaulting to `extraProfiles.elysia` pointing at `inputs.elysia.packages.x86_64-linux.elysia-uefi` for signed dual-kernel Linux + Elysia boot; legacy alias `cyrene.boot.sprout` retained).
- **Safe ESP coexistence**: `philia093-nixos-tool install` (compat `sprout-nixos-tool`) writes PhiLia093 to `\EFI\sprout\sproutx64.efi` (and fallback `\EFI\BOOT\BOOTX64.EFI`), signs NixOS UKIs under `\EFI\Linux\nixos-generation-*.efi`, and never deletes foreign ESP files (including Lanzaboote's `\EFI\systemd\systemd-bootx64.efi`).

## 2. Pre-Switchover Verification (Zero Bare-Metal Risk)

The automated NixOS evaluation, ElyLD build audit, and ephemeral-key OVMF Secure Boot + `swtpm` boot harness (`nix/tests/cyrene-sprout-eval.nix` / `nix/tests/cyrene-sprout-ovmf.py`) now live in [`tyler274/elysian-realm`](https://github.com/tyler274/elysian-realm) (exported as `lib.mkCyreneSproutEval`). Run them from `tyler274/elysian-realm` before touching bare metal, without touching `/var/lib/sbctl` or host `/boot`.

## 3. Bare-Metal Switchover Procedure (Owner-Gated)

1. **Pre-flight backup & NVRAM inventory**:
   ```bash
   sudo zfs snapshot rpool/nixos/root@pre-philia093-switchover
   efibootmgr -v | tee ~/pre-philia093-efibootmgr.txt
   sudo sbctl status
   ```
   Confirm `/var/lib/sbctl/keys/db/db.{key,pem}` exists and is backed up offline. Record Lanzaboote's existing `BootXXXX` entry (pointing to `\EFI\systemd\systemd-bootx64.efi`).
2. **Enable opt-in switchover in `hosts/cyrene/default.nix`** (or a dedicated local override):
   ```nix
   cyrene.boot = {
     usePhiLia093 = true;
     philia093 = {
       efiBinaryPath = /path/to/verified/philia093.efi;
       # Optional dual-kernel Elysia profile:
       # extraProfiles.elysia = {
       #   kind = "elysia";
       #   title = "Elysia Kernel (x86_64)";
       #   efiBinary = /path/to/elysia-efi-stub.efi;
       #   sortKey = "elysia";
       #   options = [ "console=ttyS0" ];
       # };
     };
   };
   ```
3. **Install without modifying default boot order first** (recommended one-shot trial):
   ```bash
   nixos-rebuild boot --flake ~/code/nixos#Cyrene --sudo
   sudo philia093-nixos-tool verify --esp /boot --pki /var/lib/sbctl
   efibootmgr -v   # confirm both PhiLia093 and prior Lanzaboote entries exist
   ```
   Use `sudo efibootmgr --bootnext <PhiLia093BootNum>` to test PhiLia093 on the next reboot only. If anything fails, a power cycle automatically falls back to Lanzaboote.
4. **Promote after verifying a clean boot**:
   - Confirm `bootctl status` / `sbctl status` reports Secure Boot enforcing and ZFS `rpool` mounted cleanly.
   - Optionally promote PhiLia093's `BootXXXX` entry to the front of `BootOrder` while keeping Lanzaboote's `BootXXXX` entry as the second fallback entry.

## 4. Rollback Procedure

If a PhiLia093 boot fails or needs to be reverted:

1. Select the preserved Lanzaboote (`Linux Boot Manager` / `\EFI\systemd\systemd-bootx64.efi`) entry in the UEFI firmware boot menu (or simply reboot if testing via `--bootnext`).
2. Once booted into Cyrene, set `cyrene.boot.usePhiLia093 = false;` (or revert the commit).
3. Run `nixos-rebuild switch --flake ~/code/nixos#Cyrene --sudo` to restore Lanzaboote as `system.build.installBootLoader` and re-sign generations with Lanzaboote.
4. Confirm `efibootmgr -v` and `sbctl verify`.
