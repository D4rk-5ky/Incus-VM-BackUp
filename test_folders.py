"""Tests for 0.0.7: containers, per-device choices, host folders, restore remapping.

Feature tests (they exercise functionality that 0.0.6 did not have). Tests that change file
ownership need root and are skipped otherwise. No real Incus, ZFS or btrfs is touched; see
tests/sandbox/ for those.
"""
import copy
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import host_folders
import incus_vm_backup as app
from test_review_fixes import FakeIncus, base_state

ROOT = Path(__file__).resolve().parent
IS_ROOT = os.geteuid() == 0
try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False

OLD_MAP = '[{"Isuid":true,"Isgid":false,"Hostid":1065536,"Nsid":0,"Maprange":65536},{"Isuid":false,"Isgid":true,"Hostid":1065536,"Nsid":0,"Maprange":65536}]'
NEW_MAP = '[{"Isuid":true,"Isgid":true,"Hostid":1131072,"Nsid":0,"Maprange":65536}]'


class HostFolderHelpers(unittest.TestCase):
    def test_mountinfo_parsing_with_escaped_spaces(self):
        with tempfile.NamedTemporaryFile('w', delete=False) as handle:
            handle.write('22 1 8:1 / / rw - ext4 /dev/sda1 rw\n'
                         '40 22 0:40 / /mnt/example\\040storage rw - zfs tank/example rw\n'
                         '41 40 0:41 /@data /mnt/example\\040storage/data rw shared:1 - btrfs /dev/sdb rw\n')
        self.addCleanup(os.unlink, handle.name)
        table = host_folders.mounts(handle.name)
        self.assertEqual(table[1]['target'], '/mnt/example storage')
        self.assertEqual(host_folders.mount_for('/mnt/example storage/x/y', table)['source'], 'tank/example')
        self.assertEqual(host_folders.mount_for('/mnt/example storage/data/z', table)['root'], '/@data')
        self.assertEqual(host_folders.submounts('/mnt/example storage', table), ['/mnt/example storage/data'])
        self.assertEqual(host_folders.submounts('/mnt/example storage/data', table), [])

    def test_inside(self):
        self.assertTrue(host_folders.inside('/a/b', '/a'))
        self.assertTrue(host_folders.inside('/a', '/a/'))
        self.assertFalse(host_folders.inside('/ab', '/a'))

    def test_idmap_selection_and_translation(self):
        config = {'volatile.idmap.current': OLD_MAP, 'volatile.idmap.next': NEW_MAP}
        old = host_folders.instance_idmap(config)
        self.assertEqual(old[0]['host'], 1065536)
        self.assertEqual(host_folders.instance_idmap({'volatile.last_state.idmap': '[]', 'volatile.idmap.next': NEW_MAP})[0]['host'], 1131072)
        new = host_folders.parse_idmap(NEW_MAP)
        self.assertEqual(host_folders.translate_owner({'uid': 1065570, 'gid': 1065570}, old, new), (1131106, 1131106))
        self.assertEqual(host_folders.translate_owner({'uid': 0, 'gid': 0}, old, new), (0, 0))  # Outside: unchanged.
        self.assertEqual(host_folders.parse_idmap(''), [])

    @unittest.skipUnless(IS_ROOT, 'changing file owners needs root')
    def test_shift_tree_keeps_setgid_and_counts_unmapped(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'data'
            (root / 'sub').mkdir(parents=True)
            (root / 'sub' / 'file').write_text('x')
            (root / 'link').symlink_to('sub/file')
            (root / 'host-owned').write_text('y')
            for path in (root, root / 'sub', root / 'sub' / 'file'):
                os.chown(path, 1065570, 1065570)
            os.lchown(root / 'link', 1065570, 1065570)
            os.chmod(root / 'sub' / 'file', 0o2750)
            changed, unmapped = host_folders.shift_tree(str(root), host_folders.parse_idmap(OLD_MAP), host_folders.parse_idmap(NEW_MAP))
            self.assertEqual(changed, 4)
            self.assertEqual(unmapped, 2)  # host-owned: uid and gid 0 outside the container range.
            info = os.stat(root / 'sub' / 'file')
            self.assertEqual((info.st_uid, info.st_gid, info.st_mode & 0o7777), (1131106, 1131106, 0o2750))
            self.assertEqual(os.lstat(root / 'link').st_uid, 1131106)
            self.assertEqual(os.stat(root / 'host-owned').st_uid, 0)

    def test_destroy_refuses_foreign_snapshot(self):
        with self.assertRaisesRegex(host_folders.FolderError, 'unexpected snapshot'):
            host_folders.destroy_snapshot({'kind': 'zfs', 'name': 'autosnap_daily', 'snapshot': 'tank/x@autosnap_daily'}, None)

    def test_tool_found_outside_short_path(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(host_folders, 'TOOL_PATH', temp):
            fake = Path(temp) / 'example-tool'
            fake.write_text('#!/bin/sh\n'); fake.chmod(0o755)
            with patch.dict(os.environ, {'PATH': '/nonexistent'}):
                self.assertEqual(host_folders.tool('example-tool'), str(fake))
                with self.assertRaisesRegex(host_folders.FolderError, 'not found'):
                    host_folders.tool('missing-example-tool')

    def test_plain_filesystem_has_no_snapshot_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            table = [{'target': '/', 'root': '/', 'fstype': 'ext4', 'source': '/dev/sda1'}]
            with patch.object(host_folders, 'mounts', return_value=table):
                plan, reason = host_folders.snapshot_plan(temp, 'incus-vm-backup-x', None)
        self.assertIsNone(plan)
        self.assertIn('ext4', reason)

    def test_zfs_plan_reads_from_snapshot_directory(self):
        table = [{'target': '/', 'root': '/', 'fstype': 'ext4', 'source': '/dev/sda1'},
                 {'target': '/mnt/example', 'root': '/', 'fstype': 'zfs', 'source': 'tank/example'}]
        with patch.object(host_folders, 'mounts', return_value=table):
            plan, _ = host_folders.snapshot_plan('/mnt/example/store/datastore', 'incus-vm-backup-x-0', None)
        self.assertEqual(plan['snapshot'], 'tank/example@incus-vm-backup-x-0')
        self.assertEqual(plan['read_path'], '/mnt/example/.zfs/snapshot/incus-vm-backup-x-0/store/datastore')
        self.assertEqual(host_folders.removal_command(plan), 'zfs destroy tank/example@incus-vm-backup-x-0')


class DeviceChoices(unittest.TestCase):
    """[devices] choices and host folder safety checks, with mocked Incus listings."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / 'backups').mkdir()
        (self.base / 'datastore').mkdir()
        self.cfg = app.load_config(ROOT / 'config-example.toml')
        self.cfg['backup_directory'] = self.base / 'backups'
        self.item = {'name': 'example-ct', 'status': 'Stopped', 'type': 'container', 'profiles': [], 'config': {},
                     'expanded_devices': {'root': {'type': 'disk', 'path': '/', 'pool': 'sys'},
                                          'store': {'type': 'disk', 'source': str(self.base / 'datastore'), 'path': '/mnt/datastore'},
                                          'web': {'type': 'proxy', 'listen': 'tcp:192.0.2.10:8007', 'connect': 'tcp:127.0.0.1:8007'}}}
        self.cfg['vm'] = 'example-ct'
        self.others = []
        self.calls = []
        for attr, fn in [('run', self.fake_run), ('listing', self.listing)]:
            p = patch.object(app, attr, fn); p.start(); self.addCleanup(p.stop)
        for fn in [redirect_stdout, redirect_stderr]:
            cm = fn(io.StringIO()); cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    def listing(self, *args):
        return copy.deepcopy({('list',): [self.item], ('storage', 'list'): [{'name': 'sys', 'driver': 'dir', 'config': {}}],
                              ('profile', 'list'): [], ('network', 'list'): []}[args])

    def fake_run(self, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ('list', '--all-projects'):
            return json.dumps([dict(self.item, project='default')] + self.others)
        if args[0] == 'export' and args[1] != '--help':
            Path(args[2]).write_bytes(b'archive')
        return '' if kwargs.get('capture') else None

    def test_container_with_listed_devices_backs_up_settings(self):
        self.cfg.update(optimized_storage=False, devices={'store': 'config', 'web': 'config'})
        app.backup(self.cfg)
        folder = next(p for p in (self.base / 'backups').iterdir() if p.is_dir())
        m = json.loads((folder / 'manifest.json').read_text())
        self.assertEqual(m['schema'], 2)
        self.assertEqual(m['instance_type'], 'container')
        self.assertEqual([(f['device'], f['mode'], f['archive']) for f in m['folders']], [('store', 'config', None)])
        self.assertEqual([(x['device'], x['acknowledged']) for x in m['external']], [('web', True)])

    def test_unlisted_external_devices_still_refused(self):
        self.cfg['optimized_storage'] = False
        with self.assertRaisesRegex(RuntimeError, "External devices.*'store'.*'web'"):
            app.backup(self.cfg)

    def test_unknown_device_name_refused(self):
        self.cfg['devices'] = {'stroe': 'data'}
        with self.assertRaisesRegex(RuntimeError, 'does not have'):
            app.backup(self.cfg)

    def test_data_for_proxy_refused(self):
        self.cfg['devices'] = {'web': 'data', 'store': 'config'}
        with self.assertRaisesRegex(RuntimeError, 'only Incus custom volumes and host folders'):
            app.backup(self.cfg)

    def test_folder_data_requires_root(self):
        self.cfg.update(optimized_storage=False, devices={'store': 'data', 'web': 'config'})
        with patch.object(app.os, 'geteuid', return_value=1000), self.assertRaisesRegex(RuntimeError, 'requires root'):
            app.backup(self.cfg)

    def test_folder_overlapping_backup_directory_refused(self):
        self.item['expanded_devices']['store']['source'] = str(self.base)
        self.cfg.update(optimized_storage=False, devices={'store': 'data', 'web': 'config'})
        with patch.object(app.os, 'geteuid', return_value=0), self.assertRaisesRegex(RuntimeError, 'overlap'):
            app.backup(self.cfg)

    def test_folder_with_submount_refused(self):
        self.cfg.update(optimized_storage=False, devices={'store': 'data', 'web': 'config'})
        with patch.object(app.os, 'geteuid', return_value=0), patch.object(host_folders, 'submounts', return_value=['/x/y']):
            with self.assertRaisesRegex(RuntimeError, 'mounted below'):
                app.backup(self.cfg)

    def test_folder_shared_with_another_instance_refused(self):
        self.others = [{'name': 'other-ct', 'project': 'lab', 'expanded_devices': {
            'd': {'type': 'disk', 'source': str(self.base / 'datastore' / 'sub'), 'path': '/x'}}}]
        self.cfg.update(optimized_storage=False, devices={'store': 'data', 'web': 'config'})
        with patch.object(app.os, 'geteuid', return_value=0), self.assertRaisesRegex(RuntimeError, 'other-ct'):
            app.backup(self.cfg)
        self.assertFalse(any(call[0] == 'stop' for call in self.calls))

    def test_config_validation(self):
        for bad in ({'devices': {'x': 'all'}}, {'host_folder_copy': 'fast'}, {'extra_files': ['relative']}):
            cfg = dict(vm='x', backup_directory='/tmp', **bad)
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                app.configure_devices(cfg)


class Remapping(unittest.TestCase):
    def test_parse_maps_and_paths(self):
        maps = app.parse_maps(['/mnt/a=/mnt/b', '/mnt/a/deep=/srv/c'], '--map-path', app.absolute_path)
        self.assertEqual(app.map_path('/mnt/a/x', maps), '/mnt/b/x')
        self.assertEqual(app.map_path('/mnt/a/deep/y', maps), '/srv/c/y')
        self.assertEqual(app.map_path('/mnt/ab', maps), '/mnt/ab')
        for bad in (['nope'], ['/a=relative'], ['/=/b'], ['/a=/b', '/a=/c']):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                app.parse_maps(bad, '--map-path', app.absolute_path)

    def test_remap_tree(self):
        remap = app.Remap({'old': 'new'}, {'/mnt/a': '/mnt/b'}, {'tcp:192.0.2.10:8007': 'tcp:192.0.2.20:8007'})
        tree = {'config': {'container': {'devices': {
            'v': {'type': 'disk', 'pool': 'old', 'source': 'vol'}, 'f': {'type': 'disk', 'source': '/mnt/a/x'},
            'w': {'type': 'proxy', 'listen': 'tcp:192.0.2.10:8007'}, 'n': {'type': 'nic', 'network': 'old'}}},
            'snapshots': [{'devices': {'f': {'type': 'disk', 'source': '/mnt/a'}}}]}}
        out = app.Remap.tree(remap, tree)
        devices = out['config']['container']['devices']
        self.assertEqual(devices['v']['pool'], 'new')
        self.assertEqual(devices['f']['source'], '/mnt/b/x')
        self.assertEqual(devices['w']['listen'], 'tcp:192.0.2.20:8007')
        self.assertEqual(devices['n']['network'], 'old')  # Networks are not remapped.
        self.assertEqual(out['config']['snapshots'][0]['devices']['f']['source'], '/mnt/b')

    @unittest.skipUnless(HAVE_YAML, 'PyYAML not installed')
    def test_rewrite_archive_keeps_everything_else(self):
        index = ('name: example-ct\nconfig:\n  container:\n    created_at: 2026-12-08T10:49:16.123456789Z\n'
                 '    devices:\n      store:\n        path: /mnt/datastore\n        required: "true"\n'
                 '        source: /mnt/a/datastore\n        type: disk\n')
        with tempfile.TemporaryDirectory() as temp:
            source, target = Path(temp) / 'in.tar.gz', Path(temp) / 'out.tar.gz'
            with tarfile.open(source, 'w:gz', format=tarfile.PAX_FORMAT) as tar:
                for name, data, extra in (('backup/index.yaml', index.encode(), {}),
                                          ('backup/container/rootfs/bin/tool', b'\x7fELF', {'SCHILY.xattr.security.capability': 'x'})):
                    info = tarfile.TarInfo(name); info.size = len(data); info.uid = 1000034; info.mode = 0o4755
                    info.pax_headers = extra
                    tar.addfile(info, io.BytesIO(data))
            app.rewrite_instance_archive(str(source), str(target), app.Remap({}, {'/mnt/a': '/srv/b'}, {}))
            with tarfile.open(target) as tar:
                text = tar.extractfile('backup/index.yaml').read().decode()
                tool = tar.getmember('backup/container/rootfs/bin/tool')
                self.assertEqual(tar.extractfile(tool).read(), b'\x7fELF')
            self.assertIn('source: /srv/b/datastore', text)
            self.assertIn('created_at: 2026-12-08T10:49:16.123456789Z', text)  # Not reformatted.
            self.assertIn("required: 'true'", text)  # Still a string.
            self.assertEqual((tool.uid, tool.mode, tool.pax_headers.get('SCHILY.xattr.security.capability')), (1000034, 0o4755, 'x'))


@unittest.skipUnless(IS_ROOT, 'host folder archives keep numeric owners and need root')
class FolderBackupAndRestore(unittest.TestCase):
    """Real CLI child processes and real GNU tar against the fake incus."""

    def make(self):
        state = base_state('example-ct')
        fake = FakeIncus(self, state)
        store = fake.root / 'store dir'
        store.mkdir()
        (store / '.chunks').mkdir()
        (store / '.chunks' / 'c1').write_bytes(os.urandom(4096))
        (store / 'marker').write_text('hello')
        for path in (store, store / '.chunks', store / '.chunks' / 'c1', store / 'marker'):
            os.chown(path, 1065570, 1065570)
        os.chmod(store, 0o750)
        inst = state['instances']['example-ct']
        inst.update(type='container', config={'volatile.idmap.current': OLD_MAP, 'volatile.eth0.hwaddr': '00:16:3e:00:00:01'})
        inst['expanded_devices']['store'] = {'type': 'disk', 'source': str(store), 'path': '/mnt/datastore'}
        inst['devices'] = {'store': dict(inst['expanded_devices']['store'])}
        state.update(export_tar=True, import_config={'volatile.idmap.next': NEW_MAP},
                     index_yaml=f'config:\n  container:\n    devices:\n      store:\n        path: /mnt/datastore\n'
                                f'        source: {store}\n        type: disk\n')
        fake.write(state)
        with fake.config.open('a') as handle:
            handle.write('[devices]\nstore = "data"\n')
        return fake, store

    def cli(self, fake, *args):
        result = subprocess.run(fake.command(*args), env=fake.env, capture_output=True, text=True, cwd=fake.root, timeout=60)
        self.assertNotIn('Traceback', result.stderr)
        return result

    def test_backup_and_restore_copy_under_new_name_and_path(self):
        fake, store = self.make()
        result = self.cli(fake, 'backup')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('copying', result.stdout)  # Temporary folder is not ZFS/btrfs: stopped copy.
        self.assertEqual(fake.read()['instances']['example-ct']['status'], 'Running')
        backup = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        m = json.loads((backup / 'manifest.json').read_text())
        self.assertEqual(m['folders'][0]['owner'], {'uid': 1065570, 'gid': 1065570, 'mode': 0o750})
        self.assertEqual(m['folders'][0]['method'], 'stopped')
        self.assertEqual(self.cli(fake, 'verify', str(backup)).returncode, 0)
        state = fake.read(); state['removed'] = state['instances']['example-ct']; fake.write(state)
        target = fake.root / 'copy store'
        args = ['restore', str(backup), '--name', 'example-copy', '--map-path', f'{store}={target}']
        refused = self.cli(fake, 'restore', str(backup), '--name', 'example-copy')
        self.assertEqual(refused.returncode, 1)
        self.assertIn('is used by', refused.stderr)  # The original still uses the folder.
        result = self.cli(fake, *args, '--apply')
        if not HAVE_YAML:
            self.assertIn('requires PyYAML', result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        info = os.stat(target / '.chunks' / 'c1')
        self.assertEqual((info.st_uid, info.st_gid), (1131106, 1131106))
        self.assertEqual((target / '.chunks' / 'c1').read_bytes(), (store / '.chunks' / 'c1').read_bytes())
        self.assertEqual(os.stat(store / 'marker').st_uid, 1065570)  # The original is untouched.
        state = fake.read()
        self.assertIn(f'source: {target}', state['imported_index'])
        self.assertNotIn('volatile.eth0.hwaddr', state['instances']['example-copy']['config'])
        self.assertEqual(state['instances']['example-ct']['config']['volatile.eth0.hwaddr'], '00:16:3e:00:00:01')

    def test_restore_refuses_non_empty_target_and_unused_map(self):
        fake, store = self.make()
        self.assertEqual(self.cli(fake, 'backup').returncode, 0)
        backup = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        state = fake.read(); state['removed'] = state['instances'].pop('example-ct'); fake.write(state)
        result = self.cli(fake, 'restore', str(backup))
        self.assertEqual(result.returncode, 1)
        self.assertIn('not an empty directory', result.stderr)
        result = self.cli(fake, 'restore', str(backup), '--map-path', '/nowhere=/elsewhere')
        self.assertIn('match no host folder', result.stderr)

    def test_old_schema_1_backup_still_verifies(self):
        fake, _ = self.make()
        state = fake.read(); state['instances']['example-ct']['expanded_devices'].pop('store'); fake.write(state)
        fake.config.write_text(fake.config.read_text().replace('[devices]\nstore = "data"\n', ''))
        self.assertEqual(self.cli(fake, 'backup').returncode, 0)
        backup = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        m = json.loads((backup / 'manifest.json').read_text())
        for key in ('folders', 'extra_files', 'idmap', 'instance_type'):
            m.pop(key)
        m['schema'] = 1
        (backup / 'manifest.json').write_text(json.dumps(m))
        self.assertEqual(self.cli(fake, 'verify', str(backup)).returncode, 0)
        state = fake.read(); state['removed'] = state['instances'].pop('example-ct'); fake.write(state)
        self.assertEqual(self.cli(fake, 'restore', str(backup)).returncode, 0)


if __name__ == '__main__':
    unittest.main()
