"""Shared test setup for the 0.0.9 layout.

Puts the project folder (the `incus_vm_backup` package) and this tests folder on the import
path, so `python3 -m unittest discover -s tests` works from the project folder and a single
file such as `python3 tests/test_cli.py` works from anywhere. Provides a neutral test
configuration that does not depend on the values chosen in the example configurations.
"""
import atexit
import shutil
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
for path in (str(TESTS), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

SCRIPT = ROOT / 'incus_vm_backup.py'
PACKAGE = ROOT / 'incus_vm_backup'
EXAMPLES = {'vm': ROOT / 'config' / 'example-config-vm.toml',
            'container': ROOT / 'config' / 'example-config-container.toml'}


def neutral_config_text():
    """The VM example with neutral values: no [devices] entries, snapshots included, Incus defaults."""
    text = EXAMPLES['vm'].read_text(encoding='utf-8')
    for old, new in (('example-vm', 'pbs-vm'), ('include_snapshots = false', 'include_snapshots = true'),
                     ('volume_copy = "snapshot"', 'volume_copy = "stopped"'), ('compression = "none"', 'compression = ""'),
                     ('web = "config"          # proxy device: record its settings\n', '')):
        if old not in text:
            raise RuntimeError(f'example-config-vm.toml changed; update tests/support.py ({old!r})')
        text = text.replace(old, new)
    return text


_FOLDER = Path(tempfile.mkdtemp(prefix='incus-vm-backup-tests-'))
atexit.register(shutil.rmtree, _FOLDER, True)
NEUTRAL_CONFIG = _FOLDER / 'config.toml'
NEUTRAL_CONFIG.write_text(neutral_config_text(), encoding='utf-8')
