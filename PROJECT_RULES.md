# Incus VM Backup — development and release rules

Apply these rules to every future change, including documentation-only releases.

- First inspect and understand the whole project before changing code.
- Preserve all original necessary files unless the user explicitly asks to remove something.
- Reuse existing functions/modules where possible instead of duplicating code.
- Keep safety behavior intact unless the user explicitly asks to change it.
- Every created version must increment by 0.0.1. Roll over 0.0.99 → 0.1.0, not 0.0.100 (use base-100 version components).
- Keep the script's version, `--version`, configuration header, README and release archive name synchronized.
- Update `README.md` for the current app behavior only: usage, commands, flags, configuration, limitations and the supplied disclaimers. Do not put old version history there.
- Update `commented_code_map.md` to explain each function, method and command, including what it does and why.
- Update `VERSIONING.md` with every created version and all code changes. Preserve earlier entries.
- Keep `config/example-config-vm.toml` and `config/example-config-container.toml` updated with all available options and free of private credentials. Distribute only these examples; the runtime default remains `config.toml`. Keep `.gitignore` rules ignoring `config*` and every file in `config/` except the two examples. Do not include private config files in releases.
- Layout: launcher `incus_vm_backup.py`, modules in the `incus_vm_backup/` package, examples in `config/`, Home Assistant files in `ha/`, tests in `tests/` (run with `python3 -B -m unittest discover -s tests`), real-service tests in `tests/sandbox/`.
- Describe every flag and command using `--help`. Expose the version using `--version`.
- Preserve both user-supplied disclaimer sections in the README; adapt project names and links only as needed. Do not invent repository links.
- Package the full project into a clean versioned ZIP, including all required original files and all new project files.
- Exclude `__pycache__`, `.pyc`, `.pyo`, build caches and temporary files.
- Verify the final ZIP manifest against the original project, checking for omitted files and unexpected additions.
- Run compile/basic CLI checks and available automated tests where possible.
- Report clearly what changed, what was verified and what could not be fully tested.
- Keep `commented_code_map.md` complete for every Python function/class and shell function, tests and sandbox included (`test_code_map_complete` checks this).
- Optional real-service tests live in `tests/sandbox/` without `__init__.py`, skip themselves unless explicitly enabled, create only uniquely named resources and tear down only what they can prove they created. Run them only on disposable hosts.
- For every confirmed bug, add a regression test that fails on the previous release and passes on the new one; label tests that pass on both as guard tests.

## Existing safety baseline

Never silently overwrite/delete existing instances, volumes or host folders (restore only writes into new or empty folders), change existing shared resource settings, remove backups, or automatically roll back partial imports by deleting resources. Remove only the temporary snapshots a run created itself, by exact name. Restore defaults to preflight only. Keep independent notification controls and prevent delivery failures from changing an otherwise successful operation result. These are existing behaviors to preserve, not a guarantee against all failure modes.

## HA reporting baseline

Keep the template-compatible typed completion JSON and independent live preview/discovery. Keep automation/card YAML and example payloads synchronized with configuration. Do not fabricate byte progress, overwrite a running job’s live result after lock refusal, or let notification delivery failure change operation success. Preserve legacy MQTT and Postfix compatibility.
