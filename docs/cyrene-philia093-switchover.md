# Cyrene PhiLia093 Bootloader Switchover & Rollback Runbook

> **Attribution:** PhiLia093 is a fork of **Edera Sprout** (Apache-2.0).
> Upstream copyright notices and GitHub remote URLs (`tyler274/sprout`) remain
> unchanged until the repository rename lands.

Cyrene's bootloader switchover from Lanzaboote to **PhiLia093** is strictly
**opt-in** in `hosts/cyrene/zfs/sprout.nix`. Both `cyrene.boot.usePhiLia093` and
legacy `cyrene.boot.useSprout` default to **`false`**, keeping Cyrene's
bare-metal Lanzaboote configuration unchanged.

## Options

- Preferred: `cyrene.boot.usePhiLia093 = true;` with `cyrene.boot.philia093.*`
  (includes `menuTheme` and `highContrast` graphical bootmenu settings).
- Backward-compatible alias: `cyrene.boot.useSprout = true;` with
  `cyrene.boot.sprout.*`.
- Fail-closed assertion: enabling both `usePhiLia093` and `useSprout`
  simultaneously is rejected at evaluation time.

## LiveUSB Graphical Bootmenu

`modules/nixos/live-usb.nix` stages `/EFI/philia093/menu.toml` by default
(`cyrene.liveUsb.philia093MenuEnabled = true`) with:

- `philia093MenuTitle = "PhiLia093 — Elysian Realm"`
- `philia093MenuTheme = "elysia-crystalline"` (pearlescent-white `#FAF6FF`,
  sakura-pink `#F4B8D0`, champagne-gold `#E8C98A`, deep twilight plum `#181222`)
- `philia093HighContrast = false` (set `true` or theme `"elysia-high-contrast"`
  for WCAG AAA contrast)
- `philia093EacReadOnlyCmdline = true` (keeps `e` locked read-only under
  `elysian-eac`).

## Bare-Metal Switchover & Rollback

See the complete step-by-step switchover, `--bootnext` trial, and rollback
runbook in [cyrene-sprout-switchover.md](cyrene-sprout-switchover.md).
