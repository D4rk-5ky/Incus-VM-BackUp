"""Mocked Incus workflow tests; no real Incus operations."""
import copy
import io
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import incus_vm_backup as app


class Workflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = app.load_config(Path(__file__).with_name('config-example.toml'))
        self.cfg['backup_directory'] = self.root
        self.vm = {'name': 'pbs-vm', 'status': 'Running', 'type': 'virtual-machine', 'profiles': ['default'], 'expanded_devices': {'root': {'type': 'disk', 'path': '/', 'pool': 'incus'}, 'data': {'type': 'disk', 'pool': 'pbs-data-pool', 'source': 'pbs-data'}, 'eth0': {'type': 'nic', 'network': 'incusbr0'}}}
        self.pools = [{'name': x, 'driver': 'zfs', 'config': {}} for x in ['incus', 'pbs-data-pool']]
        self.profiles = [{'name': 'default', 'description': '', 'config': {}, 'devices': {}}]
        self.networks = [{'name': 'incusbr0', 'managed': True, 'type': 'bridge', 'config': {}}]
        self.vols = [{'name': 'pbs-data', 'type': 'custom', 'content_type': 'block', 'used_by': ['/1.0/instances/pbs-vm']}]
        self.calls = []
        self.error = False
        self.addCleanup(self.tmp.cleanup)
        for attr, fn in [('run', self.fake_run), ('listing', self.listing)]:
            p = patch.object(app, attr, fn); p.start(); self.addCleanup(p.stop)
        for fn in [redirect_stdout, redirect_stderr]:
            cm = fn(io.StringIO()); cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    def listing(self, *args):
        return copy.deepcopy({('list',): [self.vm] if self.vm else [], ('storage', 'list'): self.pools, ('profile', 'list'): self.profiles, ('network', 'list'): self.networks, ('storage', 'volume', 'list', 'pbs-data-pool'): self.vols}[args])

    def fake_run(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'stop': self.vm['status'] = 'Stopped'
        elif args[0] == 'start': self.vm['status'] = 'Running'
        elif args == ('export', '--help'): return ' --optimized-storage'
        elif args[0] == 'export':
            if self.error: raise RuntimeError('simulated failure')
            Path(args[2]).write_bytes(b'vm')
        elif args[:3] == ('storage', 'volume', 'export'): Path(args[5]).write_bytes(b'volume')
        elif args[0] == 'import': self.vm = copy.deepcopy(self.saved_vm); self.vm['status'] = 'Stopped'
        elif args[:3] == ('storage', 'volume', 'import'): self.vols = [{'name': args[5], 'type': 'custom'}]
        else: return '{}\n'

    def make(self):
        app.backup(self.cfg)
        return next(p for p in self.root.iterdir() if p.is_dir())

    def options(self, apply=False):
        return SimpleNamespace(apply=apply, create_profiles=False, allow_different_resources=False, use_existing_volumes=False)

    def test_roundtrip(self):
        folder = self.make()
        self.assertEqual(self.vm['status'], 'Running')
        self.assertEqual(len(app.verify(folder)['volumes']), 1)
        self.saved_vm = self.vm; self.vm = None; self.vols = []
        app.restore(self.cfg, folder, self.options())
        self.assertIsNone(self.vm)
        app.restore(self.cfg, folder, self.options(True))
        self.assertEqual(self.vm['status'], 'Stopped')
        self.assertEqual(self.vols[0]['name'], 'pbs-data')

    def test_existing_vm(self):
        folder = self.make()
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            app.restore(self.cfg, folder, self.options(True))

    def test_corrupt(self):
        folder = self.make(); (folder / 'instance.tar.gz').write_bytes(b'bad')
        with self.assertRaisesRegex(RuntimeError, 'Integrity'):
            app.verify(folder)

    def test_failed_export_restarts_vm(self):
        self.error = True
        with self.assertRaisesRegex(RuntimeError, 'simulated'):
            app.backup(self.cfg)
        self.assertEqual(self.vm['status'], 'Running')
        self.assertTrue(next(self.root.iterdir()).name.endswith('.partial'))

    def test_excluded_volume(self):
        self.cfg['include_custom_volumes'] = False
        folder = self.make(); self.vm = None
        with self.assertRaisesRegex(RuntimeError, 'use-existing-volumes'):
            app.restore(self.cfg, folder, self.options())


if __name__ == '__main__': unittest.main()
