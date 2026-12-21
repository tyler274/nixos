# Cyrene Sprout Bootloader Switchover & Rollback Runbook (TYL-155)

> **Note:** Sprout is now branded **PhiLia093** (a fork of Edera Sprout,
> Apache-2.0). See [cyrene-philia093-switchover.md](cyrene-philia093-switchover.md)
> for the preferred `cyrene.boot.usePhiLia093` options and LiveUSB graphical
> bootmenu wiring. Legacy `cyrene.boot.useSprout` remains supported as an opt-in
> alias defaulting to `false`.

Cyrene's bootloader switchover from Lanzaboote to [Sprout](https://github.com/tyler274/sprout) is strictly **opt-in** behind `cyrene.boot.useSprout = false;` (`hosts/cyrene/zfs/sprout.nix`). Leaving it `false` keeps Cyrene's bare-metal Lanzaboote configuration unchanged.

## 1. Architecture Summary

- **`hosts/cyrene/zfs/sprout.nix`** (imported by `hosts/cyrene/zfs/boot.nix`):
  - Default (`cyrene.boot.useSprout = false`): `boot.lanzaboote.enable = true`, `boot.sprout.enable = false`.
  - Enabled (`cyrene.boot.useSprout = true`): disables `boot.lanzaboote`, enables `boot.sprout`, reuses Cyrene's existing `/var/lib/sbctl` PKI store (`pkiBundle = "/var/lib/sbctl"`), keeps `configurationLimit = 20`, preserves `boot.zfs.requestEncryptionCredentials = [ "rpool" ]` and `boot.zfs.forceImportRoot = true`, and exposes `cyrene.boot.sprout.extraProfiles` (for example, `extraProfiles.elysia` for signed dual-kernel Linux + Elysia boot; legacy alias `moss` retained).
- **Safe ESP coexistence**: `sprout-nixos-tool install` writes Sprout to `\EFI\sprout\sproutx64.efi` (and fallback `\EFI\BOOT\BOOTX64.EFI`), signs NixOS UKIs under `\EFI\Linux\nixos-generation-*.efi`, and never deletes foreign ESP files (including Lanzaboote's `\EFI\systemd\systemd-bootx64.efi`).

## 2. Pre-Switchover Verification (Zero Bare-Metal Risk)

Run the automated NixOS evaluation, ElyLD build audit, and ephemeral-key OVMF Secure Boot + `swtpm` boot test before touching bare metal:

```bash
# 1. Pure NixOS module evaluation (default-off + Cyrene-shaped Sprout + real Cyrene default check)
nix build --no-link .#checks.x86_64-linux.cyrene-sprout-eval

# 2. Verify sprout-nixos-tool compiles and links with Cyrene's ElyLD overlay
nix build --no-link .#checks.x86_64-linux.sprout-nixos-tool-elyld

# 3. End-to-end headless OVMF enforcing Secure Boot + swtpm boot using ephemeral test keys
#    (NEVER touches /var/lib/sbctl or host /boot)
nix run .#cyrene-sprout-ovmf-test -- \
  --sprout-efi /path/to/sprout.efi \
  --payload-efi /path/to/sprout-test-payload.efi
```

## 3. Bare-Metal Switchover Procedure (Owner-Gated)

1. **Pre-flight backup & NVRAM inventory**:
   ```bash
   sudo zfs snapshot rpool/nixos/root@pre-sprout-switchover
   efibootmgr -v | tee ~/pre-sprout-efibootmgr.txt
   sudo sbctl status
   ```
   Confirm `/var/lib/sbctl/keys/db/db.{key,pem}` exists and is backed up offline. Record Lanzaboote's existing `BootXXXX` entry (pointing to `\EFI\systemd\systemd-bootx64.efi`).
2. **Enable opt-in switchover in `hosts/cyrene/default.nix`** (or a dedicated local override):
   ```nix
   cyrene.boot = {
     useSprout = true;
     sprout = {
       efiBinaryPath = /path/to/verified/sprout.efi;
       # Optional dual-kernel Elysia profile (legacy `kind = "moss"` retained):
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
   sudo sprout-nixos-tool verify --esp /boot --pki /var/lib/sbctl
   efibootmgr -v   # confirm both Sprout and prior Lanzaboote entries exist
   ```
   Use `sudo efibootmgr --bootnext <SproutBootNum>` to test Sprout on the next reboot only. If anything fails, a power cycle automatically falls back to Lanzaboote.
4. **Promote after verifying a clean boot**:
   - Confirm `bootctl status` / `sbctl status` reports Secure Boot enforcing and ZFS `rpool` mounted cleanly.
   - Optionally promote Sprout's `BootXXXX` entry to the front of `BootOrder` while keeping Lanzaboote's `BootXXXX` entry as the second fallback entry.

## 4. Rollback Procedure

If a Sprout boot fails or needs to be reverted:

1. Select the preserved Lanzaboote (`Linux Boot Manager` / `\EFI\systemd\systemd-bootx64.efi`) entry in the UEFI firmware boot menu (or simply reboot if testing via `--bootnext`).
2. Once booted into Cyrene, set `cyrene.boot.useSprout = false;` (or revert the commit).
3. Run `nixos-rebuild switch --flake ~/code/nixos#Cyrene --sudo` to restore Lanzaboote as `system.build.installBootLoader` and re-sign generations with Lanzaboote.
4. Confirm `efibootmgr -v` and `sbctl verify`.
