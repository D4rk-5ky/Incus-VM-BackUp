#!/usr/bin/env bash
# Create a disposable real-service sandbox for incus_vm_backup.py.
#
# Creates ONLY uniquely named resources tagged with the sandbox ID:
#   - two loop-backed btrfs Incus storage pools (image files created by Incus itself),
#   - one managed Incus bridge without addresses (no NAT, DHCP or firewall rules),
#   - one profile, one custom filesystem volume with random data, one snapshot,
#   - one busybox container used as the "VM" (see README.md: KVM is often unavailable),
#   - a guide-like unprivileged container (isolated ID range, no profiles) on a dir pool, with
#     a host-folder datastore on a loop-mounted btrfs filesystem and a proxy device,
#   - a second dir pool and a second btrfs pool as remapping targets,
#   - optionally (INCUS_VM_BACKUP_SANDBOX_ZFS=1 and zfs-fuse running) a file-backed ZFS pool,
#   - one private Mosquitto broker on 127.0.0.1 with a generated password,
#   - a sendmail stand-in that stores messages in the sandbox directory.
# Generated passwords, configuration and data stay in the sandbox directory, which is
# outside the repository. Intended for disposable VMs or containers only.
set -u
set -o pipefail
# Incus create commands read YAML from a non-terminal stdin; never let them wait on ours.
exec </dev/null

die() { printf 'sandbox setup: %s\n' "$*" >&2; [ -n "${scratch:-}" ] && rm -rf -- "$scratch"; exit 1; }

[ "${INCUS_VM_BACKUP_SANDBOX_CONFIRM:-}" = "I-understand-this-host-is-disposable" ] ||
    die "refusing to run: set INCUS_VM_BACKUP_SANDBOX_CONFIRM=I-understand-this-host-is-disposable on a disposable host"
[ "$(id -u)" -eq 0 ] || die "must run as root (creates Incus pools and a broker)"
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || die "cannot locate script directory"
# Run incus from a private folder: the client may create files (oidctokens/) in its working directory.
scratch=$(mktemp -d) || die "cannot create a temporary folder"
cd -- "$scratch" || die "cannot enter $scratch"

real_incus=$(command -v incus) || die "incus not found"
for tool in mosquitto mosquitto_sub python3; do
    command -v "$tool" >/dev/null || die "$tool not found"
done
busybox=${INCUS_VM_BACKUP_SANDBOX_BUSYBOX:-/bin/busybox}
if ! { [ -x "$busybox" ] && "$busybox" true 2>/dev/null; }; then
    die "a static busybox is required (apt install busybox-static)"
fi
"$real_incus" info >/dev/null 2>&1 || die "the Incus daemon is not reachable; start it first"
"$real_incus" info | grep -q -- '- name: btrfs' || die "Incus btrfs driver unavailable"

sandbox_id="ivb$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
work="/var/tmp/incus-vm-backup-sandbox-${sandbox_id}"
mkdir -m 700 "$work" || die "cannot create $work"
cd -- "$work" || die "cannot enter $work"
rm -rf -- "$scratch"
# Traverse-only: an unprivileged container's root must reach the dir pools below; secrets stay 0700/0600.
chmod 0711 "$work"
tag="incus-vm-backup sandbox ${sandbox_id}"
data_mib=${INCUS_VM_BACKUP_SANDBOX_DATA_MIB:-256}
cleanup_on_error() { printf 'sandbox setup failed; run teardown.sh %s\n' "$work/sandbox.json" >&2; }
trap cleanup_on_error ERR

root_pool="${sandbox_id}-root"
data_pool="${sandbox_id}-data"
network="${sandbox_id}br"
profile="${sandbox_id}-prof"
volume="${sandbox_id}-vol"
vm="${sandbox_id}-vm"
ct="${sandbox_id}-ct"
dir_pool="${sandbox_id}-dir"
dir_pool2="${sandbox_id}-dir2"
data_pool2="${sandbox_id}-data2"
hostfs="$work/host folders"

# Record intent first so that teardown can find partially created resources.
write_state() {
    python3 - "$work/sandbox.json" \
        id="$sandbox_id" work="$work" tag="$tag" real_incus="$real_incus" shim_dir="$here/shim" \
        root_pool="$root_pool" data_pool="$data_pool" network="$network" profile="$profile" \
        volume="$volume" vm="$vm" mqtt_port="${mqtt_port:-0}" mqtt_user=sbx_user \
        mqtt_password_file="$work/secrets/mqtt-password" mosquitto_conf="$work/mosquitto/mosquitto.conf" \
        mosquitto_pid_file="$work/mosquitto/mosquitto.pid" sendmail="$work/bin/sendmail" \
        maildir="$work/mail" data_mib="$data_mib" ct="$ct" dir_pool="$dir_pool" dir_pool2="$dir_pool2" \
        data_pool2="$data_pool2" hostfs="$hostfs" hostfs_image="$work/hostfs.img" \
        datastore="$hostfs/backupdata/datastore" web_port="${web_port:-0}" \
        zfs_pool="${zfs_pool:-}" zfs_image="$work/zfs.img" <<'EOF'
import json, sys
state = dict(item.split('=', 1) for item in sys.argv[2:])
for key in ('mqtt_port', 'data_mib', 'web_port'):
    state[key] = int(state[key])
with open(sys.argv[1], 'w', encoding='utf-8') as handle:
    json.dump(state, handle, indent=2)
EOF
    chmod 600 "$work/sandbox.json"
}
write_state

set -e
incus=("$real_incus" --force-local --project default)
"${incus[@]}" storage create "$root_pool" btrfs size=3GiB >/dev/null
"${incus[@]}" storage set "$root_pool" description "$tag" --property
"${incus[@]}" storage create "$data_pool" btrfs size=2GiB >/dev/null
"${incus[@]}" storage set "$data_pool" description "$tag" --property
"${incus[@]}" network create "$network" ipv4.address=none ipv6.address=none >/dev/null
"${incus[@]}" network set "$network" description "$tag" --property
"${incus[@]}" profile create "$profile" >/dev/null
"${incus[@]}" profile edit "$profile" <<EOF
description: $tag
config:
  user.sandbox-id: $sandbox_id
devices:
  eth0:
    type: nic
    network: $network
    name: eth0
EOF
"${incus[@]}" storage volume create "$data_pool" "$volume" user.sandbox-id="$sandbox_id" >/dev/null
"${incus[@]}" storage volume set "$data_pool" "$volume" description "$tag" --property
"${incus[@]}" init --empty "$vm" -s "$root_pool" -p "$profile" -c user.sandbox-id="$sandbox_id" >/dev/null
"${incus[@]}" config device add "$vm" data disk pool="$data_pool" source="$volume" path=/data >/dev/null

# Busybox "guest": init handles the halt signal and can delay shutdown on request.
inittab="$work/inittab"
cat > "$inittab" <<'EOF'
::sysinit:/bin/busybox mount -t tmpfs tmpfs /tmp
::respawn:/bin/busybox sleep 3600
::shutdown:/bin/busybox sh -c '/bin/busybox sleep "$(/bin/busybox cat /etc/shutdown-delay 2>/dev/null || echo 0)"'
EOF
"${incus[@]}" file push --quiet --create-dirs "$busybox" "$vm/bin/busybox"
"${incus[@]}" file push --quiet --create-dirs "$busybox" "$vm/sbin/init"
"${incus[@]}" file push --quiet --create-dirs "$inittab" "$vm/etc/inittab"
"${incus[@]}" start "$vm" >/dev/null 2>&1
head -c "$((data_mib * 1024 * 1024))" /dev/urandom > "$work/blob"
"${incus[@]}" file push --quiet "$work/blob" "$vm/data/blob"
sha256sum "$work/blob" | cut -d' ' -f1 > "$work/blob.sha256"
rm -f "$work/blob"
"${incus[@]}" snapshot create "$vm" snap0 >/dev/null
"${incus[@]}" storage volume snapshot create "$data_pool" "$volume" vsnap0 >/dev/null

# Guide-like container: unprivileged, isolated ID range, no profiles, dir pool, host-folder datastore.
mkdir -m 711 "$work/dir-pool" "$work/dir-pool2" "$hostfs"
"${incus[@]}" storage create "$dir_pool" dir source="$work/dir-pool" >/dev/null
"${incus[@]}" storage set "$dir_pool" description "$tag" --property
"${incus[@]}" storage create "$dir_pool2" dir source="$work/dir-pool2" >/dev/null
"${incus[@]}" storage set "$dir_pool2" description "$tag" --property
"${incus[@]}" storage create "$data_pool2" btrfs size=2GiB >/dev/null
"${incus[@]}" storage set "$data_pool2" description "$tag" --property
truncate -s 1G "$work/hostfs.img"
mkfs.btrfs -q -f "$work/hostfs.img"
mount -o loop "$work/hostfs.img" "$hostfs"
btrfs subvolume create "$hostfs/backupdata" >/dev/null
mkdir "$hostfs/backupdata/datastore"
"${incus[@]}" init --empty "$ct" --no-profiles --storage "$dir_pool" --network "$network" \
    -c security.privileged=false -c security.nesting=false -c security.idmap.isolated=true \
    -c security.idmap.size=65536 -c user.sandbox-id="$sandbox_id" >/dev/null
for item in bin/busybox sbin/init; do
    "${incus[@]}" file push --quiet --create-dirs "$busybox" "$ct/$item"
done
"${incus[@]}" file push --quiet --create-dirs "$inittab" "$ct/etc/inittab"
"${incus[@]}" start "$ct" >/dev/null 2>&1
"${incus[@]}" exec "$ct" -- /bin/busybox chmod 755 /bin /sbin /etc
idmap_base=$("${incus[@]}" config get "$ct" volatile.idmap.base)
chown "$((idmap_base + 34)):$((idmap_base + 34))" "$hostfs/backupdata/datastore"
chmod 0750 "$hostfs/backupdata/datastore"
"${incus[@]}" config device add "$ct" backup-data disk source="$hostfs/backupdata/datastore" path=/mnt/datastore required=true >/dev/null
web_port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
"${incus[@]}" config device add "$ct" web proxy listen="tcp:127.0.0.1:$web_port" connect=tcp:127.0.0.1:8007 bind=host nat=false >/dev/null
"${incus[@]}" exec "$ct" --user 34 --group 34 -- /bin/busybox sh -c \
    'mkdir -p /mnt/datastore/.chunks/0a && head -c 3000000 /dev/urandom > /mnt/datastore/.chunks/0a/c1 && echo marker > /mnt/datastore/marker'
zfs_pool=""
if [ "${INCUS_VM_BACKUP_SANDBOX_ZFS:-}" = 1 ]; then
    truncate -s 512M "$work/zfs.img"
    zfs_pool="${sandbox_id}"
    zpool create "$zfs_pool" "$work/zfs.img" >/dev/null
    zfs create "$zfs_pool/store" >/dev/null
fi

# Private broker on loopback only, with a generated password (never printed).
mkdir -m 700 "$work/secrets" "$work/mosquitto" "$work/mail" "$work/bin"
# Hash in Python (Mosquitto 2 PBKDF2-SHA512 format) so the password never appears in argv.
(umask 077 && python3 - "$work/secrets/mqtt-password" "$work/mosquitto/passwd" <<'EOF'
import base64, hashlib, os, secrets, sys
password, salt = secrets.token_urlsafe(24), os.urandom(12)
digest = hashlib.pbkdf2_hmac('sha512', password.encode(), salt, 101, 64)
open(sys.argv[1], 'w').write(password + '\n')
open(sys.argv[2], 'w').write(f"sbx_user:$7$101${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}\n")
EOF
)
mqtt_port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
cat > "$work/mosquitto/mosquitto.conf" <<EOF
listener $mqtt_port 127.0.0.1
allow_anonymous false
password_file $work/mosquitto/passwd
persistence false
pid_file $work/mosquitto/mosquitto.pid
log_dest file $work/mosquitto/mosquitto.log
user root
EOF
mosquitto -c "$work/mosquitto/mosquitto.conf" -d
for _ in $(seq 50); do [ -s "$work/mosquitto/mosquitto.pid" ] && break; sleep 0.1; done
[ -s "$work/mosquitto/mosquitto.pid" ] || die "mosquitto did not start"

# Sendmail stand-in wrapper with the maildir baked in (paths may contain spaces).
printf '#!/bin/sh\nexec %q %q --maildir %q "$@"\n' "$(command -v python3)" "$here/sendmail-standin" "$work/mail" > "$work/bin/sendmail"
chmod 700 "$work/bin/sendmail"

write_state
trap - ERR
printf '%s\n' "$work/sandbox.json"
