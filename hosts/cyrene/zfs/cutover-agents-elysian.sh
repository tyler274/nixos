#!/usr/bin/env bash
# Idempotent one-time cutover helper for renaming agents/coda -> agents/elysian
# and provisioning the declarative agents/elysian/* dataset hierarchy.
#
# Safety:
# - Defaults to --dry-run (prints exact commands, changes nothing).
# - Requires explicit --apply AND root privileges to modify live ZFS state.
# - Never destroys snapshots, datasets, or the legacy key file.

set -euo pipefail

APPLY=0
if [ "${1:-}" = "--apply" ]; then
  APPLY=1
elif [ "${1:-}" != "" ] && [ "${1:-}" != "--dry-run" ]; then
  echo "usage: $0 [--dry-run|--apply]" >&2
  exit 2
fi

OLD_ROOT="agents/coda"
NEW_ROOT="agents/elysian"
OLD_KEY="/etc/zfs/keys/agents-coda.key"
NEW_KEY="/etc/zfs/keys/agents-elysian.key"
MOUNT_ROOT="/agents/elysian"

run() {
  if [ "$APPLY" -eq 1 ]; then
    echo "+ $*"
    "$@"
  else
    echo "[dry-run] $*"
  fi
}

if [ "$APPLY" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then
  echo "error: --apply requires root privileges" >&2
  exit 1
fi

echo "=== agents/coda -> agents/elysian cutover (apply=$APPLY) ==="

# 1. Copy encryption key without removing the fallback key.
if [ ! -e "$NEW_KEY" ]; then
  if [ -r "$OLD_KEY" ]; then
    run install -d -m 0700 /etc/zfs/keys
    run install -m 0400 -o root -g root "$OLD_KEY" "$NEW_KEY"
  else
    echo "warning: legacy key $OLD_KEY not readable; ensure $NEW_KEY exists before reboot" >&2
  fi
else
  echo "ok: $NEW_KEY already present"
fi

# 2. Rename encrypted root dataset (stop container@mole-agent first if active).
if zfs list -H "$OLD_ROOT" >/dev/null 2>&1 && ! zfs list -H "$NEW_ROOT" >/dev/null 2>&1; then
  run zfs unmount "$OLD_ROOT/src" || true
  run zfs unmount "$OLD_ROOT/build" || true
  run zfs unmount "$OLD_ROOT/ci" || true
  run zfs unmount "$OLD_ROOT/host" || true
  run zfs rename "$OLD_ROOT" "$NEW_ROOT"
  run zfs set "keylocation=file://$NEW_KEY" "$NEW_ROOT"
  for d in src build ci host; do
    if zfs list -H "$NEW_ROOT/$d" >/dev/null 2>&1; then
      run zfs set "mountpoint=$MOUNT_ROOT/$d" "$NEW_ROOT/$d"
    fi
  done
elif zfs list -H "$NEW_ROOT" >/dev/null 2>&1; then
  echo "ok: $NEW_ROOT already exists"
else
  echo "warning: neither $OLD_ROOT nor $NEW_ROOT found (pool not imported?)" >&2
fi

# 3. Create new declarative child datasets if absent.
for d in base workers cache vms audit; do
  if ! zfs list -H "$NEW_ROOT/$d" >/dev/null 2>&1; then
    run zfs create -o "mountpoint=$MOUNT_ROOT/$d" "$NEW_ROOT/$d"
  else
    echo "ok: $NEW_ROOT/$d already exists"
  fi
done

# 4. Apply safe defaults (worker quotas, cache compression, audit ownership).
run zfs set quota=32G refquota=16G "$NEW_ROOT/workers"
run chmod 0700 "$MOUNT_ROOT/audit" || true
run chown root:root "$MOUNT_ROOT/audit" || true

echo "=== cutover plan complete (legacy key kept at $OLD_KEY for rollback safety) ==="
