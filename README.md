# Incus VM Backup 0.0.10

A standalone Python 3.11+ utility for a single local Incus virtual machine **or container** in the `default` project. Uses the official Incus export/import CLI, including separate exports of attached custom volumes, and can also save host folders that are bind-mounted into the instance (for example a backup datastore). No third-party Python packages are required for backup, verify, plain restore, logging or Postfix; a restore that remaps pools, paths or proxy addresses needs PyYAML. Optional MQTT requires Paho MQTT 2.x. Run with a user authorized to manage Incus. The backup includes sensitive configuration and data; protect the backup storage and do not publish it.

## Requirements and tested versions

- Linux host with a single, non-clustered local Incus server. Incus 6.0.x LTS is the target. Release 0.0.10 was exercised against a real Incus 6.0.0 daemon; the Incus 6.0.5 source was checked for the flags, output and behaviours this utility relies on.
- Host folders (`[devices]` with `"data"`): run as root; GNU `tar`; `zfs` or `btrfs` commands for the snapshot method.
- Restores with `--map-pool`, `--map-path` or `--map-listen`: PyYAML (`sudo apt install python3-yaml`, installed by default on Ubuntu Server).
- Python 3.11 or newer, standard library only for backup, restore, verify, logs and mail. Automated tests ran on Python 3.11, 3.12 and 3.13.
- Optional: Paho MQTT. Legacy MQTT requires 2.x; tested with 2.0.0, 2.1.0 (the Ubuntu 26.04 package) and 2.2.0. The Home Assistant reporting worker was also checked with 1.6.1.
- Optional: a local Sendmail-compatible mail transport such as Postfix.

## Project layout

```text
incus_vm_backup.py            launcher: python3 incus_vm_backup.py ... (also: python3 -m incus_vm_backup ...)
incus_vm_backup/              the application package
    app.py                    command line, configuration, backup, verify, restore
    host_folders.py           host folder snapshots, archives, UID/GID shifting
    mqtt_reporting.py         Home Assistant MQTT reporting (also run as a worker process)
config/
    example-config-vm.toml        example: virtual machine with a large data volume
    example-config-container.toml example: container with a bind-mounted host folder
tests/                        offline test suite (python3 -B -m unittest discover -s tests)
    sandbox/                  optional real-service tests (disposable hosts only)
ha/
    success-failure-automation.yaml   Home Assistant automation (success/failure notifications)
    live-preview-card.yaml            Home Assistant dashboard card (live progress)
    automation-payload-example.json   example completion message
    live-preview-payload-example.json example live state message
```

Keep the launcher and the `incus_vm_backup/` folder together; copy the whole project folder when installing or upgrading.

## Setup

1. Extract the ZIP and enter the directory.
2. Create a private `config.toml` from the example that matches your instance: `config/example-config-vm.toml` for a virtual machine, `config/example-config-container.toml` for a container (see commands below), then edit `config.toml`. Set `vm` and `backup_directory`, and adapt `[devices]` to your instance's device names (`incus config show NAME --expanded`). The destination must already exist; **verify the external disk is mounted** (a directory existence check alone cannot establish this). Keep the backup on independent storage with sufficient space.
3. Check `incus list` and `python3 --version`. Use a single non-clustered local Incus server. Do not change VM devices or profiles, run other VM management operations, or write to attached volumes while backup or restore runs.

```bash
cp -n config/example-config-vm.toml config.toml      # or config/example-config-container.toml
chmod 600 config.toml
nano config.toml
python3 incus_vm_backup.py --config config.toml backup
```

The script still defaults to `config.toml` in the current directory. `cp -n` avoids replacing an existing local configuration. If upgrading, retain your existing private `config.toml` and compare it with the examples for new settings; existing configurations keep working unchanged. A private configuration may also live in `config/` (for example `config/config.toml`, used with `--config config/config.toml`); Git ignores it there too. The archive contains only the example; never enter real credentials into it.

Save the configuration as UTF-8 **without** a byte-order mark (BOM); TOML does not allow one, and the utility reports it explicitly. Windows (CRLF) line endings are accepted. `vm` and `backup_directory` are required.

### Git and private configuration

The root `.gitignore` ignores names beginning with `config` at any depth and every file in `config/` except the two `example-config-*.toml` files. Use private files such as `config.toml`, `config-nas.toml`, or `config-pbs.toml` with `--config PATH`. Git ignore rules do not protect files already tracked or secrets in earlier commits. If `config.toml` is already tracked, run `git rm --cached -- config.toml` from the repository root, review `git status`, then commit the removal and ignore rules; the local file is retained. If credentials have ever been committed, rotate them and review repository history. Do not force-add private configs.

The VM is stopped gracefully if running, exported, then restarted if it was running originally. An export error also triggers an attempt to restart the VM. A stopped VM stays stopped. No force-stop command is used. Incus shutdown/timeout behavior depends on the guest and server. A host crash, SIGKILL, lost Incus access or failed start can leave the VM stopped; check its status after an error. A failed backup is marked `.partial`, not automatically deleted. Checksums are calculated after the restart to minimize downtime. A lock prevents simultaneous operations using the same configured destination directory, not other Incus tools or different backup directories.

### What is saved

- Instance archive (VM or container): root disk, instance settings and, if `include_snapshots = true`, the instance's Incus snapshots.
- Attached managed custom block/filesystem volumes: separate archives, automatically discovered (`include_custom_volumes`, or per device in `[devices]`). Volumes shared with other instances, directly or through a profile, cause the backup to refuse.
- Host folders listed in `[devices]`: an uncompressed GNU tar archive per folder (`"data"`), or only their settings (`"config"`). See *Host folders* below.
- YAML configuration: instance, expanded instance, applied profiles, managed networks, storage pools, custom volume settings and project; the instance's UID/GID map for containers.
- Optional `extra_files` (for example a systemd unit, `/etc/subuid`, `/etc/subgid`), stored for reference; they are listed on restore but not restored automatically.
- JSON manifest with metadata and SHA-256 hashes of saved files. Hashes detect accidental corruption, not malicious modification. Use trusted backups only.

Devices that are neither the root disk, a managed custom volume, a managed network NIC nor a listed host folder (proxy devices, unmanaged networks, passthrough hardware, unlisted host paths) are **external**. They are rejected unless `allow_external_devices = true` or the device is listed in `[devices]` as `"config"`; either way only their settings are recorded. TPM state and arbitrary external dependencies are not independently backed up. This is not a full Incus server, cluster, network forwarding, firewall or host OS backup.

Large custom volumes may take considerable time, disk space and downtime. Exports are full backups, not incremental. `optimized_storage=true` uses native ZFS/Btrfs exports; the destination must use the matching storage driver. Set it to false for portable exports and for `dir` pools.

### Snapshots: what `include_snapshots` covers and what it costs

`include_snapshots` refers only to **Incus snapshots**: those made with `incus snapshot create`, `incus storage volume snapshot create` or an Incus `snapshots.schedule`. Snapshots made directly with `zfs snapshot` or tools such as sanoid are never included (Incus 6.0.x only counts its own `@snapshot-…` ZFS snapshots).

- `optimized_storage = true` (ZFS/btrfs): Incus sends the oldest snapshot in full and then only the changes between snapshots: roughly the volume size plus all data changed within the retention window.
- `optimized_storage = false` (portable; the only option for `dir` pools): **every snapshot is a complete copy**, so the archive needs (number of snapshots + 1) × the data size.
- Measured on Incus 6.0: 100 MB of data with 3 snapshots of 5 MB changes each gave 472 MB portable with snapshots, 126 MB portable without, and 126 MB btrfs-optimized with snapshots.
- The same amount must also fit temporarily on the Incus host while the archive is built (next section).

For regular scheduled backups, `include_snapshots = false` is usually the better choice: each backup holds the current state and the snapshot history stays on the host for quick rollback. Include snapshots only if you need older points in time after losing the host itself.

### Short downtime for large custom volumes (`volume_copy = "snapshot"`)

By default (`volume_copy = "stopped"`, as in earlier releases) custom volumes are exported while the instance is stopped, so a large volume means long downtime. With `volume_copy = "snapshot"`:

1. The instance is stopped, its root disk exported, and an Incus snapshot of each volume taken (`incus storage volume snapshot create POOL VOLUME incus-vm-backup-… --no-expiry`).
2. The instance is started again.
3. For each volume, a temporary copy of the snapshot (`VOLUME-ivbtmp-…`; on ZFS and btrfs a near-instant clone) is exported while the instance runs.
4. The temporary copy and the snapshot are always deleted afterwards, also after errors or interruptions; if that fails, the exact `incus` command is printed.

Downtime is then the time to export the root disk plus a few seconds per volume, instead of the time to export the volumes. Requirements: the volume's pool uses ZFS or btrfs, and `include_snapshots = false` (a copy has no snapshot history). Otherwise the volume is exported while stopped and the reason is printed. A restore imports the archive under the original volume name as usual. If an export of a temporary copy is interrupted, Incus may keep reading it in the background for a while (its operation cannot be cancelled); deleting the copy discards that staged export, and the space is released when Incus finishes.

### Compression (`compression`)

Incus compresses exports with its server default (`backups.compression_algorithm`, normally gzip, single-threaded). For data that is already compressed or encrypted, such as a Proxmox Backup Server datastore, this costs hours of CPU time on large volumes and saves almost nothing. Set `compression = "none"` (fastest), or a compressor installed on the Incus host such as `"zstd"` or `"zstd -T0"` (multi-threaded). The setting applies to the instance and volume exports of this utility only; the Incus server default is not changed. Uncompressed exports of block volumes contain the whole block device in portable mode, so use `optimized_storage = true` on ZFS/btrfs. File names stay `*.tar.gz` whatever the compression; Incus detects it on import. A restore with remapping reads gzip, bzip2 and xz archives itself and zstd/lz4 archives through the `zstd`/`lz4` tools.

### Host folders (bind-mounted host directories)

A disk device whose source is a host directory (for example `incus config device add CT store disk source=/mnt/example-storage/datastore path=/mnt/datastore`) is a *host folder*. Incus never exports its contents. List it in `[devices]`:

```toml
host_folder_copy = "snapshot"
extra_files = ["/etc/systemd/system/example-ct.service", "/etc/subuid", "/etc/subgid"]

[devices]
store = "data"     # save the folder contents
web = "config"     # proxy device: record its settings
```

- `"data"` saves the folder with GNU tar (numeric owners, permissions, ACLs, extended attributes, sparse files; uncompressed, since datastore chunks are usually already compressed). Requires root. The backup refuses if the folder is also attached to another instance (any project), overlaps `backup_directory`, or contains other mounts.
- `"config"` saves only the device settings; on restore the folder must already exist (`--use-existing-folders`).
- `host_folder_copy = "snapshot"` (default): the instance is stopped, the instance and volumes are exported, the folder's ZFS dataset or btrfs subvolume is snapshotted, the instance is started again, and the folder is copied **from the snapshot while the instance runs**. The temporary snapshot (`DATASET@incus-vm-backup-…` or `.incus-vm-backup-snapshots/incus-vm-backup-…` at the top of the btrfs mount) is removed afterwards, also after errors; if removal fails, the command to remove it is printed. ZFS snapshots are read from the dataset's `.zfs/snapshot` folder.
- The utility falls back to copying **while the instance is stopped** (printing why) when the folder is not on ZFS or btrfs, a btrfs folder contains nested subvolumes or the snapshot location would be inside the folder, the snapshot cannot be created, or its contents are not readable. `host_folder_copy = "stopped"` always copies while stopped. A stopped copy of a large folder means long downtime (for example about 7–8 hours for 4 TB at 150 MB/s).
- The archive needs as much space in `backup_directory` as the folder's data; no Incus server staging space is used for host folders.
- Replication tools that send all snapshots (for example syncoid with intermediate snapshots) may copy the temporary snapshot while it exists; it is removed from the source after the copy.

### Example: an unprivileged container with a host-folder datastore

For a container `example-ct` on a `dir` pool, with a datastore folder bind-mounted from the host and a proxy device `web` for its web interface:

```toml
vm = "example-ct"
backup_directory = "/mnt/backup/incus"
optimized_storage = false   # dir pool
include_snapshots = false
shutdown_timeout = 120
host_folder_copy = "snapshot"
extra_files = ["/etc/systemd/system/example-ct.service", "/etc/subuid", "/etc/subgid"]

[devices]
backup-data = "data"   # or "config" to record settings only and back the folder up elsewhere
web = "config"
```

The container's own files (including the application configuration inside it) are in the instance archive; the datastore is in `folder-0.tar`. Host-side items such as firewall rules are not saved; add their files to `extra_files` if useful. If a systemd unit normally starts and stops the container, the backup still stops and starts it directly with `incus`; the unit stays "active (exited)", which is harmless.
### Example: a VM with a large block volume on a separate pool

For a VM `example-vm` whose root disk is on one ZFS pool and whose data disk (device `data-disk`) is a custom block volume on a ZFS pool on other drives, with a proxy device `web`:

```toml
vm = "example-vm"
backup_directory = "/mnt/backup/incus"
optimized_storage = true      # ZFS: only written blocks are sent
include_snapshots = false
volume_copy = "snapshot"      # the VM runs again while the data volume is exported
compression = "none"          # or "zstd -T0"; avoids slow gzip on already-compressed data

[devices]
web = "config"
# data-disk = "config"        # alternative: record only the volume settings (data backed up elsewhere)
```

Inside a VM, file ownership on the data disk belongs to the guest; no UID/GID shifting is involved. Make sure the Incus host has room for the staged export (next section).

### Host disk space used by Incus during export

`incus export` and `incus storage volume export` first build the **complete archive on the Incus server** and only then download it to `backup_directory`. By default the server keeps it under `/var/lib/incus/backups` (on the host's own disk) unless the server setting `storage.backups_volume` points to a dedicated volume. Make sure that location can hold the largest archive (for example a large custom volume) in addition to the destination. For optimized ZFS exports, Incus 6.0 first writes each `zfs send` stream to a temporary file in that location and then adds it to the archive there, so the peak can approach **twice the used data** of the largest volume. For a multi-terabyte volume, create a volume on a large pool and point Incus at it, for example `incus storage volume create BIGPOOL incus-backups` and `incus config set storage.backups_volume BIGPOOL/incus-backups`. If space runs out, the export fails safely: the instance is restarted and the partial backup kept. When the export command ends normally, also after a failed download, the incus client deletes the staged archive; only an interrupted or killed client leaves it behind.

If an export is interrupted or killed, Incus keeps building the staged archive and keeps it until it expires (24 hours after it was created). The utility then prints a warning naming the leftover server-side backup and the command to remove it, for example:

```bash
incus query -X DELETE /1.0/storage-pools/POOL/volumes/custom/VOLUME/backups/backup0
```

It does not delete it automatically: the backup belongs to Incus and may still be in use.

### Interruptions, signals and lost consoles

Ctrl-C (SIGINT), SIGTERM and SIGHUP (for example a dropped SSH session) follow the same cleanup path: the running Incus command is stopped, a stopped VM that was originally running is started again, the partial directory is kept, and the run ends with exit code 1. If SIGHUP is already ignored (for example under `nohup`), it stays ignored. After the first SIGHUP, further SIGHUPs are ignored, because a lost terminal can deliver it more than once and a repeat must not interrupt the restart.

Killing the incus client does not cancel a stop that Incus has already begun. If the interruption arrives while the VM is shutting down, the utility waits up to `shutdown_timeout` seconds for Incus to finish stopping it and then starts it again. A second Ctrl-C or SIGTERM during that wait leaves the VM as it is; check it with `incus list`.

If the console disappears (a closed pipe such as `| tee` being killed, or a hung-up terminal), console output is discarded from then on, so cleanup and the VM restart still happen; disk logs, if enabled, continue. An interruption that arrives after the operation has completed, while notifications are still being sent, does not turn a completed backup into a failure.

Temporary host folder snapshots are removed during cleanup; if that is interrupted or fails, the exact removal command is printed. An empty `oidctokens/` folder may appear in the folder the job runs from: the `incus` client creates it (observed with Incus 6.0.0, also with `HOME` set). It is harmless, contains no data from this utility, and is ignored by Git. A SIGKILL, host crash or power loss cannot be handled and can still leave the instance stopped or a temporary snapshot (named `incus-vm-backup-…`) behind.

### Shared custom volumes

If an included custom volume is also used by another instance, the backup refuses before stopping anything, because the other instance could write during the export. This covers volumes attached directly to another instance, a same-named instance in another project, and volumes attached through a profile that another instance (in any project) uses. Incus reports a profile-attached volume as used by the profile, so the utility follows the profile to the instances using it.

## Verify

Use the actual directory printed by the backup command (timestamp is UTC):

```bash
python3 incus_vm_backup.py verify /mnt/backup/incus/pbs-vm-YYYYMMDDTHHMMSSffffffZ
```

## Restore

On a working Incus host, ensure the default project, storage pools and managed networks exist. Their original configurations are saved in YAML. Recreate missing pools and networks manually, using those files as reference; do not blindly reuse source disk paths or addresses. Existing profiles must match; missing profiles can be created with `--create-profiles`. Existing shared resources are never edited. On a fresh host, `--allow-different-resources` permits intentionally different existing pool/network/profile settings after you review the YAML; never bypass an optimized storage driver mismatch.

Set `BACKUP` to the actual completed directory:

```bash
BACKUP=/mnt/backup/incus/pbs-vm-YYYYMMDDTHHMMSSffffffZ
python3 incus_vm_backup.py --config config.toml restore "$BACKUP"
```

This is a read-only Incus preflight (it also obtains a local lock). If it succeeds:

```bash
python3 incus_vm_backup.py --config config.toml restore "$BACKUP" --apply
```

Add `--create-profiles` to both commands if needed. If the backup excluded custom volume contents, recover the volumes independently first and pass `--use-existing-volumes`; for host folders saved as settings only, pass `--use-existing-folders`. An existing instance with the target name, an included volume that already exists, or a host folder target that exists and is not empty causes restore to refuse; no deletion or overwrite is performed. A host folder already attached to another instance is never attached to the restored one. Restore order: missing profiles, custom volumes, host folder data, instance. A partial restore can leave newly created resources; inspect and resolve manually before retrying. The utility deliberately does not delete resources or roll back a partial restore. No cluster or non-default project support.

### Restoring under other names, pools, paths or addresses

| Option | Effect |
| --- | --- |
| `--name NAME` | Restore the instance as `NAME` (must not exist). Its saved MAC addresses are cleared so Incus generates new ones; a restore under the original name keeps them (DHCP reservations). |
| `--map-pool OLD=NEW` | Use pool `NEW` wherever the backup used `OLD`: root disk, custom volume imports and devices, profile devices. Volume names stay the same. |
| `--map-path OLD=NEW` | Restore host folder data to, or attach existing host folders from, `NEW` instead of `OLD` (path prefix; the longest match wins). |
| `--map-listen OLD=NEW` | Replace a proxy device's `listen` value, for example `tcp:192.0.2.10:8007=tcp:192.0.2.20:8007`. |

Each option can be repeated; an `OLD` value that matches nothing in the backup is an error. `incus import` validates device paths and pools before anything can be changed, so remapped settings are written into a temporary copy of the instance archive (in a hidden folder in `backup_directory`, removed afterwards; it needs about the size of the instance archive). This requires PyYAML and a gzip, bzip2, xz or uncompressed export (the Incus default is gzip). The original backup is never modified.

**Container ownership:** files in a host folder are owned by host IDs that belong to the container's UID/GID range. A restored container may receive a different range, for example with `security.idmap.isolated=true` or a copy next to the original. Restore therefore shifts the owners of restored host folder data from the saved range to the restored container's range (`volatile.idmap.next`), keeps set-user/group-ID bits, leaves IDs outside the saved range unchanged (with a warning) and checks the folder's owner afterwards. POSIX ACL entries for specific users or groups are not rewritten. For host folders restored as settings only, a mismatching owner is reported, not changed.

Example: a test copy next to the original, with its own pool, datastore folder and web port:

```bash
python3 incus_vm_backup.py --config config.toml restore "$BACKUP" --apply \
  --name example-ct-test --map-pool example-sys=example-sys2 \
  --map-path /mnt/example-storage/datastore=/mnt/example-storage/datastore-test \
  --map-listen tcp:192.0.2.10:8007=tcp:192.0.2.10:18007
```

The instance is left stopped by default. Review it and start manually:

```bash
incus config show pbs-vm --expanded
incus start pbs-vm
incus exec pbs-vm -- proxmox-backup-manager datastore list
```

Do not start a restored clone on the same network as its original unless its addresses and identity are changed: duplicate IP addresses, host names and application identities can conflict. A copy of a backup server attached to a copy of its datastore must not run jobs against the original's clients by accident.

## Optional logs and notifications

All optional integrations are disabled in the supplied configuration. Add `logs_path` before the first TOML table (`[postfix]` or `[mqtt]`). The script creates the directory if necessary. Each run creates a timestamped pair of private files named `<vm>-<action>-<UTC timestamp>-<PID>.log` and `.err`. Normal Python output, Incus command names and Incus stdout go to `.log`; warnings, Python errors and Incus stderr go to `.err`. A nonempty `.err` alone does not establish failure. Incus 6.0.x prints its progress display (`\r`-overwritten lines such as `Exporting the backup: 42% (95MB/s)`) even when its output is not a terminal; this is Incus behaviour, not filtered by this utility. Measured in testing: about 100 such updates per exported archive while downloading (a few KB); Incus may also print updates while it builds the archive on the server. Without `logs_path` the same output reaches the console, or the cron mail of a scheduled run. With logs enabled, uncaptured child output goes directly to its corresponding file, not the console. Captured configuration/JSON output is not duplicated in logs. Python status messages are still shown on the console. Logs are not rotated or deleted automatically.

```toml
logs_path = "/var/log/incus-vm-backup"
```

If disabled (`logs_path = ""`), the original console-only operation remains. Use a directory writable by the account running the script. Keep logs and TOML private, especially when storing credentials. An initial log directory/file creation failure aborts the operation before backup/restore starts.

### Postfix

Install and configure a local Postfix mail transport if not already available:

```bash
sudo apt install postfix
```

The script submits an email to the local Sendmail-compatible Postfix interface; it does not configure a mail relay or use SMTP credentials itself. A successful submission means the local mail system accepted the message, not that delivery to the final recipient is guaranteed. Configure Postfix's relay and sender rules separately.

```toml
[postfix]
enabled = true
send_on_successful = false
sendmail_path = "/usr/sbin/sendmail"
sender = "backup@example.com"
recipients = ["you@example.com"]
timeout = 30
```

### Legacy MQTT

On Ubuntu/Debian, install the optional Paho MQTT Python package:

```bash
sudo apt install python3-paho-mqtt
python3 -c 'from importlib.metadata import version; print(version("paho-mqtt"))'
```

Version 2.x is required. If your distro does not supply it, install `paho-mqtt>=2,<3` into a Python virtual environment and use that environment's Python to run the script. The backup works without Paho when MQTT is disabled.

```toml
[mqtt]
enabled = true
send_on_successful = false
host = "mqtt.example.com"
port = 8883
topic = "incus/vm-backup/status"
username = "backup"
password = ""
password_env = "INCUS_BACKUP_MQTT_PASSWORD"
tls = true
ca_file = ""
qos = 1
retain = false
timeout = 15
```

Set `INCUS_BACKUP_MQTT_PASSWORD` in the environment of the running process (including a scheduler or service if used). Alternatively set `password` in TOML and leave `password_env` empty; restrict config permissions with `chmod 600 config.toml`. TLS uses system trust by default; `ca_file` may point to a trusted CA certificate. Plain MQTT typically uses port 1883 and `tls=false`; use TLS for credentials over untrusted networks. QoS 1 is the default, and the script waits for publication confirmation. This legacy MQTT mode does not create Home Assistant discovery entities. It can be used alongside the separate Home Assistant template mode on a different topic. Subscribe to the configured legacy topic in your MQTT integration. Each message is JSON, for example:

```json
{"version":"0.0.6","host":"incus-host","vm":"pbs-vm","action":"backup","status":"success","timestamp":"2026-11-28T18:30:00+00:00","message":"backup completed successfully"}
```

If logs are enabled, `log` and `error_log` fields contain their local paths. Errors use `status: "error"` and include the error summary. Avoid exposing notification topics or email to untrusted recipients because summaries can contain resource names and paths. No password, raw configuration or backup archive is intentionally included.

### Home Assistant MQTT (automation and live preview)

The optional HA mode uses `incus_vm_backup/mqtt_reporting.py` from the MQTT job template, inside the application package. It provides a typed, non-retained completion JSON and independent live MQTT Discovery, without custom HA cards or integrations. Install Paho as above and configure the Home Assistant MQTT integration with the same broker. Edit the existing `[mqtt]` table in your private `config.toml` (do not create a second table):

```toml
[mqtt]
# Disable legacy JSON if using only the HA automation.
enabled = false
broker_address = "mqtt.example.com"
broker_port = 1883
mqtt_username = "backup"
mqtt_password = "YOUR_MQTT_PASSWORD"
MQTTTLS = false
MQTT_JSON_Status = true
mqtt_json_topic = "homeassistant/Incus-VM-Backup/pbs-vm/status"
SendMQTTOnSuccess = true
LiveMQTTEnabled = true
LiveMQTTDiscovery = true
LiveBackupName = "PBS VM Backup"
LiveManufacturer = "Incus VM Backup"
LiveHeartbeatSeconds = 60
LiveNotifyStart = false
LiveNotifySuccess = true
LiveNotifyFailure = true
LiveDeviceID = ""
```

Both new features are disabled by default. HA settings use the template's own broker credentials and system CA trust for TLS; legacy `host`, `password_env`, `ca_file`, `qos`, `retain` and `timeout` apply only to legacy MQTT. Use port 8883 if required by a TLS broker. Keep credentials out of Git and restrict the private config to mode 600. Completion uses the template's QoS 0, non-retained publication (best effort, no broker acknowledgement); live/discovery messages use QoS 1. HA reporter transport attempts are bounded by a five-second worker deadline per batch. If both MQTT formats are enabled, give them different topics. `SendMQTTOnSuccess=false` suppresses successful final automation messages, not live status; failures are always attempted when final reporting is enabled. Live event switches control only the optional events topic.

**Set up the automation (GUI):** in Home Assistant go to Settings → Automations & scenes → Create automation → Create new automation → three-dot menu → Edit in YAML. Paste `ha/success-failure-automation.yaml`, then match its trigger topic to `mqtt_json_topic` and its `notify.pushover` action to your Pushover integration. Save and enable it. It checks boolean `success`, integer `exit_code`, and consistent `status` (`success` or `failure`), and ignores dry runs. Successful restore preflights are silent; failed preflights carry `dry_run=true` and are intentionally ignored by the supplied automation. Legacy MQTT and Postfix still report failed preflights. Do not enable duplicate notification automations on the same topic unless desired.

**Set up the dashboard (GUI):** edit a dashboard, Add card → Manual, and paste the entire `ha/live-preview-card.yaml` content. If you change `LiveManufacturer`, match the manufacturer variable at the top of the YAML. Save the card and run the script. Home Assistant discovers the 14 sensors per operation identity automatically. Backup, applied restore and verification have separate identities so a successful verify does not overwrite a backup result. Each config file/host/VM/action derives a stable ID, or set `LiveDeviceID` to pin the backup ID (lowercase letters, digits, underscores; use distinct IDs per VM; other operations append their suffix). Use the corresponding VM config when verifying a backup; live identity is based on that config, while final report identifies the actual VM when manifest verification succeeds. Avoid simultaneous invocations for the same live identity.

The dashboard shows current phase, item, completed/total steps, runtime, heartbeat, final status, error and captured diagnostics. Backup progress counts configuration capture, shutdown/state check, root export, each included custom volume export, restoring original state and checksum/manifest commit. Restore counts profile creation, included volume imports, VM import and final checks; preflight has no percentage. Verify counts checked files. Progress is **step-based**, not byte-based: a large volume may remain at one percentage for hours. Byte/speed fields remain null because Incus provides no measured total through this adapter. Export/import component results use the template's dataset fields. Child stderr is captured in a temporary file only while HA reporting is active and replayed to the normal error log/console after each Incus command; only the latest 4000 characters are sent over MQTT. Warnings about excluded storage and accepted differences are included. Diagnostics can reveal internal names/paths or other sensitive text; limit broker ACLs and dashboard access accordingly.

Discovery definitions and `job-live/<device_id>/last_result` are retained; `job-live/<device_id>/state` and `/events` are non-retained. Heartbeat expiration marks live sensors unavailable; the card falls back to the retained result, and distinguishes an expired newer run when its run ID is known. Broker outages or HA downtime may lose non-retained messages, and a host crash cannot publish a terminal status. No retry queue or remote broker setup is provided. Example contracts are in `ha/automation-payload-example.json` and `ha/live-preview-payload-example.json`. Broker ACLs must permit publishing to the configured completion topic, `job-live/<device_id>/#` and `homeassistant/sensor/job_live_.../config` when discovery is enabled.

### Notification behavior

Postfix and legacy MQTT use independent `enabled` and `send_on_successful` settings; HA completion and live preview have their own switches described above. Enabled channels always attempt a notification on a handled operation failure, including restore-preflight failures. Setting `send_on_successful=true` also sends successful backup, applied restore and verification notifications. Successful restore preflight is deliberately silent because no restore occurred. Disabled channels send nothing. Failure of one channel does not block the other or change the backup/restore exit status; inspect the error log or console for notification warnings. No retry queue is implemented. Fatal process/host termination, invalid/unreadable TOML, and command-line parsing errors cannot reliably generate notifications. Verification can still run with no config when the default config file is absent; to enable logging and notifications for verify, pass `--config` or run from the configured directory.

## Scheduling (cron and systemd timer)

Run the job as root or as a user allowed to manage Incus (for example a member of `incus-admin`). Scheduled runs differ from an interactive shell:

- **PATH:** cron uses a short `PATH` (typically `/usr/bin:/bin`). `incus` from the Ubuntu/Debian package is in `/usr/bin`; if yours is elsewhere, set `PATH` in the crontab or service. A missing `incus` is reported as such.
- **Environment:** neither cron nor systemd inherits your login shell's variables. If you use `mqtt.password_env`, define that variable in the crontab line or in a protected `EnvironmentFile=`; otherwise MQTT reports that the variable is not set.
- **Locale and terminal:** no terminal and no locale variables are needed. Incus output is always read as UTF-8, also under a non-UTF-8 locale.
- **Standard input:** Incus commands are always started with an empty standard input, so the job never waits for input.
- **Long runs:** exports of large volumes can take many hours. Do not give the job a time limit shorter than the expected export, and do not schedule a host shutdown that could cut a running backup. If the host must shut down after the job, chain it after the job's exit (for example `... backup && systemctl poweroff`), not at a fixed time.

Example crontab entry for root (`crontab -e`), weekly at 02:30, with a configuration in a protected folder:

```cron
PATH=/usr/sbin:/usr/bin:/sbin:/bin
30 2 * * 0 cd /opt/incus-vm-backup && /usr/bin/python3 incus_vm_backup.py --config /etc/incus-vm-backup/config.toml backup >/dev/null 2>&1
```

Redirecting output avoids large cron mails (see the note on Incus progress output under *Optional logs and notifications*); set `logs_path` and notifications so failures are still reported.

Example systemd service and timer (`/etc/systemd/system/incus-vm-backup.service` and `.timer`):

```ini
[Unit]
Description=Incus VM backup
Wants=incus.service
After=incus.service

[Service]
Type=oneshot
WorkingDirectory=/opt/incus-vm-backup
ExecStart=/usr/bin/python3 /opt/incus-vm-backup/incus_vm_backup.py --config /etc/incus-vm-backup/config.toml backup
# Optional: file (mode 600) containing for example INCUS_BACKUP_MQTT_PASSWORD=...
EnvironmentFile=-/etc/incus-vm-backup/environment
TimeoutStartSec=infinity
# Allow the cleanup (VM restart, waiting for an interrupted stop) to finish when stopped.
TimeoutStopSec=600
```

```ini
[Unit]
Description=Weekly Incus VM backup

[Timer]
OnCalendar=Sun *-*-* 02:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`After=incus.service` also makes systemd stop this job before Incus during a shutdown, so its cleanup can still reach Incus. Enable with `systemctl daemon-reload && systemctl enable --now incus-vm-backup.timer`; check with `systemctl list-timers` and `journalctl -u incus-vm-backup.service`. Set `TimeoutStopSec` to at least `shutdown_timeout` plus a margin. Use either cron or the timer for a given configuration, not both: a second simultaneous run for the same `backup_directory` is refused by the lock.

## CLI reference

Global options go **before** the command. Command-specific options go after the command. All paths with spaces should be quoted.

| Command or flag | Purpose |
| --- | --- |
| `--help` / `-h` | Print global usage; use `backup --help`, `verify --help` or `restore --help` for command-specific help. |
| `--version` | Print the installed utility version and exit. |
| `--config PATH` | Read settings from PATH instead of `config.toml` in the current directory. |
| `backup` | Create a full backup according to TOML settings. |
| `verify FOLDER` | Check all recorded file sizes and SHA-256 hashes. FOLDER is a completed backup directory. No Incus connection is required. |
| `restore FOLDER` | Check backup integrity and target resource compatibility, without changing Incus. |
| `restore FOLDER --apply` | Actually import the backup after preflight. |
| `--create-profiles` | Permit missing profiles to be created from saved settings during an applied restore. Existing profiles are not edited. |
| `--allow-different-resources` | Accept intentionally different existing pool, network or profile settings. Does not permit incompatible optimized storage drivers or edit existing resources. Review differences first. |
| `--use-existing-volumes` | Acknowledge reuse of independently recovered custom volumes whose contents were excluded from this backup. Does not permit overwriting included volumes. |
| `--use-existing-folders` | Acknowledge use of existing host folders that were saved as settings only. |
| `--name NAME` | Restore under a new instance name (new MAC addresses). |
| `--map-pool OLD=NEW` | Restore into another storage pool (repeatable). |
| `--map-path OLD=NEW` | Restore or attach host folders at another path (repeatable). |
| `--map-listen OLD=NEW` | Change a proxy device listen value (repeatable). |

Exit code `0` indicates success, `1` a handled operation failure, and `2` invalid CLI arguments. Notification failures are warnings, not operation failures.

## Configuration reference

Each example in `config/` (`example-config-vm.toml`, `example-config-container.toml`) includes every supported setting, with values suited to that kind of instance. Top-level options must precede the notification tables. Only enable features you need.

| Key | Meaning |
| --- | --- |
| `vm` | Local VM or container name; must match the backup during restore (use `--name` to restore under another name). Required. |
| `backup_directory` | Existing absolute destination directory. Required. |
| `optimized_storage` | ZFS/Btrfs native format; default true. |
| `include_snapshots` | Include Incus snapshots (not zfs/sanoid snapshots); default true. See *Snapshots* for the space cost. |
| `include_custom_volumes` | Export attached managed custom volumes; default true. |
| `allow_external_devices` | Allow unbacked external devices; default false. |
| `shutdown_timeout` | Graceful stop timeout in seconds; default 300. |
| `start_after_restore` | Automatically start after restore; default false. |
| `logs_path` | Absolute log directory or empty to disable (default). |
| `host_folder_copy` | `"snapshot"` (default) or `"stopped"`: how host folders saved as `"data"` are copied. |
| `volume_copy` | `"stopped"` (default) or `"snapshot"`: how custom volumes saved with data are exported (see *Short downtime for large custom volumes*). |
| `compression` | `""` (Incus server default), `"none"`, or a compressor command on the Incus host such as `"zstd"`; passed as `--compression` to the exports. |
| `extra_files` | List of absolute host file paths saved for reference; default empty. |
| `devices.NAME` | `"data"` or `"config"` for device `NAME`: custom volumes and host folders (`"data"` saves contents), other external devices (`"config"` only). |
| `postfix.enabled` | Enable local mail, default false. |
| `postfix.send_on_successful` | Also report successful operations; default false. |
| `postfix.sendmail_path` | Absolute sendmail executable path; default `/usr/sbin/sendmail`. |
| `postfix.sender` | Sender address; default `root@localhost`. |
| `postfix.recipients` | List of email addresses; required when enabled. |
| `postfix.timeout` | Submission timeout, default 30 seconds. |
| `mqtt.enabled` | Enable publishing; default false. |
| `mqtt.send_on_successful` | Also report successful operations; default false. |
| `mqtt.host` | Broker hostname/IP; default localhost. |
| `mqtt.port` | Broker TCP port; default 1883. |
| `mqtt.topic` | Publish topic; default `incus/vm-backup/status`. |
| `mqtt.username` | Optional broker username; default empty. |
| `mqtt.password` | Optional literal password; default empty. |
| `mqtt.password_env` | Optional password environment variable name; cannot combine with literal password. |
| `mqtt.tls` | Enable certificate-verified TLS; default false. |
| `mqtt.ca_file` | Optional trusted CA file; empty uses system trust. |
| `mqtt.qos` | Delivery QoS 0, 1 or 2; default 1. |
| `mqtt.retain` | Retain latest event at broker; default false. |
| `mqtt.timeout` | Connection/publication wait timeout in seconds; default 15. |

| `mqtt.broker_address` | HA broker hostname/IP, default localhost. |
| `mqtt.broker_port` | HA broker TCP port, default 1883. |
| `mqtt.mqtt_username` | HA broker username, default empty. |
| `mqtt.mqtt_password` | HA broker password, default empty. |
| `mqtt.MQTTTLS` | HA verified TLS, default false. |
| `mqtt.MQTT_JSON_Status` | Enable HA final JSON, default false. |
| `mqtt.mqtt_json_topic` | HA completion topic, default `homeassistant/Incus-VM-Backup/pbs-vm/status`; change per VM as needed. |
| `mqtt.SendMQTTOnSuccess` | Also send successful final HA completion, default false. |
| `mqtt.LiveMQTTEnabled` | Enable independent live preview, default false. |
| `mqtt.LiveMQTTDiscovery` | Publish discovery definitions when live enabled, default true. |
| `mqtt.LiveBackupName` | Display name, empty defaults to VM name. |
| `mqtt.LiveManufacturer` | Device manufacturer/dashboard filter, default `Incus VM Backup`. |
| `mqtt.LiveHeartbeatSeconds` | Heartbeat interval (minimum 1), default 60 seconds. |
| `mqtt.LiveNotifyStart` | Publish optional start event, default false. |
| `mqtt.LiveNotifySuccess` | Publish optional successful live event, default true. |
| `mqtt.LiveNotifyFailure` | Publish optional failure live event, default true. |
| `mqtt.LiveDeviceID` | Pin backup device ID; empty derives identity. |

## Local testing before use

```bash
python3 -B incus_vm_backup.py --version
python3 -B incus_vm_backup.py --help
python3 -B incus_vm_backup.py restore --help
python3 -B -m unittest discover -s tests -v
```

Run the tests from the project folder; a single module also runs on its own, for example `python3 -B tests/test_cli.py`.

These tests simulate Incus and notification endpoints (some run the real CLI as a child process against a fake `incus` executable). They do not contact Incus, a broker or a mail system.

`tests/sandbox/` contains an optional real-service test suite (real Incus daemon, real Mosquitto broker with authentication, a sendmail stand-in). It changes the host and must only run on a disposable VM or container; see `tests/sandbox/README.md`. It is skipped by the normal test run. Neither suite replaces a real backup and restore of your own VM on a disposable host, or testing notification delivery with your own Postfix and MQTT configuration.

References:
- https://linuxcontainers.org/incus/docs/main/howto/instances_backup/
- https://linuxcontainers.org/incus/docs/main/howto/storage_backup_volume/
- https://linuxcontainers.org/incus/docs/main/backup/
- https://manpages.ubuntu.com/manpages/noble/man1/incus.import.1.html

- https://www.home-assistant.io/integrations/mqtt/
- https://www.home-assistant.io/integrations/sensor.mqtt/
- https://www.home-assistant.io/dashboards/markdown/
- https://www.postfix.org/sendmail.1.html
- https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html

## ⚠️ Disclaimer / Liability

**Use this script at your own risk.**

The author takes **no responsibility or liability** for any data loss, service disruption, misconfiguration, service outage, missed backups, credential exposure, or other damage that may occur from using this script.

Before running it in production, you **must**:

- Read the entire source code
- Understand exactly what it does (and what it does *not* do)
- Review and adapt it to your own environment
- Test it carefully in a non‑production setup

By using this script, **you accept full responsibility** for its effects.

⚠️ AI-assisted / vibe-coded experimental software. Use at your own risk.

## Disclaimer

This project is AI-assisted / vibe-coded software created as a hobby project. It has not been professionally audited and may contain bugs, unsafe behavior, data-loss issues, security problems, or incorrect assumptions.

You are responsible for reviewing the code, testing it in a safe environment, making backups, and understanding what it does before using it on real data. The author is not responsible for damage, data loss, broken systems, security issues, or other problems caused by using this software.
