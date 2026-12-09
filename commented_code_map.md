# Commented code map — Incus VM Backup

This is a companion to the source code, not a substitute for reading it. The utility delegates disk backup/import to Incus rather than operating directly on ZFS or Btrfs.

## Layout and launcher

| File | What and why |
| --- | --- |
| `incus_vm_backup.py` | Launcher. Puts its own folder on the import path (also under `python3 -I`/`-P`), imports `install_signal_handlers` and `main` from `incus_vm_backup.app`, installs the signal handlers and exits with `main()`. A package folder takes precedence over a module of the same name, so `import incus_vm_backup` finds the package. |
| `incus_vm_backup/__init__.py` | Package description listing the modules. |
| `incus_vm_backup/__main__.py` | Same as the launcher for `python3 -m incus_vm_backup`. |
| `config/example-config-vm.toml`, `config/example-config-container.toml` | Complete example configurations for a VM with a large custom volume and for a container with a host folder. |
| `ha/` | Home Assistant files: `success-failure-automation.yaml`, `live-preview-card.yaml`, and the example messages `automation-payload-example.json` and `live-preview-payload-example.json` (checked against real output by `tests/test_ha_mqtt.py`). |
| `tests/` | Offline tests; `tests/support.py` sets up the import path and a neutral configuration. `tests/sandbox/` holds the optional real-service tests. |

## Production functions in `incus_vm_backup/app.py`

| Function / method | What it does | Why it exists |
| --- | --- | --- |
| `ReportedError` | `RuntimeError` subclass for messages written by this program (no third-party text). | Lets notification warnings show an actionable reason (missing password variable, Paho 1.x) while still hiding foreign exception text that could contain secrets. |
| `fail(message)` | Raises `RuntimeError` with a readable message. | Centralizes safety and validation failures. |
| `emergency(message)` | Writes a warning to the safe console stderr (or the original stderr) and swallows any error. | Warnings issued during cleanup (log failure, diagnostics capture, leftover server backups, interrupted stop) must never raise and abort the VM restart. |
| `SafeConsole(stream)` | Wraps `sys.stdout`/`sys.stderr`. `write`/`flush` catch `OSError` (EPIPE, EIO) and `UnicodeEncodeError`; on the first loss `_lost()` points that file descriptor at `/dev/null` and marks the console broken; `__getattr__` delegates other attributes. A missing stream behaves as lost. | A closed pipe (`\| tee` killed) or hung-up terminal (dropped SSH session) made 0.0.5 abort inside the restart path, leaving the VM stopped. Redirecting the descriptor also keeps later child processes from failing with SIGPIPE. |
| `_interrupt(signum, _frame)` | Signal handler that raises `KeyboardInterrupt`; on SIGHUP it first sets SIGHUP to ignored. | Gives SIGTERM/SIGHUP the same cleanup path as Ctrl-C. A dropped terminal can deliver SIGHUP twice (kernel and shell); a repeat a few tens of milliseconds later aborted the restart in testing. |
| `install_signal_handlers()` | Installs `_interrupt` for SIGTERM, and for SIGHUP unless SIGHUP is already ignored. | 0.0.5 died immediately on SIGHUP (no restart); respecting `nohup` keeps an explicit caller choice. |
| `name(value)` | Validates a resource name against a restricted pattern. | Rejects ambiguous names and path-like input before using CLI arguments. |
| `run(*args, capture=False, data=None, project=True)` | Builds the local Incus command (with `--project default` unless `project=False`, needed for `incus query` and `list --all-projects`) and passes it to `execute`. | One place for the Incus scope flags. |
| `execute(command, capture=False, data=None)` | Runs any command list without a shell (Incus, and `zfs`/`btrfs`/`tar` for host folders): prints and logs it, checks exit status, optionally captures stdout or supplies stdin; otherwise gives the child `/dev/null` as stdin; decodes output as UTF-8 regardless of locale; reports a missing executable clearly; routes uncaptured output to logs; with HA active, captures/replays child stderr via a temporary file and reports its bounded tail. | Avoids shell interpolation and keeps machine-readable YAML/JSON out of ordinary logs. Incus create/edit commands read YAML from any non-terminal stdin, so an inherited open pipe hung `profile create` in 0.0.5; a non-UTF-8 locale corrupted non-ASCII names in 0.0.5. |
| `listing(*args)` | Appends `--format=json`, calls `run`, parses JSON. | Provides structured resource information without scraping tables. |
| `indexed(items)` | Maps resource names to their objects. | Simplifies resource existence and configuration comparisons. |
| `instance(vm)` / `INSTANCE_TYPES` | Looks up the instance and accepts `virtual-machine` and `container`. | Rejects missing instances and unknown types; containers are supported since 0.0.7. |
| `write_json(path, value)` | Writes formatted JSON with stable key ordering. | Produces a readable manifest. |
| `digest(path)` | Calculates SHA-256 in 8 MiB chunks. | Checks large archive integrity without loading the entire file into RAM. |
| `load_config(path)` | Reads the file as bytes, rejects a UTF-8 byte-order mark with an explicit message, parses TOML (reporting the file and parser message), checks known keys, names missing required keys (`vm`, `backup_directory`), VM name, absolute destination, booleans and timeout; calls notification validation. | Rejects malformed configuration before Incus mutations with messages a user can act on. CRLF line endings remain accepted. |
| `configure_devices(cfg)` | Validates `[devices]` (`"data"`/`"config"` per device name), `host_folder_copy` (`"snapshot"`/`"stopped"`, default snapshot), `volume_copy` (`"stopped"`/`"snapshot"`, default stopped as in earlier releases), `compression` (empty, `"none"` or a compressor command without shell characters) and `extra_files` (absolute paths); fills defaults. | Older configurations keep working; mistakes are caught before Incus is touched. |
| `configure_notifications(cfg)` | Fills optional log/mail/MQTT defaults and validates settings, including recipient syntax, legacy MQTT topic, QoS and password/TLS combinations, HA template keys and topic conflicts. | Maintains older config compatibility and catches integration misconfiguration. |
| `Tee.__init__(console, logfile)` | Stores console and log streams and initializes failure state. | Allows Python messages to be recorded while staying visible. |
| `Tee._record(value=None)` | Writes/flushes the log; catches disk log write errors and emits a warning. | A disk logging error should not interrupt cleanup/restart logic. |
| `Tee.write(value)` | Records text and writes it to the original console. | Implements the stream interface used by redirected Python output. |
| `Tee.flush()` | Flushes log and console. | Makes status/error messages available promptly. |
| `operation_logs(cfg, action)` | Context manager that optionally creates timestamped `.log` and `.err` files, redirects Python streams and exposes handles for child commands. Resets global handles in `finally`. | Separates normal and error output and avoids leaving stale log handles. |
| `send_postfix(settings, event)` | Builds an email and submits it to the local sendmail executable with a timeout. | Uses existing Postfix routing rather than implementing SMTP. Submission is not proof of final delivery. |
| `send_mqtt(settings, event)` | Loads optional Paho MQTT (raising `ReportedError` if it is missing or 1.x), sets auth (raising `ReportedError` naming the variable if `password_env` is unset), TLS, connects, waits for acceptance, publishes JSON and checks confirmation; disconnects/stops loop in cleanup. | Supports optional structured monitoring while detecting failed submissions; cron/systemd runs do not inherit a login environment. |
| `send_mqtt.on_connect(...)` | Records connection acceptance/rejection and signals the waiting thread. | Distinguishes network connection from broker authorization. |
| `notify(cfg, action, success, detail, logs=None, preflight=False)` | Builds event metadata, applies independent success/enabled filters, invokes each channel and catches delivery errors; shows the message of a `ReportedError`, only the type of any other exception. | Notification problems must not turn a successful operation into failure or prevent the other channel; foreign error text may contain secrets. |
| `lock(root)` | Requires an existing backup directory and obtains a nonblocking exclusive `flock`. | Prevents simultaneous script operations sharing one destination; does not lock other Incus clients. |
| `flags(cfg, volume=False)` | Constructs optimized/snapshot-exclusion export flags. | Shares flag handling between VM and volume exports. |
| `discover(vm, item)` | Classifies expanded devices into root pool, pools, custom volumes (with the devices using each), host folders (disk with an existing absolute host directory as source), managed networks and other external devices. | Finds backup components including devices inherited from profiles; distinguishes data that needs independent recovery. |
| `classify_devices(cfg, vm, item, found)` | Applies `[devices]`: rejects unknown names, the root disk and `"data"` for non-storage devices; gives each volume its mode (listed, else `include_custom_volumes`; conflicting choices refused); splits host folders into listed folders and unlisted (external) ones; marks listed external devices as acknowledged. | Per-device control of data versus settings only, without weakening the default refusal of unknown external devices. |
| `check_folders(cfg, vm, folders)` | Resolves each host folder, records its owner/group/mode; for `"data"`: requires root, refuses overlap with `backup_directory`, other mounts below the folder, and use by any other instance (all projects, nested paths included). | Prevents copying a folder another instance writes to, silently skipping submounts, or archiving the backup into itself. |
| `copy_folder(f, source, partial, count)` | Archives one host folder (from the live folder or a snapshot) and records the component result. | Shared by stopped and snapshot copies. |
| `flags(cfg, volume=False)` | Export flags: `--optimized-storage`, `--instance-only`/`--volume-only` without snapshots, and `--compression VALUE` when `compression` is set. | One place for export options, used for instance, volume and temporary-copy exports. |
| `VOLUME_SNAPSHOT_PREFIX` / `TEMPORARY_VOLUME_MARKER` / `SNAPSHOT_COPY_DRIVERS` | Name prefix of the run's volume snapshots, marker in temporary copy names, pool drivers with near-instant snapshots and copies (ZFS, btrfs). | Exact names make cleanup safe; other drivers fall back to stopped exports. |
| `remove_volume_temporaries(temporaries, volume_snapshots)` | Deletes each temporary volume copy (waiting up to 10 s for an interrupted copy to appear; only names with the marker), then each volume snapshot (only names with the prefix), one retry each; on failure or interruption prints the exact `incus` command (inner `command(kind, item)`). | Temporary objects in the user's pools must never be left behind silently. |
| `remove_snapshots(snapshots)` | Removes each temporary snapshot this run created (one retry when busy); on failure or interruption prints the exact removal command. | Snapshots must not be left behind silently; only exact names this run created are touched. |
| `api_reference(url)` | Splits an Incus `used_by` URL into kind (`instances`, `profiles`, ...), name and project (default `default`). | Lets shared-volume checks compare project as well as name. |
| `other_volume_users(vm, used_by, profile_data)` | Returns references to instances other than this VM (default project) that use a volume: direct instance references, and the instances behind each default-project profile reference (from the profile's own `used_by`, any project); a profile in another project counts as shared. Inner helper `other(ref)` tests one instance reference. | Incus lists a profile, not its instances, for profile-attached volumes (confirmed on Incus 6.0.x); 0.0.5 missed those and also treated a same-named instance in another project as the VM itself. |
| `server_backups_since(path, started)` | Queries `PATH?recursion=1&project=default` with `incus query` (no `--project` flag) and returns backups created since the export started (5 s tolerance), with their expiry. | Identifies the staged archive of this run without touching older ones. |
| `warn_server_backups(path, started)` | After a failed or interrupted export, reports each leftover server-side backup, its expiry and the `incus query -X DELETE` command; marks a reporting warning. Never raises. | Incus builds the full archive on the host (default `/var/lib/incus/backups`) and keeps it for 24 h if the client is killed; this is reported, not deleted (third-party behaviour, user decides). |
| `wait_until_stopped(vm, timeout)` | Polls the VM status once per second until it is stopped or the timeout passes; returns the last status. | After an interrupted `incus stop`, Incus still finishes the shutdown; waiting allows the restart instead of leaving the VM stopped. |
| `backup(cfg)` | Validates state/resources, applies `[devices]`, refuses shared volumes/folders, plans host folder snapshots, saves YAML and `extra_files`, stops a running instance, exports root/volumes, reports leftover server-side backups after a failed export, plans `volume_copy = "snapshot"` per data volume (ZFS/btrfs pool and `include_snapshots = false`, otherwise a printed reason and a stopped export), takes Incus volume snapshots while stopped (falling back to a stopped export if that fails), snapshots host folders (or copies them while stopped when a snapshot is not possible or not readable), attempts restart in `finally` (waiting up to `shutdown_timeout` first if the stop itself was interrupted), copies each snapshotted volume to a temporary volume and exports it while running (`storage volume copy POOL/VOL/SNAP POOL/TMP`, no `--volume-only`, which Incus refuses for snapshot sources), copies host folders from snapshots while running, always removes the snapshots, hashes files, writes the schema-2 manifest (instance type, folders with owners and copy method, external devices with acknowledgement, container UID/GID map, extra files) and renames the partial directory. | Makes a consistent stopped-guest export where possible, preserves running state and prevents incomplete archives being treated as completed backups. |
| `verify(folder, report_progress=True)` | Loads a schema-1 or schema-2 manifest (host folder paths must be absolute; folder archives and extra files must be listed), validates resource names and recorded paths, rejects partial directories/symlinked payloads, checks sizes and hashes. | Detects missing or accidentally corrupted backup files before import. Not an authenticity check. |
| `profile_settings(p)` | Normalizes description, config and devices for comparisons/import. | Avoids copying unrelated Incus-generated profile metadata. |
| `absolute_path(value)` / `listen_value(value)` | Validate `--map-path` sides (absolute, normalized, not `/`) and `--map-listen` sides (non-empty, no whitespace). | Rejects ambiguous mappings early. |
| `parse_maps(values, option, check)` | Turns repeated `OLD=NEW` options into a dict, rejecting malformed and duplicate entries. | Shared by all remapping options. |
| `map_path(path, path_map)` | Applies the longest matching path prefix. | Lets one mapping move a whole storage area. |
| `Remap` | Holds pool, path and listen maps; `__bool__` is true when anything is remapped; `pool(value)` maps a pool name; `device(d)` remaps one device (disk pool, host folder source, proxy listen); `devices(devices)` remaps a device table; `tree(value)` remaps every `devices`/`expanded_devices` table in an Incus backup YAML structure, snapshots included. | One definition of remapping, used for the archive, saved profiles and preflight comparisons. |
| `rewrite_instance_archive(source, target, remap)` | Streams the instance export (gzip, bzip2, xz or plain via `tarfile`; zstd or lz4 detected by magic bytes and decompressed by the system tool) into a new gzip (level 1, PAX) archive, rewriting `backup/index.yaml` and `backup/*/backup.yaml` with PyYAML (`Loader`/`Dumper` without timestamp conversion so Incus's RFC 3339 strings stay verbatim) and copying all other members with owners, modes and extended attributes. | `incus import` validates device paths and pools before anything can be changed (confirmed on Incus 6.0), so remapped values must be inside the archive; the original backup is never modified. |
| `folder_users(path, all_instances, skip=None)` | Lists instances (any project) with a host disk device on, above or below a path. | A restored instance must never share a host folder with an existing one. |
| `restore(cfg, folder, args)` | Verifies backup and resource availability/conflicts; prints preflight plan; only on `--apply` creates permitted profiles, imports custom volumes then VM, checks stopped state/profile order and optionally starts. | Avoids silent overwrite or shared resource changes. Leaves partial imports for manual inspection rather than destructive rollback. |
| `main()` | Sets restrictive umask, wraps the console streams in `SafeConsole` for the run (restored afterwards), calls `_main()`. | Console loss must not interrupt cleanup. |
| `_main()` | Parses CLI, loads TOML as needed, opens logs, locks operations, dispatches, handles expected errors, sends notifications and returns status. An interrupt while notifications are being sent after success keeps exit code 0 (with a warning); during failure notifications it keeps exit code 1 without repeating them. | Provides a common entry point and consistent status behavior; a shutdown right after a completed job must not report it as failed (0.0.5 did). |
| Module entry point | Calls `install_signal_handlers()`, exits with `main()` result. | Allows ordinary termination to follow Python cleanup where possible; cannot guarantee cleanup after SIGKILL, power loss or a host crash. |

`VERSION` is the release identifier exposed by `--version` and notification/manifest metadata. `_LOG_FILES` stores active child output streams only while logging is enabled. `_SAFE_STDERR` holds the run's `SafeConsole` stderr for `emergency()`.

`restore(cfg, folder, args)` in detail (0.0.7): verifies the backup; builds a `Remap` from `--map-pool`/`--map-path`/`--map-listen` (unknown pools, paths or listen values are errors); refuses an existing target name; checks mapped pools (existence, optimized driver), networks, saved profiles with remapped devices, external devices (acknowledged ones pass), volumes in their mapped pools, and host folders (data: root, target new or empty, parent exists; settings only: folder exists and `--use-existing-folders`; never a folder used by another instance); checks PyYAML when remapping; prints the plan and saved extra files. With `--apply`: creates missing profiles (remapped), imports volumes into mapped pools, extracts host folder data, writes a remapped copy of the instance archive if needed (removed afterwards), imports the instance under the target name into the mapped root pool, clears MAC addresses for a new name, shifts host folder ownership from the saved UID/GID map to `volatile.idmap.next` of the restored container and verifies the folder owner, then checks profile order and stopped state and optionally starts it.

## Host folder module `incus_vm_backup/host_folders.py`

| Function / class | What it does | Why it exists |
| --- | --- | --- |
| `FolderError` | Errors with messages written by this module. | Clear, safe messages. |
| `tool(name)` | Finds `zfs`, `btrfs`, `tar` in `PATH` plus `TOOL_PATH` (sbin folders). | cron's short `PATH` lacks `/usr/sbin`, where `zfs` lives. |
| `_unescape(field)` / `mounts(mountinfo)` | Parse `/proc/self/mountinfo` (octal escapes such as `\040` for spaces) into target, root, filesystem type and source. | Standard-library mount detection that handles paths with spaces. |
| `inside(path, parent)` | Path equality or containment. | Used for overlap, nesting and sharing checks. |
| `mount_for(path, table)` / `submounts(path, table)` | The mount holding a path; mounts strictly below it. | Find the filesystem to snapshot; refuse folders with nested mounts. |
| `folder_facts(path)` | Owner, group and permission bits of the folder. | Recorded for the restore ownership check. |
| `snapshot_plan(path, name, execute)` | ZFS (`zfs`/`fuse.zfs`): dataset, snapshot name and `.zfs/snapshot/NAME/...` read path. btrfs: nearest subvolume (inode 256), snapshot location at the top of the mount, refusing locations inside the folder and nested subvolumes inside it (`btrfs subvolume show`/`list -o`). Otherwise returns the reason. | Snapshot copies keep downtime short; every case that would produce an incomplete copy falls back to a stopped copy. |
| `create_snapshot(plan, execute)` / `destroy_snapshot(plan, execute)` / `removal_command(plan)` | `zfs snapshot` or read-only `btrfs subvolume snapshot`; removal only for names starting with `SNAPSHOT_PREFIX` (removes the empty snapshot folder for btrfs); the manual removal command. | Never touches snapshots it did not create. |
| `require_gnu_tar(execute)` / `TAR_OPTIONS` | Ensure GNU tar; numeric owners, ACLs, all xattrs, sparse files. | Faithful copies of owners and metadata. |
| `archive_folder(source, archive, execute)` / `extract_folder(archive, target, execute)` | `tar --create --one-file-system` of the folder contents; extraction keeping owners and permissions. | Universal folder backup/restore. |
| `parse_idmap(text)` / `instance_idmap(config)` | Parse Incus idmap JSON; the map in effect for an instance's files (current, last used, next). | Saved with the backup for ownership shifting. |
| `_translate(value, kind, old, new)` / `translate_owner(owner, old, new)` | Host ID under the old map to the host ID under the new map via the container-side ID; unchanged when outside the old map. | Ownership shifting and verification. |
| `shift_tree(root, old, new)` | Re-owns all entries (no symlink following) and restores set-user/group-ID bits cleared by `chown`; inner `fix(path, info)` handles one entry; returns changed and unmapped counts. | A restored container can get a different UID/GID range. |

## HA integration helpers in `incus_vm_backup/app.py`

| Function | What and why |
| --- | --- |
| `ha_reporter(cfg, config_path, action)` | Creates a reporter only if HA reporting is enabled, with stable host/config/VM/operation identity and preflight dry-run marker; prevents verification from replacing a backup result. |
| `report_call(method, *args, **kwargs)` | Invokes optional reporter methods and catches reporting exceptions; keeps backup cleanup independent of telemetry. |
| `progress(phase, current_item='', **counts)` | Publishes actual stage labels and measured item counts without inventing byte progress. |
| `report_warning()` | Records known safety-related warnings in the final payload without treating every stderr message as failure. |
| `finish_ha(cfg, action, success, detail, logs, reporter)` | Finalizes typed completion/live result, includes action/VM/version/log paths, suppresses successful preflight completion, logs transport warnings and closes reporter. |

`main` starts the reporter after obtaining the original backup/restore lock, holds that lock through final reporting and resets the active reporter in `finally`. `_REPORTER` and `_REPORT_WARNING` are scoped to a run. `backup` counts config, stop check, export(s), original state and manifest commit; `restore` counts actual imports/profile and final checks; `verify` counts verified files, except during restore preflight.

## Template module `incus_vm_backup/mqtt_reporting.py`

| Function/method | What and why |
| --- | --- |
| `_now()` | UTC ISO timestamp for interoperable payloads. |
| `_json(value)` | Compact strict UTF-8 JSON; rejects nonfinite values. |
| `_text(value)` | Normalizes text/diagnostic bytes; rejects unsupported types. |
| `MQTTReporter.__init__` | Reads TOML or supplied validated settings; validates broker, identity, heartbeat and switches; builds topics/state/locks without connecting. |
| `MQTTReporter._snapshot()` | Copies current state, adds stable identity, runtime, heartbeat and component counts; JSON-roundtrips for an independent copy. |
| `MQTTReporter.snapshot()` | Locks around the snapshot for thread safety. |
| `MQTTReporter.start()` | Marks running, optionally queues start event and launches daemon heartbeat worker; no live worker for preflight/disabled mode. |
| `MQTTReporter.update(**values)` | Validates measured progress values, computes item percentage and wakes worker. |
| `MQTTReporter.append_stderr(output)` | Stores latest 4000 characters for bounded diagnostic payloads. |
| `MQTTReporter.record_dataset(...)` | Records component success/failure/skipped by source/destination, replacing prior outcome for same component. |
| `MQTTReporter.finish(...)` | Validates exit code, constructs typed report, finalizes live outcome, stops heartbeat worker before separate final publication, sends optional non-retained completion; repeated calls do nothing. |
| `MQTTReporter.close()` | Signals worker to stop without claiming success. |
| `MQTTReporter._discovery()` | Generates retained discovery definitions with stable unique IDs, device grouping, JSON attributes and expiration for live sensors; retained result does not expire. |
| `MQTTReporter._live_loop()` | Sends running state and optional events, refreshes discovery, rate-limits updates and emits heartbeat independently of long Incus commands. |
| `MQTTReporter._send(messages, cancel)` | Starts isolated Python worker, sends broker credentials only over stdin, bounds transport time and kills stalled worker. |
| `run_worker_if_requested()` | Private `--mqtt-reporting-worker` invocation reads JSON from stdin as UTF-8 bytes (independent of locale), uses Paho publish.multiple with verified TLS and template QoS, exits 0/1. Not a user-facing application flag. Works with Paho 1.6.x and 2.x. |
| Module entry | Dispatches worker mode or prints module docstring; standalone worker used by main program. |

`ha/success-failure-automation.yaml` validates the typed completion fields, ignores dry runs, bounds diagnostic text, and calls Pushover. `ha/live-preview-card.yaml` filters devices by manufacturer, selects live or retained state, renders counts/phase/heartbeat/diagnostics and avoids treating known expired newer runs as old successes. The JSON examples illustrate both contracts. `python3 -B mqtt_reporting.py` prints the module documentation; the private worker command is invoked internally only.

## Utility commands

| Command / option | Purpose and safety rationale |
| --- | --- |
| `--help`, `-h` | Global or subcommand usage; exits without operating on Incus. |
| `--version` | Identifies exact running release without loading settings or Incus. |
| `--config PATH` | Selects TOML; precedes subcommand; defaults to current directory `config.toml`, created by copying one of the examples in `config/`. |
| `backup` | Full export using selected TOML settings. |
| `verify FOLDER` | Offline integrity check; optional config for logs and notifications. |
| `restore FOLDER` | Integrity and resource preflight only, with destination lock. |
| `restore FOLDER --apply` | Explicitly authorizes actual imports after preflight. |
| `--create-profiles` | Authorizes missing profile creation, never editing existing ones. |
| `--allow-different-resources` | Acknowledges configuration differences; does not change existing resources or bypass optimized driver mismatch. |
| `--use-existing-volumes` | Acknowledges independently recovered volumes excluded from archives; never overwrites included volumes. |
| `--use-existing-folders` | Acknowledges existing host folders saved as settings only. |
| `--name NAME` | Restores under a new, unused instance name; clears saved MAC addresses so Incus generates new ones. |
| `--map-pool OLD=NEW` | Uses another pool for the root disk, volume imports and pool references in devices/profiles. |
| `--map-path OLD=NEW` | Restores/attaches host folders at another path (prefix mapping). |
| `--map-listen OLD=NEW` | Replaces a proxy device listen value. |

## Configuration setup and Git rules

| Command / rule | Purpose |
| --- | --- |
| `cp -n config/example-config-vm.toml config.toml` | Creates a private runtime config (or from `example-config-container.toml`) without overwriting an existing file. |
| `chmod 600 config.toml` | Restricts local config access to the owner. |
| `nano config.toml` | Edits the private configuration rather than the public example. |
| `config*` | Git ignore pattern for private config names at any depth. |
| `!/config/`, `/config/*`, `!/config/example-config-*.toml` | Keep `config/` itself visible, ignore every file in it, then allow only the two public examples. |
| `oidctokens/` | Ignores the empty folder the `incus` client may create in its working directory. |
| `git rm --cached -- config.toml` | Removes an already tracked config from the index without deleting the working file; does not remove earlier history. |
| `git status` | Reviews staged and unstaged changes before committing. |

## Incus and notification subprocess commands

All Incus commands are prefixed by `incus --force-local --project default` so they target the intended local scope.

| Command | Role |
| --- | --- |
| `list --format=json` | Look up VM identity, expanded devices, state and existing names. |
| `storage list --format=json` | Discover storage pools, drivers and configuration. |
| `profile list --format=json` | Locate saved/applied profiles and compare destination settings. |
| `network list --format=json` | Discover managed networks and compare settings. |
| `storage volume list POOL --format=json` | Locate custom volumes, content types, instance references and collisions. |
| `config show VM` / `--expanded` | Save both explicit and inherited VM settings as YAML. |
| `project show default` | Save project settings for manual disaster recovery. |
| `profile show PROFILE` | Save individual applied profile YAML. |
| `network show NETWORK` | Save managed network YAML. |
| `storage show POOL` | Save storage pool YAML. |
| `storage volume show POOL VOLUME` | Save custom volume settings. |
| `export --help` | Detect support for the `--root-only` flag of newer Incus feature releases (exports without `dependent=true` volumes). Incus 6.0.x LTS has no such flag and never bundles custom volumes. |
| `stop VM --timeout SECONDS` | Request stopped guest before export; never adds explicit force flag. |
| `export VM ARCHIVE` | Export native VM root and instance settings; optional `--optimized-storage`, `--instance-only`, detected `--root-only`. |
| `storage volume export POOL VOLUME ARCHIVE` | Export included custom volume; optional `--optimized-storage` and `--volume-only`. |
| `start VM` | Attempt to restore original running state, or start imported VM only when configured. |
| `profile create PROFILE` / `profile edit PROFILE` | Create missing profile and apply normalized saved JSON via stdin only after explicit opt-in. |
| `storage volume import POOL ARCHIVE VOLUME` | Restore included volume prior to importing VM; refuses pre-existing name at preflight. |
| `import ARCHIVE VM --storage POOL` | Restore VM under original name in original named pool. |
| `sendmail -oi -t -f SENDER` | Submit formatted email locally; `-oi` disables dot termination, `-t` reads recipients from headers, `-f` sets envelope sender. |
| `query PATH?recursion=1&project=default` | (`incus --force-local query`, without `--project`, which `query` rejects.) Only after a failed export: list server-side backups of the instance or volume to report leftovers. |

`--optimized-storage` requests native backend format. `--instance-only` and `--volume-only` omit snapshots of the corresponding resource. `--root-only` avoids bundling custom volumes on Incus versions that expose it.

## Test functions and helpers

### `tests/test_mock.py` — `Workflow`

| Function | Purpose |
| --- | --- |
| `setUp` | Creates disposable directory and fake resources, patches Incus interfaces and redirects output. |
| `listing` | Supplies deep copies of simulated resource listings. |
| `fake_run` | Models stop/start/export/import and injected failure without contacting Incus. |
| `make` | Runs backup and returns generated directory. |
| `options` | Builds simulated restore arguments. |
| `test_roundtrip` | Checks export, verification, nonmutating preflight and applied restore. |
| `test_existing_vm` | Confirms refusal when VM already exists. |
| `test_corrupt` | Confirms corrupted archive rejection. |
| `test_failed_export_restarts_vm` | Checks restart attempt and retained partial directory. |
| `test_excluded_volume` | Ensures excluded volume reuse requires explicit acknowledgement. |

### `tests/test_notifications.py` — `Notifications`

| Function | Purpose |
| --- | --- |
| `setUp` | Creates temporary config/log environment and enables mock integrations. |
| `test_default_disabled` | Ensures integrations do not send by default. |
| `test_success_independent` | Checks independent success filters. |
| `test_failure_always_and_other_channel_continues` | Checks failures notify both enabled channels even if one fails. |
| `test_no_success_preflight` | Ensures successful preflight does not notify. |
| `test_log_split_and_child_output` | Exercises actual fake subprocess output, separation and captured stdout. |
| `test_log_disabled` | Checks no log directory is created when disabled. |
| `test_postfix_message` | Checks sendmail arguments and email content. |
| `mqtt_mock` | Builds fake Paho modules/client and simulates connection acceptance. |
| `test_mqtt_publish_and_cleanup` | Checks credentials, TLS setup, JSON, QoS/retain and cleanup. |
| `test_mqtt_unconfirmed_publish` | Ensures unconfirmed delivery fails and cleans up. |
| `test_main_exit_codes_and_logs` | Checks CLI success/failure status, logging and nonfatal notification problems. |
| `test_old_config_compatible` | Ensures older minimal TOML obtains disabled integration defaults. |

### `tests/test_cli.py` — `CLI`

| Function | Purpose |
| --- | --- |
| `cli` | Runs the real Python CLI in a subprocess with bytecode disabled. |
| `test_version` | Confirms the reported release matches the source. |
| `test_global_help` | Confirms every command and global option is visible. |
| `test_command_help` | Confirms all subcommands have meaningful descriptions and restore options explain their effects. |
| `test_invalid_invocation` | Checks missing command exits with argparse error status. |
| `test_runtime_default` | Checks that the CLI still looks for a private `config.toml` and rejects invalid settings before accessing Incus. |
| `test_gitignore` | Runs actual `git init` and `git check-ignore` in a temporary repository to verify private config patterns, the root example exception and cache rules. |
| `test_config_complete` | Compares example settings with the complete effective configuration from minimal TOML and verifies defaults are disabled. |

| `test_code_map_complete` | Parses every Python file (AST, including tests, sandbox tests and extension-less Python scripts) and every shell function, and requires each name to appear in backticks in this map. |

Each test module's `__main__` entry calls `unittest.main()` for standalone test execution. `python3 -B -m unittest discover -s tests -v` (from the project folder) runs all test modules without creating Python bytecode.

### `tests/support.py` — shared test setup

| Name | Purpose |
| --- | --- |
| `ROOT`, `TESTS`, `SCRIPT`, `PACKAGE`, `EXAMPLES` | Project, tests folder, launcher, package folder and the two example configurations; the project and tests folders are put on the import path. |
| `neutral_config_text()` | The VM example with neutral values (no `[devices]` entries, snapshots included, Incus default compression, stopped volume export), failing loudly if the example changes so the substitution no longer applies. |
| `NEUTRAL_CONFIG` | That configuration written to a temporary folder (removed at exit), used by tests that need a configuration file. | These are offline tests, not a substitute for live disaster recovery exercises.


### `tests/test_ha_mqtt.py` — `HAReporting` and `HAWorkflow`

| Function | Purpose |
| --- | --- |
| `setUp` | Loads example and enables HA reporting for isolated tests. |
| `reporter` | Creates operation-specific reporter. |
| `collect` | Captures outgoing packets without network access. |
| `test_defaults_and_legacy` | Checks HA disabled default and legacy separation. |
| `test_contract_and_short_job_terminal` | Checks typed report, retained terminal state, discovery, progress and repeated finish. |
| `test_success_switch_and_failure` | Checks independent success filtering and typed failure. |
| `test_live_independent_of_completion` | Checks live result still sent with final JSON disabled. |
| `test_preflight_and_lock_failure_do_not_overwrite_live` | Checks dry-run marker and no terminal live overwrite before start. |
| `test_transport_failure_nonfatal` | Checks delivery warning without operation failure. |
| `test_id_and_topic_validation` | Checks stable/action-specific IDs and collision rejection. |
| `test_stderr_capture_without_disk_logs` | Runs a fake Incus subprocess and checks bounded reporting capture. |
| `test_example_payloads` | Checks sample schema values and manufacturer. |
| `test_actual_backup_stages` | Runs original mocked workflow with real reporter and verifies six stages and component results. |
| `test_failed_export_reports_and_restarts` | Checks failed component and original VM restart safety. |

### `tests/test_review_fixes.py` — regression tests for the 0.0.6 review

Tests marked *guard* pass on both 0.0.5 and 0.0.6 and protect behaviour that must not regress; all others fail on 0.0.5 and pass on 0.0.6.

| Function / class | Purpose |
| --- | --- |
| `FAKE_INCUS` | Source of a stateful fake `incus` executable (state in JSON, file-locked). Its helpers `load`, `update`, `emit` and `restore_instance` read/modify state and print UTF-8 JSON. It models Incus 6.0.x behaviour confirmed on a real server: a stop finishes on the "server" after the client is killed, export stages a server-side backup removed only on success, `profile create` reads a non-terminal stdin until EOF, `query` rejects `--project`. |
| `base_state(vm)` | Minimal running VM, pool and profile. |
| `FakeIncus` | Creates the fake executable, backup folder and config in a temporary path containing spaces; `write`/`read` state, `command(*args)` builds the real CLI invocation, `wait_for_call(verb)` waits for a real (non-`--help`) call, `wait_for_status(status)` polls the fake VM. |
| `locale_available(name)` | Checks whether a locale such as `da_DK.ISO-8859-1` is installed (tests skip otherwise). |
| `InterruptionSafety.test_broken_console_pipe_still_restarts_vm` | Stdout reader goes away during export; VM must be restarted. |
| `InterruptionSafety.test_terminal_hangup_restarts_vm` | Real pseudo-terminal as controlling terminal (inner `controlling_terminal` sets it), closed (EIO) plus SIGHUP to the process group during export; VM must be restarted. |
| `InterruptionSafety.test_repeated_hangup_does_not_interrupt_cleanup` | Two SIGHUPs 20–70 ms apart during export; the VM must still be restarted. |
| `InterruptionSafety.test_nohup_ignored_hangup_is_respected` | Guard: an ignored SIGHUP stays ignored. |
| `InterruptionSafety.test_interrupted_stop_waits_for_incus_and_restarts` | SIGTERM during a slow stop; the run waits for the stop and restarts the VM. |
| `InterruptionSafety.test_interrupted_export_reports_server_side_backup` | SIGTERM during export; leftover server backup and removal command reported, VM restarted, no traceback. |
| `InterruptionSafety.test_successful_backup_makes_no_server_backup_query` | Guard: no extra Incus query on success. |
| `ChildStandardInput.test_restore_create_profiles_with_open_stdin_pipe` | Restore with `--create-profiles` while the caller's stdin is an open, empty pipe must not hang. |
| `InterruptAfterSuccess.test_sigterm_while_notifying_keeps_success` | SIGTERM while the success mail is being submitted keeps exit code 0, no `ERROR`, no failure mail. |
| `SharedVolumes` (`setUp`, `listing`, `fake_run`) | Mocked Incus listings with a profile-attached volume. |
| `SharedVolumes.test_profile_shared_with_another_instance_refused` | Profile used by another instance: refused before any stop. |
| `SharedVolumes.test_profile_shared_from_another_project_refused` | Profile used by an instance in another project: refused. |
| `SharedVolumes.test_same_name_instance_in_another_project_refused` | Same VM name in another project using the volume: refused. |
| `SharedVolumes.test_profile_used_only_by_this_vm_allowed` | Guard: a dedicated profile is not "shared". |
| `ConfigurationMessages` (`config` helper) | Writes temporary TOML bytes. |
| `ConfigurationMessages.test_byte_order_mark_is_explained` | BOM gives an explicit message. |
| `ConfigurationMessages.test_crlf_line_endings_accepted` | Guard: CRLF accepted. |
| `ConfigurationMessages.test_missing_required_setting_is_named` | Missing `vm` is named. |
| `ConfigurationMessages.test_incus_missing_from_path_is_explained` | Missing `incus` in PATH is explained. |
| `TextEncoding.test_manifest_keeps_utf8_names_under_latin1_locale` | Backup under `da_DK.ISO-8859-1` keeps "æøå" in manifest and YAML. |
| `TextEncoding.test_mqtt_worker_reads_utf8_under_latin1_locale` | MQTT worker (with a recording fake Paho, inner `multiple`) keeps UTF-8 names under that locale. |
| `NotificationMessages` (`setUp`, `warning`) | Enables legacy MQTT with `password_env` and captures the warning text. |
| `NotificationMessages.test_missing_password_environment_variable_explained` | Unset password variable named in the warning. |
| `NotificationMessages.test_paho_1x_explained` | Paho 1.x reported as needing 2.x. |
| `NotificationMessages.test_third_party_error_text_still_hidden` | Guard: foreign exception text (inner `explode` raises it) is still not echoed. |

## Real-service sandbox `tests/sandbox/`

Optional; see `tests/sandbox/README.md`. No `__init__.py`, so the normal `unittest discover` does not collect it; `test_sandbox.py` also skips unless enabled.

| File / function | What and why |
| --- | --- |
| `setup.sh` | Refuses without the confirmation variable and root; checks tools and the Incus daemon; creates uniquely named, tagged resources (two loop-backed btrfs pools, an address-less managed bridge, profile, custom volume with random data, snapshots, busybox container as the "VM"), a loopback-only Mosquitto broker with a generated password and a sendmail wrapper; stdin is `/dev/null` because Incus create commands read a non-terminal stdin; `incus` runs from a private temporary folder, then from the sandbox folder (the client may create `oidctokens/` in its working directory). `die` prints and exits; `write_state` writes `sandbox.json` (from arguments, never via shell-interpolated code) first, so teardown can find partial setups; `cleanup_on_error` tells the user to run teardown. |
| `teardown.sh` | Removes only resources whose ownership it verifies (prefix plus ID tag; pool description plus Incus's own loop image as source; broker command line containing the sandbox configuration). Runs every step, retries busy resources, waits for the broker, reports leftovers with a nonzero status, and removes the sandbox folder only when nothing was left behind. The ZFS vdev check falls back to plain `zpool status` where `-P` is unsupported (zfs-fuse). `field` reads `sandbox.json`; `report` counts problems; `retry` retries a removal with back-off. |
| `run-sandbox.sh` | One-command runner: setup, tests with the chosen interpreter run from the sandbox folder, `teardown` always (EXIT trap). Teardown also runs `incus` from a private temporary folder. |
| `shim/incus` | Execs the real `incus` unchanged except `list --format=json`, where sandbox-prefixed containers are reported as `virtual-machine` (no KVM). |
| `sendmail-standin` | Accepts `-oi -t -f SENDER`, parses and validates the message with the `email` package and stores it with its envelope in the sandbox mail folder. |
| `load_state()` | Reads the sandbox state file. |
| `Sandbox.setUpClass` | Loads state, password and data checksum; writes a mode-600 Mosquitto client options file so the password never appears on a command line. |
| `Sandbox.mosquitto_sub` | Starts a real subscriber using that options file. |
| `Sandbox.incus` / `status` / `wait_status` | Real Incus calls (stdin `/dev/null`) and VM state polling. |
| `Sandbox.run_dir` / `config` / `env` | Per-test folder and TOML with spaces in all paths; environment with the shim first in PATH. |
| `Sandbox.cli` / `reap` / `run_cli` | Start the CLI under test (`INCUS_VM_BACKUP_SANDBOX_TARGET` selects another copy), always reap it and close its pipes; run to completion with hidden-error and secret checks. |
| `Sandbox.assert_clean` | No `Traceback`, `Exception ignored`, `--- Logging error ---` or broker password in output, logs, mail or MQTT capture. |
| `Sandbox.backups` / `wait_for_line` (inner `reader`) | List backup folders; wait for a CLI output line from a background reader thread. |
| `Sandbox.server_backups` / `delete_server_backups` | List and remove real Incus server-side backups left by interruption tests. |
| `Sandbox.guest_blob_sha` / `set_shutdown_delay` / `ensure_running` | Data checksum inside the guest, slow-shutdown control, baseline restore. |
| `Sandbox.subscribe` / `messages` | Capture all broker traffic with topic and retained flag; parse it. |
| `Sandbox.make_quick_backup` | Small backup used by verify-based notification tests. |
| `Sandbox.test_01_backup_verify_restore_roundtrip` … `test_12_long_run_heartbeat_resources` | See the coverage table in `tests/sandbox/README.md`. `test_12` writes a probe script whose `sample()` reads RSS, threads, descriptors and child processes from `/proc`. Each of `test_02_shared_volume_through_profile_refused`, `test_03_sigterm_during_stop_restarts_vm`, `test_04_sigterm_during_export_reports_server_backup`, `test_05_terminal_hangup_restarts_vm`, `test_06_broken_stdout_pipe_restarts_vm`, `test_07_latin1_locale_keeps_utf8_names`, `test_08_cron_like_run_with_all_notifications`, `test_09_cron_without_password_variable_explains`, `test_10_outside_failures_broker_down_and_silent`, `test_11_concurrent_backups_same_destination` restores the sandbox baseline. |

### `tests/test_folders.py` — 0.0.7 feature tests

Feature tests for functionality new in 0.0.7 (they do not apply to 0.0.6). Tests that change file owners need root and are skipped otherwise.

| Function / class | Purpose |
| --- | --- |
| `HostFolderHelpers.test_mountinfo_parsing_with_escaped_spaces` | Mount table parsing, longest match, submounts. |
| `HostFolderHelpers.test_inside` | Path containment edge cases. |
| `HostFolderHelpers.test_idmap_selection_and_translation` | Map selection and ID translation, unmapped IDs unchanged. |
| `HostFolderHelpers.test_shift_tree_keeps_setgid_and_counts_unmapped` | Real ownership shift: symlinks, set-group-ID bit kept, host-owned entries untouched (root). |
| `HostFolderHelpers.test_destroy_refuses_foreign_snapshot` | Only own snapshot names can be removed. |
| `HostFolderHelpers.test_tool_found_outside_short_path` | Tools found outside a short `PATH`. |
| `HostFolderHelpers.test_plain_filesystem_has_no_snapshot_plan` | Non-ZFS/btrfs folders fall back with a reason. |
| `HostFolderHelpers.test_zfs_plan_reads_from_snapshot_directory` | ZFS snapshot name, read path and removal command. |
| `DeviceChoices` (`setUp`, `listing`, `fake_run`) | Mocked container with a host folder and a proxy device. |
| `DeviceChoices.test_container_with_listed_devices_backs_up_settings` | Container accepted; settings-only folder and acknowledged proxy in the schema-2 manifest. |
| `DeviceChoices.test_unlisted_external_devices_still_refused` | Previous refusal unchanged for unlisted devices. |
| `DeviceChoices.test_unknown_device_name_refused` / `test_data_for_proxy_refused` | Typos and impossible choices refused. |
| `DeviceChoices.test_folder_data_requires_root` / `test_folder_overlapping_backup_directory_refused` / `test_folder_with_submount_refused` / `test_folder_shared_with_another_instance_refused` | Folder safety checks before anything stops. |
| `DeviceChoices.test_config_validation` | Invalid `[devices]`, `host_folder_copy`, `extra_files`. |
| `Remapping.test_parse_maps_and_paths` / `test_remap_tree` | Mapping syntax, longest prefix, device and snapshot remapping, networks untouched. |
| `Remapping.test_rewrite_archive_keeps_everything_else` | Archive rewrite keeps timestamps verbatim, strings quoted, other members' data, owners, modes and xattrs (needs PyYAML). |
| `FolderBackupAndRestore` (`make`, `cli`) | Real CLI and GNU tar against the fake `incus`, folder owned by a container ID (root). |
| `FolderBackupAndRestore.test_backup_and_restore_copy_under_new_name_and_path` | Stopped-copy backup, verify, refusal while the original uses the folder, restore copy with `--name`/`--map-path`, ownership shifted, data identical, original untouched, MAC cleared only for the copy, remapped archive imported. |
| `FolderBackupAndRestore.test_restore_refuses_non_empty_target_and_unused_map` | No writes into non-empty folders; unused `--map-path` reported. |
| `FolderBackupAndRestore.test_old_schema_1_backup_still_verifies` | Backups from older releases still verify and restore. |

Sandbox additions in 0.0.7: `Sandbox.ct_status`; `test_13_guide_layout_container_host_folder_roundtrip` (unprivileged isolated-map container on a `dir` pool, btrfs host-folder datastore, proxy; snapshot copy after restart; restore copy with `--name`, `--map-pool`, `--map-path`, `--map-listen`; shifted owners; the copy starts and its `backup` user (34) reads and writes; new MAC); `test_14_zfs_host_folder_snapshot` (with `INCUS_VM_BACKUP_SANDBOX_ZFS=1`: ZFS snapshot created and removed; on zfs-fuse, which has no `.zfs` folder, the stopped-copy fallback); `test_15_vm_volume_restore_copy_into_other_pool` (VM with a custom volume restored as a copy with the volume in another pool). `setup.sh` also creates the guide-like container, two `dir` pools, a second btrfs pool, a loop-mounted btrfs filesystem for host folders and optionally a zfs-fuse pool; `teardown.sh` unmounts only its own image and destroys only its own ZFS pool.

### `tests/test_volume_copy.py` — 0.0.8 feature tests

| Function / class | Purpose |
| --- | --- |
| `volume_state(driver)` | Fake VM with a block custom volume on a pool of the given driver. |
| `VolumeSnapshotCopy` (`run_backup`, `position`) | Runs the real CLI against the fake `incus`; finds call positions. |
| `VolumeSnapshotCopy.test_snapshot_then_export_after_restart` | Order stop, snapshot, start, copy, export; `--no-expiry`; `--compression none` on both exports; snapshot and copy removed; manifest method. |
| `VolumeSnapshotCopy.test_falls_back_with_include_snapshots_or_dir_pool` | Printed reason and export while stopped. |
| `VolumeSnapshotCopy.test_default_keeps_stopped_export` | Guard: default behaviour as in earlier releases, no compression flag. |
| `VolumeSnapshotCopy.test_interrupted_copy_export_cleans_up_and_restarts` | SIGTERM during the copy's export: VM running, copy and snapshot removed. |
| `VolumeSnapshotCopy.test_config_validation` | Invalid `volume_copy`/`compression` refused; compressor with arguments passed through. |
| `CompressedArchiveRewrite.test_zstd_instance_archive_can_be_remapped` | A zstd instance archive is rewritten for remapping (needs PyYAML and zstd). |

Sandbox additions in 0.0.8: `Sandbox.leftover_temporaries` (temporary copies and the run's volume snapshots in the data pool); `test_16_volume_snapshot_copy_with_zstd_and_restore` (real Incus: snapshot before the restart, export after it, zstd archives, remapped restore copy reads zstd, data identical); `test_17_interrupted_volume_copy_export_cleans_up` (SIGTERM during the copy's export: VM running, nothing temporary left, waits for Incus's non-cancellable operation to finish). The fake `incus` gained `storage volume snapshot create/delete`, `storage volume copy` and `storage volume delete`.
