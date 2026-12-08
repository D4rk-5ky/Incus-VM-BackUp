#!/usr/bin/env bash
# Remove ONLY what setup.sh created, after verifying ownership of each resource.
# Every step runs even if an earlier one fails; busy resources are retried; anything
# left behind is reported and makes the exit status nonzero.
# Usage: teardown.sh /var/tmp/incus-vm-backup-sandbox-<id>/sandbox.json
set -u
set -o pipefail
# Incus create commands read YAML from a non-terminal stdin; never let them wait on ours.
exec </dev/null

state=${1:-}
if [ -z "$state" ] || [ ! -f "$state" ]; then
    printf 'usage: %s SANDBOX_JSON\n' "$0" >&2
    exit 2
fi
[ "$(id -u)" -eq 0 ] || { printf 'teardown must run as root\n' >&2; exit 2; }
state=$(realpath -- "$state")
# Run incus from a private folder: the client may create files (oidctokens/) in its working directory.
scratch=$(mktemp -d) || exit 2
trap 'cd / && rm -rf -- "$scratch"' EXIT
cd -- "$scratch" || exit 2

field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$state" "$1"; }
sandbox_id=$(field id) || exit 2
work=$(field work)
tag=$(field tag)
real_incus=$(field real_incus)
case "$sandbox_id" in ivb[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;; *)
    printf 'refusing: unexpected sandbox id\n' >&2; exit 2 ;;
esac
[ "$work" = "/var/tmp/incus-vm-backup-sandbox-${sandbox_id}" ] || { printf 'refusing: unexpected work directory\n' >&2; exit 2; }

incus=("$real_incus" --force-local --project default)
problems=0
report() { printf 'teardown: %s\n' "$*" >&2; problems=$((problems + 1)); }

retry() {
    # Retry a removal while Incus reports the resource busy.
    local attempt
    for attempt in 1 2 3 4 5 6; do
        "$@" >/dev/null 2>&1 && return 0
        sleep "$attempt"
    done
    return 1
}

# Instances: name carries the sandbox prefix AND config carries the sandbox ID.
mapfile -t instances < <("${incus[@]}" list --format=json 2>/dev/null | python3 -c '
import json, sys
prefix = sys.argv[1] + "-"
for item in json.load(sys.stdin):
    if item["name"].startswith(prefix):
        print(item["name"], item.get("config", {}).get("user.sandbox-id", ""))' "$sandbox_id")
for line in "${instances[@]}"; do
    name=${line%% *}; owner=${line#* }
    if [ "$owner" != "$sandbox_id" ]; then
        report "instance $name has the sandbox prefix but not the sandbox ID; left untouched"
        continue
    fi
    retry "${incus[@]}" delete --force "$name" || report "could not delete instance $name"
done

# Profiles before pools/networks (profiles reference both).
for profile in $("${incus[@]}" profile list --format=csv 2>/dev/null | cut -d, -f1 | grep "^${sandbox_id}-" || true); do
    owner=$("${incus[@]}" profile get "$profile" user.sandbox-id 2>/dev/null || true)
    if [ "$owner" != "$sandbox_id" ]; then
        report "profile $profile not owned by this sandbox; left untouched"
        continue
    fi
    retry "${incus[@]}" profile delete "$profile" || report "could not delete profile $profile"
done

# Pools: owned only if the description matches AND the source is Incus's own loop image for it
# (btrfs) or a folder inside this sandbox's work directory (dir).
for pool in "$(field root_pool)" "$(field data_pool)" "$(field data_pool2)" "$(field dir_pool)" "$(field dir_pool2)"; do
    "${incus[@]}" storage show "$pool" >/dev/null 2>&1 || continue
    description=$("${incus[@]}" storage get "$pool" description --property 2>/dev/null || true)
    source=$("${incus[@]}" storage get "$pool" source 2>/dev/null || true)
    case "$source" in "/var/lib/incus/disks/${pool}.img"|"$work"/*) owned_source=1 ;; *) owned_source=0 ;; esac
    if [ "$description" != "$tag" ] || [ "$owned_source" != 1 ]; then
        report "pool $pool ownership could not be verified (description/source); left untouched"
        continue
    fi
    for volume in $("${incus[@]}" storage volume list "$pool" --format=csv -c tn 2>/dev/null | awk -F, '$1=="custom"{print $2}'); do
        case "$volume" in */*) continue ;; esac
        retry "${incus[@]}" storage volume delete "$pool" "$volume" || report "could not delete volume $pool/$volume"
    done
    retry "${incus[@]}" storage delete "$pool" || report "could not delete pool $pool"
done

network=$(field network)
if "${incus[@]}" network show "$network" >/dev/null 2>&1; then
    if [ "$("${incus[@]}" network get "$network" description --property 2>/dev/null)" = "$tag" ]; then
        retry "${incus[@]}" network delete "$network" || report "could not delete network $network"
    else
        report "network $network not owned by this sandbox; left untouched"
    fi
fi

# Host-folder filesystem: unmount only if it is mounted from this sandbox's own image file.
hostfs=$(field hostfs)
hostfs_image=$(field hostfs_image)
if mountpoint -q "$hostfs" 2>/dev/null; then
    loopdev=$(findmnt -n -o SOURCE --target "$hostfs")
    backing=$(losetup -n -O BACK-FILE "$loopdev" 2>/dev/null | sed 's/ *$//')
    if [ "$backing" = "$hostfs_image" ]; then
        retry umount "$hostfs" || report "could not unmount $hostfs"
        losetup -d "$loopdev" 2>/dev/null || true
    else
        report "$hostfs is mounted from something else; left untouched"
    fi
fi

# ZFS pool (optional): destroy only if its only vdev is this sandbox's image file.
zfs_pool=$(field zfs_pool)
if [ -n "$zfs_pool" ] && zpool list "$zfs_pool" >/dev/null 2>&1; then
    # zfs-fuse has no -P; it (and OpenZFS) prints file vdevs with their full path anyway.
    if { zpool status -P "$zfs_pool" 2>/dev/null || zpool status "$zfs_pool" 2>/dev/null; } | grep -qF -- "$(field zfs_image)"; then
        retry zpool destroy "$zfs_pool" || report "could not destroy zfs pool $zfs_pool"
    else
        report "zfs pool $zfs_pool not backed by the sandbox image; left untouched"
    fi
fi

# Broker: only the process started with this sandbox's own configuration file.
pid_file=$(field mosquitto_pid_file)
conf=$(field mosquitto_conf)
if [ -s "$pid_file" ]; then
    pid=$(cat "$pid_file")
    if [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qF -- "$conf"; then
        kill -TERM "$pid" 2>/dev/null || true
        for _ in $(seq 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
        if kill -0 "$pid" 2>/dev/null; then
            kill -KILL "$pid" 2>/dev/null || true
            sleep 0.5
            kill -0 "$pid" 2>/dev/null && report "mosquitto $pid still running"
        fi
    fi
fi

# Verify nothing with the sandbox prefix remains before removing the directory.
leftover=$("${incus[@]}" list --format=csv -c n 2>/dev/null | grep -c "^${sandbox_id}-" || true)
[ "$leftover" = 0 ] || report "$leftover instance(s) with the sandbox prefix remain"
"${incus[@]}" storage list --format=csv 2>/dev/null | grep -q "^${sandbox_id}-" && report "sandbox storage pool(s) remain"
"${incus[@]}" network list --format=csv 2>/dev/null | grep -q "^${sandbox_id}br," && report "sandbox network remains"

# Keep the folder if anything was left behind: remaining resources may depend on files in it.
if [ "$problems" -eq 0 ] && [ -f "$work/sandbox.json" ] && [ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$work/sandbox.json")" = "$sandbox_id" ]; then
    rm -rf --one-file-system -- "$work" || report "could not remove $work"
fi

if [ "$problems" -ne 0 ]; then
    printf 'teardown finished with %s problem(s)\n' "$problems" >&2
    exit 1
fi
printf 'teardown complete: %s\n' "$sandbox_id"
