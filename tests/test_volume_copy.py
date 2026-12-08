"""Tests for 0.0.8: snapshot-then-export of Incus custom volumes and the compression setting.

Feature tests (0.0.6/0.0.7 did not have these settings). The real CLI runs as a child process
against the fake incus from test_review_fixes.py; see tests/sandbox/ for real Incus.
"""
import io
import json
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

import support
from incus_vm_backup import app
from test_review_fixes import FakeIncus, base_state

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False


def volume_state(driver='btrfs'):
    state = base_state()
    state['pools'].append({'name': 'data', 'driver': driver, 'config': {}})
    state['volumes'] = {'data': [{'name': 'store', 'type': 'custom', 'content_type': 'block', 'used_by': ['/1.0/instances/test-vm']}]}
    state['instances']['test-vm']['expanded_devices']['disk'] = {'type': 'disk', 'pool': 'data', 'source': 'store'}
    return state


class VolumeSnapshotCopy(unittest.TestCase):
    def run_backup(self, state, extra):
        fake = FakeIncus(self, state, extra_config=extra)
        result = subprocess.run(fake.command('backup'), env=fake.env, capture_output=True, text=True, cwd=fake.root, timeout=60)
        self.assertNotIn('Traceback', result.stderr)
        return fake, result

    @staticmethod
    def position(calls, predicate):
        return next(i for i, c in enumerate(calls) if predicate(c))

    def test_snapshot_then_export_after_restart(self):
        fake, result = self.run_backup(volume_state(), 'include_snapshots = false\nvolume_copy = "snapshot"\ncompression = "none"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls, state = fake.read()['calls'], fake.read()
        stop = self.position(calls, lambda c: c[:1] == ['stop'])
        snap = self.position(calls, lambda c: c[:4] == ['storage', 'volume', 'snapshot', 'create'])
        start = self.position(calls, lambda c: c[:1] == ['start'])
        copy = self.position(calls, lambda c: c[:3] == ['storage', 'volume', 'copy'])
        export = self.position(calls, lambda c: c[:3] == ['storage', 'volume', 'export'])
        self.assertLess(stop, snap); self.assertLess(snap, start); self.assertLess(start, copy); self.assertLess(copy, export)
        self.assertIn('--no-expiry', calls[snap])
        temporary = calls[export][4]
        self.assertIn('-ivbtmp-', temporary)
        self.assertEqual(calls[copy][3], f'data/store/{calls[snap][6]}')
        self.assertEqual(calls[export][-2:], ['--compression', 'none'])
        instance_export = next(c for c in calls if c[:1] == ['export'] and c[1] != '--help')
        self.assertEqual(instance_export[-2:], ['--compression', 'none'])
        self.assertEqual(state['volume_snapshots'], [])  # Removed.
        self.assertEqual([v['name'] for v in state['volumes']['data']], ['store'])  # Temporary copy removed.
        backup = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        m = json.loads((backup / 'manifest.json').read_text())
        self.assertEqual((m['volumes'][0]['method'], m['volumes'][0]['name']), ('snapshot', 'store'))

    def test_falls_back_with_include_snapshots_or_dir_pool(self):
        for state, extra, reason in ((volume_state(), 'volume_copy = "snapshot"\n', 'include_snapshots = true'),
                                     (volume_state('dir'), 'include_snapshots = false\nvolume_copy = "snapshot"\n', 'pool driver (dir)')):
            with self.subTest(reason=reason):
                fake, result = self.run_backup(state, extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(reason, result.stdout)
                calls = fake.read()['calls']
                self.assertFalse(any(c[:3] == ['storage', 'volume', 'copy'] for c in calls))
                self.assertLess(self.position(calls, lambda c: c[:3] == ['storage', 'volume', 'export']),
                                self.position(calls, lambda c: c[:1] == ['start']))

    def test_default_keeps_stopped_export(self):
        # Guard: without volume_copy the behaviour of earlier releases is unchanged.
        fake, result = self.run_backup(volume_state(), 'include_snapshots = false\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = fake.read()['calls']
        self.assertFalse(any(c[:4] == ['storage', 'volume', 'snapshot', 'create'] for c in calls))
        self.assertFalse(any('--compression' in c for c in calls))

    def test_interrupted_copy_export_cleans_up_and_restarts(self):
        state = volume_state()
        state['export_sleep'] = 5.0
        fake = FakeIncus(self, state, extra_config='include_snapshots = false\nvolume_copy = "snapshot"\n')
        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   cwd=fake.root, text=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(c[:3] == ['storage', 'volume', 'export'] for c in fake.read()['calls']):
            time.sleep(0.05)
        # The instance export also sleeps; wait for the volume export of the temporary copy.
        time.sleep(0.5)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1)
        self.assertNotIn('Traceback', err)
        state = fake.read()
        self.assertEqual(state['instances']['test-vm']['status'], 'Running')
        self.assertEqual(state['volume_snapshots'], [])
        self.assertEqual([v['name'] for v in state['volumes']['data']], ['store'])

    def test_config_validation(self):
        for bad in ({'volume_copy': 'fast'}, {'compression': 'gzip; rm -rf /'}, {'compression': 5}):
            cfg = dict(vm='x', backup_directory='/tmp', **bad)
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                app.configure_devices(cfg)
        cfg = dict(vm='x', backup_directory='/tmp', compression='zstd -T0')
        app.configure_devices(cfg)
        self.assertEqual(app.flags(dict(cfg, optimized_storage=True, include_snapshots=False)),
                         ['--optimized-storage', '--instance-only', '--compression', 'zstd -T0'])


@unittest.skipUnless(HAVE_YAML and shutil.which('zstd'), 'needs PyYAML and zstd')
class CompressedArchiveRewrite(unittest.TestCase):
    def test_zstd_instance_archive_can_be_remapped(self):
        index = 'config:\n  container:\n    devices:\n      store:\n        source: /mnt/a/x\n        type: disk\n'
        with tempfile.TemporaryDirectory() as temp:
            plain, source, target = Path(temp) / 'in.tar', Path(temp) / 'in.tar.zst', Path(temp) / 'out.tar.gz'
            with tarfile.open(plain, 'w') as tar:
                info = tarfile.TarInfo('backup/index.yaml'); info.size = len(index)
                tar.addfile(info, io.BytesIO(index.encode()))
            subprocess.run(['zstd', '-q', '-o', str(source), str(plain)], check=True)
            app.rewrite_instance_archive(str(source), str(target), app.Remap({}, {'/mnt/a': '/srv/b'}, {}))
            with tarfile.open(target) as tar:
                self.assertIn('source: /srv/b/x', tar.extractfile('backup/index.yaml').read().decode())


if __name__ == '__main__':
    unittest.main()
