# Real-service sandbox tests

Optional end-to-end tests that run `incus_vm_backup.py` against **real services**: a real Incus daemon, a real Mosquitto broker with password authentication, and a sendmail stand-in. They change the host (Incus pools, a bridge, a profile, instances, a broker process), so run them **only on a disposable VM or container**, as root.

This folder deliberately has no `__init__.py`: `python3 -B -m unittest discover -s tests` in the project folder (the normal offline suite) does not collect it, and `test_sandbox.py` skips itself unless `INCUS_VM_BACKUP_SANDBOX=1` and a sandbox state file are set.

## Run

```bash
sudo apt install incus mosquitto mosquitto-clients busybox-static btrfs-progs python3-yaml zstd   # Debian/Ubuntu
# Start the Incus daemon (systemd does this on a normal host).
sudo INCUS_VM_BACKUP_SANDBOX_CONFIRM=I-understand-this-host-is-disposable \
    tests/sandbox/run-sandbox.sh [/path/to/python]
```

The optional Python argument selects the interpreter, for example a virtual environment with a specific Paho MQTT version. `run-sandbox.sh` runs `setup.sh`, the tests, and always `teardown.sh`. Setup and teardown run `incus` from a private temporary folder and the tests run from the sandbox folder, so files the `incus` client may create in its working directory (an empty `oidctokens/`) never land in the project.

Environment variables:

| Variable | Purpose |
| --- | --- |
| `INCUS_VM_BACKUP_SANDBOX_CONFIRM` | Must be `I-understand-this-host-is-disposable`, or setup refuses. |
| `INCUS_VM_BACKUP_SANDBOX_DATA_MIB` | Size of the random test file in the custom volume (default 256 MiB; large enough to interrupt an export). |
| `INCUS_VM_BACKUP_SANDBOX_LONG_SECONDS` | Duration of the long-run resource test (default 120 s at a 1 s heartbeat, about two hours of the default 60 s heartbeat). |
| `INCUS_VM_BACKUP_SANDBOX_TARGET` | Run the tests against another copy of `incus_vm_backup.py`, for example an older release, to show which tests fail there. |
| `INCUS_VM_BACKUP_SANDBOX_BUSYBOX` | Path of a static busybox (default `/bin/busybox`). |
| `INCUS_VM_BACKUP_SANDBOX_ZFS` | `1` creates a file-backed ZFS pool (needs `zpool`/`zfs`, for example zfs-fuse running) for test 14. |

## What gets created

`setup.sh` creates only resources named with a random ID `ivbXXXXXXXX`, each tagged with that ID (description or `user.sandbox-id`):

- two loop-backed btrfs storage pools (`ID-root`, `ID-data`); Incus creates their image files under `/var/lib/incus/disks/`;
- a managed bridge `IDbr` **without** IPv4/IPv6 addresses, so no NAT, DHCP or firewall rules are added;
- a profile `ID-prof` (NIC on that bridge), a custom filesystem volume `ID-vol` with a random file, an instance snapshot and a volume snapshot;
- an instance `ID-vm`: a busybox container whose init honours a configurable shutdown delay;
- an instance `ID-ct` laid out like a typical self-hosted backup server: unprivileged, isolated UID/GID range, no profiles, on a `dir` pool `ID-dir`, with a host-folder datastore owned by the container's UID/GID 34 on a loop-mounted btrfs filesystem (`host folders` in the sandbox folder) and a proxy device;
- remapping targets: a second `dir` pool `ID-dir2` and a second btrfs pool `ID-data2`;
- optionally a ZFS pool named `ID` on an image file in the sandbox folder;
- a Mosquitto broker on `127.0.0.1` (random free port, anonymous access off, generated password hashed in Python so it never appears on a command line);
- a sendmail wrapper that stores messages in the sandbox folder.

Everything else (state file, generated password, broker files, mail, test runs and backups, the `dir` pools and the btrfs image) lives in `/var/tmp/incus-vm-backup-sandbox-ID/`, outside the repository. That folder is traverse-only (0711) because an unprivileged container must reach its `dir` pool below it; the secrets folder and state file inside are 0700/0600.

`teardown.sh` removes only what it can prove belongs to the sandbox: instances with the prefix **and** the ID in `user.sandbox-id`; profiles with the ID; pools whose description matches **and** whose source is Incus's own image file for that pool or a folder inside the sandbox folder; the bridge with the matching description; the host-folder filesystem only if it is mounted from the sandbox's own image; the ZFS pool only if its vdev is the sandbox's image; the broker only if its command line contains the sandbox's own configuration file. It runs every step even if one fails, retries busy resources, waits for the broker to exit, and reports anything left behind with a nonzero status. The sandbox folder is removed only when nothing was left behind, because remaining resources may depend on files in it.

## What is covered

| Test | Real behaviour exercised |
| --- | --- |
| `test_01` | Optimized btrfs backup with snapshots and a custom volume, independent SHA-256 of every file, `verify`, restore refusal while the VM exists, preflight, `--apply`, byte-for-byte comparison of the restored volume data, restored snapshots. |
| `test_02` | A volume shared through a profile with another instance: real Incus lists only the profile in `used_by`; the backup must refuse before changing anything. |
| `test_03` | SIGTERM while Incus is shutting the guest down (slow shutdown): the stop continues on the server; the VM must be running afterwards. |
| `test_04` | SIGTERM during a volume export: the real leftover server-side backup must be reported with its removal command; the VM restarted. |
| `test_05` | SSH-style hangup: SIGHUP to the process group and a dead terminal (EIO on output) during an export. |
| `test_06` | Standard output pipe closed during an export (for example `| tee` killed). |
| `test_07` | Danish ISO-8859-1 locale: non-ASCII profile descriptions must be saved unchanged. |
| `test_08` | Cron-like run: empty environment, `/usr/bin:/bin` plus the shim, no terminal, stdin closed, no locale, paths with spaces (folder, configuration, logs, backup target and, when run from such a virtual environment, the interpreter); legacy MQTT with `password_env`, HA completion, live preview with discovery, start/finish events and retained result, mail; secrets absent from console, logs, mail and MQTT payloads. |
| `test_09` | Cron without the MQTT password variable: clear warning, operation still succeeds. |
| `test_10` | Outside failures: broker port closed, and a broker that accepts TCP but never answers; bounded time, nonfatal warnings. |
| `test_11` | Two backups at once for the same destination: the second is refused by the lock; the first completes. |
| `test_13` | The guide-like container: backup with `[devices]` (`"data"` host folder, `"config"` proxy) and `extra_files` from a cron-like `PATH`; btrfs snapshot copy after the restart; restore of a copy with `--name`, `--map-pool`, `--map-path`, `--map-listen`; owners shifted to the copy's UID/GID range; same data; original untouched; the copy starts and UID/GID 34 reads and writes the datastore; new MAC address. |
| `test_14` | With `INCUS_VM_BACKUP_SANDBOX_ZFS=1`: a ZFS snapshot is created while the container is stopped and always removed. zfs-fuse has no `.zfs` folder, so there the stopped-copy fallback is exercised; on kernel ZFS the copy is read from the snapshot. |
| `test_15` | VM with a custom volume: restore a copy under a new name with the volume in another pool; data identical. |
| `test_16` | VM data volume with `volume_copy = "snapshot"` and `compression = "zstd"`: snapshot before the restart, export after it, zstd archives, nothing temporary left; restore of a copy into another pool reads the zstd archive; data identical. Needs `zstd` on the host. |
| `test_17` | SIGTERM during the export of the temporary copy: VM running, temporary copy and snapshot removed, partial backup kept. |
| `test_12` | Long run: heartbeats for `INCUS_VM_BACKUP_SANDBOX_LONG_SECONDS` against the real broker; memory, threads, file descriptors and child processes must not grow. |

Every CLI run is checked for hidden tracebacks (`Traceback`, `Exception ignored`, `--- Logging error ---`) and for the broker password, whatever its exit status. Tests restore the sandbox to its baseline (VM running, data intact) and remove server-side backups they caused.

Tests 02–07 and 09 reproduce defects of 0.0.5 and fail when `INCUS_VM_BACKUP_SANDBOX_TARGET` points to that release; 01, 08 and 10–12 pass on both releases and are coverage/guard tests. Tests 13–15 cover features added in 0.0.7, tests 16–17 features added in 0.0.8.

## Limits

- **No real virtual machine.** Hosts without KVM (`/dev/kvm`) cannot run Incus VMs, so the "VM" is a container. `shim/incus` passes every command unchanged to the real `incus` client, except that `incus list --format=json` reports instances with the sandbox prefix as `virtual-machine`. Not exercised: QEMU guest shutdown via the guest agent/ACPI, VM block root disks and `root.img` exports, custom **block** volumes, TPM and other VM-only devices.
- **Kernel ZFS is not exercised** where only zfs-fuse is available: reading a ZFS snapshot through `.zfs/snapshot` then runs only on kernel ZFS; the btrfs test covers the snapshot-copy flow.
- **Mail is a stand-in.** The sendmail wrapper checks the arguments and message like an MTA would and stores the message; Postfix itself (queueing, relaying, delivery) is not exercised.
- **Incus version.** The sandbox uses the Incus version of the host's distribution (Ubuntu 24.04: 6.0.0). Behaviour specific to other 6.0.x point releases is checked against source, not executed.
- **Hours-long runs are compressed.** The long-run test uses a 1 s heartbeat; it does not run a multi-hour export.
- Interruption tests depend on timing; on a very fast host, increase `INCUS_VM_BACKUP_SANDBOX_DATA_MIB`.
