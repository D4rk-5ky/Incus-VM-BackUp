# Versioning and change history

Current version: **0.0.10**. Each created release increments by 0.0.1; 0.0.99 rolls over to 0.1.0. Keep release names, script version, README and TOML header synchronized. See `PROJECT_RULES.md` for the complete release workflow.

## 0.0.10 — 2026-12-09

Project layout: Home Assistant files moved into `ha/`; behaviour unchanged.

- Moved `success-failure-automation.yaml`, `live-preview-card.yaml`, `automation-payload-example.json` and `live-preview-payload-example.json` into `ha/`. Their contents are unchanged, except the example completion message now shows the current version (it still said 0.0.6 since 0.0.7).
- README (project layout and Home Assistant setup), code map, project rules, `tests/test_ha_mqtt.py` (example messages read from `ha/`) and `tests/test_cli.py` (ignore rules for `ha/`) updated.

## 0.0.9 — 2026-12-08

Project layout reorganized as requested; behaviour unchanged.

- Modules moved into the `incus_vm_backup/` package: `app.py` (formerly the contents of `incus_vm_backup.py`), `host_folders.py`, `mqtt_reporting.py`, plus `__init__.py` and `__main__.py` (`python3 -m incus_vm_backup`).
- `incus_vm_backup.py` is now a small launcher; commands, options, exit codes and the default `config.toml` are unchanged. The launcher also works under `python3 -I`/`-P` (safe path), which previously failed to import the MQTT module.
- `config-example.toml` replaced by two complete examples in `config/`: `example-config-vm.toml` (VM with a large custom block volume, `volume_copy = "snapshot"`, `compression = "none"`, proxy listed as `"config"`) and `example-config-container.toml` (container on a `dir` pool with a host-folder datastore saved as `"data"`, proxy `"config"`). Both list every option; example names (`example-vm`, `example-ct`) replace the previous `pbs-vm` in the examples.
- Tests moved to `tests/` (run `python3 -B -m unittest discover -s tests`); new `tests/support.py` sets up the import path and a neutral test configuration; `test_cli.py` checks both examples and the new ignore rules.
- `.gitignore`: real configurations inside `config/` are ignored, the two examples allowed; `oidctokens/` ignored.
- Observation documented: the `incus` client (Incus 6.0.0) can create an empty `oidctokens/` folder in its working directory. The sandbox runner now runs its tests from the sandbox folder.
- README (project layout, setup from the examples, test command), code map, project rules and sandbox README updated.

## 0.0.8 — 2026-12-08

Short downtime for large custom volumes, and a compression setting.

Added:

- `volume_copy = "snapshot"`: while the instance is stopped, an Incus snapshot of each custom volume saved with data is taken (`--no-expiry`); after the restart a temporary copy of the snapshot is exported. The copy and snapshot are always deleted (exact names; commands printed if that fails). Used for ZFS/btrfs pools with `include_snapshots = false`; otherwise the volume is exported while stopped and the reason printed. Default `"stopped"` keeps the earlier behaviour. The manifest records the method per volume.
- `compression`: passed as `--compression` to instance and volume exports (`"none"`, or a compressor installed on the Incus host such as `"zstd"`/`"zstd -T0"`); empty (default) keeps the Incus server default.
- Restores with remapping also read zstd and lz4 instance archives (through the `zstd`/`lz4` tools).

Documentation: README sections on short downtime for large volumes, compression, an example for a VM with a large block volume, and the ZFS staging peak (up to about twice the used data, from the Incus 6.0.5 source) with `storage.backups_volume`; configuration reference; `config-example.toml`; code map.

Tests: new `test_volume_copy.py`; fake `incus` gained volume snapshot/copy/delete. Sandbox tests 16–17 on real Incus (btrfs): volume snapshot-then-export with zstd and a remapped restore of the result; interruption during the temporary copy's export. Findings used in the design, confirmed on real Incus 6.0: `incus storage volume copy` refuses `--volume-only` for a snapshot source; volume backup operations cannot be cancelled; deleting the temporary copy during an interrupted export discards Incus's staged archive, and Incus removes its own temporary snapshot when the operation ends.

No change for existing configurations unless the new settings are used.

## 0.0.7 — 2026-12-08

Containers, host folders and restore remapping, requested for an unprivileged container whose datastore is a bind-mounted host folder, and for a VM with a large custom volume.

Added:

- Containers are supported as well as VMs (`instance_type` recorded in the manifest).
- `[devices]` table: per device `"data"` (save contents) or `"config"` (record settings only). Applies to custom volumes (overrides `include_custom_volumes` per device) and host folders; `"config"` also acknowledges other external devices such as proxy devices without `allow_external_devices`.
- Host folders (disk devices with a host directory as source): GNU tar archive with numeric owners, ACLs, xattrs and sparse files (new module `host_folders.py`). Requires root. Refused when the folder is used by another instance (any project), overlaps `backup_directory` or contains other mounts.
- `host_folder_copy = "snapshot"` (default): ZFS or btrfs snapshot while the instance is stopped, copy after restart, snapshot always removed (exact names only). Falls back to a stopped copy, with the reason printed, when a snapshot is impossible or unreadable. `"stopped"` always copies while stopped.
- `extra_files`: host files saved for reference (listed on restore, not restored).
- Restore options `--name`, `--map-pool`, `--map-path`, `--map-listen`, `--use-existing-folders`. Because `incus import` validates devices first (confirmed on Incus 6.0), remapped settings are written into a temporary copy of the instance archive (PyYAML required for remapping only). A restore under a new name clears saved MAC addresses.
- Ownership of restored host folder data is shifted from the saved container UID/GID map to the restored container's `volatile.idmap.next` and verified.
- Manifest schema 2 (folders, acknowledged external devices, UID/GID map, extra files, instance type); schema-1 backups still verify and restore.

Changed:

- `run()` delegates to the new `execute()`, which also runs `zfs`, `btrfs` and `tar` with the same logging, stdin and encoding rules; tools in `/usr/sbin` are found under cron's short `PATH`.
- Restore never writes into a non-empty host folder and never attaches a folder already used by another instance.
- Messages and progress labels say "instance" where they apply to VMs and containers. No existing configuration key changed meaning; existing configurations work unchanged (new keys have defaults).

Documentation: README sections on what `include_snapshots` covers (Incus snapshots only, not zfs/sanoid) and its space cost with measured numbers, host folders, an example for a container with a host-folder datastore, restore remapping and ownership shifting; configuration and CLI references; `config-example.toml` documents `host_folder_copy`, `extra_files` and `[devices]`; code map and project rules updated.

Tests: new `test_folders.py` (feature tests, some need root/PyYAML); the shared fake `incus` in `test_review_fixes.py` gained `list --all-projects`, archive import and `config unset`; `test_cli.py` checks the new restore options. Sandbox: tests 13–15 (guide-like container with btrfs host folder and remapped restore copy, ZFS snapshot path, VM volume restored into another pool), new sandbox resources with ownership-verified teardown, optional zfs-fuse pool, the shim only relabels the sandbox "VM".

## 0.0.6 — 2026-12-08

Full code review, real-service sandbox audit and compliance pass. Every bug below was reproduced before it was fixed (with a child process against a fake `incus`, and on a real Incus 6.0 daemon and Mosquitto broker where possible); each has a regression test that fails on 0.0.5 and passes on 0.0.6.

Bug fixes (`incus_vm_backup.py`):

- Shared custom volumes: a volume attached through a profile that another instance also uses was not detected, because Incus lists the profile (not its instances) in `used_by`. A same-named instance in another project using the volume was treated as the VM itself. Both are now refused before the VM is stopped, like directly shared volumes (`api_reference`, `other_volume_users`).
- A closed stdout/stderr pipe or a hung-up terminal during a backup aborted the cleanup with `BrokenPipeError`/EIO, leaving the VM stopped. The console is now wrapped (`SafeConsole`); after a loss, output is discarded and the descriptor points to `/dev/null`.
- SIGHUP (for example a dropped SSH session) killed the process at once, leaving the VM stopped. SIGHUP now follows the SIGTERM/Ctrl-C cleanup path (`install_signal_handlers`); an ignored SIGHUP (`nohup`) stays ignored, and repeated SIGHUPs after the first are ignored so they cannot interrupt the restart (found during final verification under load).
- An interruption during `incus stop` killed only the client; Incus finished the shutdown afterwards and the VM stayed stopped. The cleanup now waits up to `shutdown_timeout` for the stop to complete and starts the VM (`wait_until_stopped`).
- An interrupted export left Incus's staged archive on the host disk (default `/var/lib/incus/backups`) for 24 hours without notice. It is now reported with its expiry and the removal command; it is not deleted automatically (`server_backups_since`, `warn_server_backups`; `run(..., project=False)` because `incus query` rejects `--project`).
- `restore --apply --create-profiles` hung when the caller's stdin was an open pipe, because `incus profile create` reads YAML from a non-terminal stdin. Incus commands now get `/dev/null` as stdin unless data is supplied.
- Under a non-UTF-8 locale (for example `da_DK.ISO-8859-1`), Incus JSON/YAML was decoded with the locale codec: non-ASCII descriptions were saved garbled in the manifest and YAML, and a later restore saw false profile differences. Output is now always decoded as UTF-8.
- An interrupt while notifications were being sent after a completed backup (for example a shutdown right after the job) changed the result to exit code 1, printed `ERROR` and sent an additional failure notification. A completed operation now stays successful (warning only); failure notifications are not repeated.
- A configuration starting with a UTF-8 byte-order mark failed with an unhelpful parser message; missing `vm`/`backup_directory` gave `ERROR: 'vm'`; a missing `incus` executable (short cron `PATH`) gave a bare `[Errno 2]`. These now produce explicit messages. Accepted configurations are unchanged (CRLF still accepted, BOM still rejected).
- Legacy MQTT warnings showed only `RuntimeError`/`AttributeError`, hiding the reason. Messages written by the program (`ReportedError`) are now shown, for example an unset `mqtt.password_env` variable (typical under cron/systemd) or Paho 1.x installed; foreign exception text is still hidden.

Bug fix (`mqtt_reporting.py`):

- The private MQTT worker decoded its UTF-8 request with the locale codec, garbling non-ASCII names in Home Assistant under a non-UTF-8 locale. It now reads stdin as UTF-8 bytes.

Tests:

- New `test_review_fixes.py` (22 tests; guard tests marked in the code map). `test_cli.py`: `.gitignore` checks extended; new `test_code_map_complete` requires every Python function/class and shell function to be documented in `commented_code_map.md`.
- New optional real-service sandbox in `tests/sandbox/` (`setup.sh`, `teardown.sh`, `run-sandbox.sh`, `shim/incus`, `sendmail-standin`, `test_sandbox.py`, `README.md`): real Incus daemon, real Mosquitto with authentication, sendmail stand-in; 12 end-to-end tests. Not collected by the normal test run.

Documentation and configuration:

- README: requirements and tested versions; host disk space used by Incus's server-side export staging and leftover handling; interruption/signal behaviour; shared-volume refusal; scheduling with cron and systemd service/timer examples (PATH, environment, long runs, shutdown after the job); Incus progress output in logs and cron mail (third-party behaviour, measured, not filtered); BOM/CRLF note; sandbox testing. Corrected the statement that Incus progress goes to stderr (it goes to stdout).
- Privacy: replaced a size detail of a specific disk in `config-example.toml`, a reference to a specific existing automation in `success-failure-automation.yaml`, and a non-reserved example domain in the README with generic text/`example.com`. No credentials or personal data were found.
- `.gitignore`: also ignores environment/key files, logs, locks, PID files, partial backups, archives, virtual environments, IDE folders and report files.
- `commented_code_map.md`: all new and changed functions, tests and sandbox scripts. `PROJECT_RULES.md`: sandbox and code map rules.
- Version 0.0.6 in the script, README, example configuration and example payload. No configuration keys, manifest schema (still 1) or dependencies changed.

## 0.0.5

This entry was missing from the 0.0.5 release (which still said "Current version: 0.0.4"). It was added in 0.0.6 from the contents of the 0.0.5 archive; the 0.0.4 archive was not available, so exact differences could not be verified and none are invented here.

- Files present in 0.0.5 that the 0.0.4 entry does not mention: `mqtt_reporting.py`, `success-failure-automation.yaml`, `live-preview-card.yaml`, `automation-payload-example.json`, `live-preview-payload-example.json`, `test_ha_mqtt.py`.
- `incus_vm_backup.py` 0.0.5 contains the Home Assistant reporting helpers (`ha_reporter`, `report_call`, `progress`, `report_warning`, `finish_ha`) and the HA settings in `[mqtt]` (`broker_address` … `LiveDeviceID`), described in the README and code map of that release, and `PROJECT_RULES.md` 0.0.5 contains an "HA reporting baseline".

## 0.0.4

- Renamed distributed `config.toml` to `config-example.toml`, updated its version/header, and preserved all setting values and keys. The default runtime filename remains `config.toml`.
- Added `.gitignore` to ignore `config*` at any depth except the root example; also ignores Python bytecode and common Python caches.
- `incus_vm_backup.py`: bumped version and expanded `--config` help to point to the example. No operational logic changed.
- Updated all three test modules to read the distributed example rather than a real private configuration; added Git ignore and runtime-default regression tests in `test_cli.py`.
- Updated README setup, Git tracking caveats, configuration reference, code map and permanent project rules. No backup schema or dependency changes.

## 0.0.3

- `incus_vm_backup.py`: incremented `VERSION`; expanded global parser description and command-specific help, added descriptions for both folder arguments and all restore flags. No backup, restore, checksum, logging, notification, locking or resource handling logic changed.
- `config.toml`: synchronized version and documented every existing setting; configuration keys, types and values unchanged.
- `README.md`: synchronized version, added complete command/flag and settings references, clarified exit codes and local testing, included both supplied disclaimer sections. Removed historical release commentary and historical validation claims.
- `commented_code_map.md`: expanded to individual production functions, class methods, callback, entry point, CLI commands, Incus commands and test helpers/cases.
- `VERSIONING.md`: reconstructed the prior two release entries from their preserved source files and archives; added this release's change record.
- `PROJECT_RULES.md`: new persistent development/release policy and safety baseline.
- `test_cli.py`: added offline CLI regression checks for version, global and command help, restore flag descriptions, invalid invocation, and config example completeness.
- `test_mock.py` and `test_notifications.py`: preserved unchanged.
- Manifest schema remains 1. No backup format migration or new dependency.

## 0.0.2

- Added optional `logs_path`, separate per-operation `.log` and `.err` files, Python output forwarding (`Tee`), and subprocess stream routing in `run`. Captured configuration/JSON remains separate from logs.
- Added `configure_notifications` and validation/defaults for the optional Postfix/MQTT tables; older TOML remains usable.
- Added `send_postfix` for local Sendmail submission; `send_mqtt` for optional Paho MQTT 2.x with username/password or environment password, certificate-verified TLS, QoS/retain and publication confirmation; `notify` for independent per-channel enable/success filtering and nonfatal delivery errors.
- Updated `main` to report operation status, use logging context, notify on handled failure or configured success, and attribute verify notifications to the manifest VM. Successful preflight remains silent.
- Added imports supporting sockets, TLS, threading, email and stream redirection; updated version and example settings.
- Added `test_notifications.py` (11 offline tests), retained the original five workflow tests, expanded README and added initial versioning/code map files.
- Backup/restore implementation and manifest schema 1 retained.

## 0.0.1

- Initial `incus_vm_backup.py`: CLI `backup`, `verify`, `restore`, version/config options and explicit restore flags; native Incus export/import for local default-project VMs; validated TOML; resource discovery; YAML configuration export; optional snapshots/custom-volume exports and ZFS/Btrfs optimized exports.
- Added graceful guest shutdown and attempted restart, partial directory handling, SHA-256 manifest schema 1, lock, external device policy, restore preflight and no-overwrite protection, optional creation of missing profiles and opt-in existing resource/volume handling.
- Added `config.toml`, README and five mocked workflow tests in `test_mock.py`.

Earlier entries are reconstructed from the actual 0.0.1 and 0.0.2 project snapshots, not from a pre-existing detailed changelog.

## 0.0.5

- Added template-based `mqtt_reporting.py`, HA completion and live-discovery options without removing legacy MQTT or Postfix. Validates the new settings and rejects conflicting legacy/HA completion topics.
- Added `ha_reporter`, `report_call`, `progress`, `report_warning`, and `finish_ha` to isolate HA delivery from Incus exit status; stable per-VM/config/action device identity, separate preflight behavior, and final reporting under the existing backup/restore lock.
- `run` now optionally captures/replays child stderr via a temporary file for bounded HA diagnostics; normal stdout and no-HA execution remain unchanged.
- `backup`, `restore`, and `verify` report actual completed stages/files, component outcomes and selected warnings; no fabricated byte progress. Existing Incus commands, refusal rules, restart and manifest logic retained. `verify` gains internal `report_progress` argument so restore preflight does not reset counters.
- Adapted template constructor to accept validated settings and fixed terminal delivery race by stopping the heartbeat worker before an independent final live/result publish; no live result if lock never acquired. Preserved typed completion format and template transport.
- Added HA automation, Markdown dashboard, two example JSON payloads, and `test_ha_mqtt.py`. Updated all configuration and usage docs, code map, and project rules; original tests retained.
- Offline tests, syntax/CLI checks and ZIP comparison; live Incus, MQTT, and HA runtime testing still required.
