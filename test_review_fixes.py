"""Regression tests for the 0.0.6 code review.

Each test reproduces a confirmed 0.0.5 defect with a real child process: the real
CLI runs against a stateful fake ``incus`` executable that models the Incus 6.0.x
behaviour confirmed on a real Incus server (operations keep running on the server
after the client is killed, export stages a server-side backup first, used_by
lists profiles rather than the instances behind them). No real Incus is touched.
"""
import copy
import fcntl
import io
import json
import os
import pty
import shlex
import signal
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import incus_vm_backup as app

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / 'incus_vm_backup.py'
LATIN1_LOCALE = 'da_DK.ISO-8859-1'

FAKE_INCUS = r'''
import fcntl, json, os, signal, sys, time
from datetime import datetime, timezone

STATE = os.environ['FAKE_INCUS_STATE']


def load():
    with open(STATE, encoding='utf-8') as handle:
        return json.load(handle)


def update(change):
    with open(STATE + '.lock', 'a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        state = load()
        change(state)
        with open(STATE + '.tmp', 'w', encoding='utf-8') as handle:
            json.dump(state, handle)
        os.replace(STATE + '.tmp', STATE)
        return state


def emit(value):
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False).encode('utf-8') + b'\n')


args = sys.argv[1:]
while args and args[0] in ('--force-local', '--project'):
    args = args[2:] if args[0] == '--project' else args[1:]
update(lambda s: s['calls'].append(args))
state = load()
vm = state['vm']
now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f000Z')

if args == ['list', '--all-projects', '--format=json']:
    emit([dict(i, project='default') for i in state['instances'].values()] + state.get('other_projects', []))
elif args[:4] == ['storage', 'volume', 'snapshot', 'create']:
    update(lambda s: s.setdefault('volume_snapshots', []).append('/'.join(args[4:7])))
elif args[:4] == ['storage', 'volume', 'snapshot', 'delete']:
    update(lambda s: s['volume_snapshots'].remove('/'.join(args[4:7])))
elif args[:3] == ['storage', 'volume', 'copy']:
    pool, name = args[4].split('/')
    update(lambda s: s['volumes'][pool].append({'name': name, 'type': 'custom', 'content_type': 'filesystem', 'used_by': []}))
elif args[:3] == ['storage', 'volume', 'delete']:
    update(lambda s: s['volumes'].__setitem__(args[3], [v for v in s['volumes'][args[3]] if v['name'] != args[4]]))
elif args[:2] == ['config', 'unset']:
    update(lambda s: s['instances'][args[2]]['config'].pop(args[3], None))
elif args[:1] == ['query']:
    if state.get('reject_project_flag') and '--project' in sys.argv[1:]:
        sys.stderr.write('Error: --project cannot be used with the query command\n'); sys.exit(1)
    emit(state['server_backups'] if '/instances/' in args[-1] else [])
elif args == ['list', '--format=json']:
    emit(list(state['instances'].values()))
elif args == ['storage', 'list', '--format=json']:
    emit(state['pools'])
elif args == ['profile', 'list', '--format=json']:
    emit(state['profiles'])
elif args == ['network', 'list', '--format=json']:
    emit(state['networks'])
elif args[:3] == ['storage', 'volume', 'list']:
    emit(state['volumes'].get(args[3], []))
elif args[:2] == ['export', '--help']:
    print('  --optimized-storage   Use storage driver optimized format')
elif args[-1:] == ['show'] or 'show' in args[:3]:
    sys.stdout.buffer.write(('description: ' + state.get('description', '') + '\n').encode('utf-8'))
elif args[:1] == ['stop']:
    delay = state.get('stop_delay', 0)
    if delay:
        if os.fork() == 0:  # The server finishes the stop even if this client dies.
            os.setsid(); time.sleep(delay)
            update(lambda s: s['instances'][vm].update(status='Stopped')); os._exit(0)
        time.sleep(delay + 0.5)
    else:
        update(lambda s: s['instances'][vm].update(status='Stopped'))
elif args[:2] == ['profile', 'create']:
    if not os.isatty(0):  # Incus 6.0.x reads YAML from a non-terminal stdin until EOF.
        sys.stdin.read()
    update(lambda s: s['profiles'].append({'name': args[2], 'description': '', 'config': {}, 'devices': {}, 'used_by': []}))
elif args[:2] == ['profile', 'edit']:
    settings = json.loads(sys.stdin.read())
    update(lambda s: [p.update(settings) for p in s['profiles'] if p['name'] == args[2]])
elif args[:1] == ['import']:
    if state.get('export_tar'):  # Record the archive's (possibly remapped) index.yaml and the new name.
        import tarfile
        with tarfile.open(args[1]) as tar:
            index = tar.extractfile('backup/index.yaml').read().decode('utf-8')
        def imported(s):
            new = dict(s['removed'], name=args[2], status='Stopped')
            new['config'] = dict(new.get('config', {}), **s.get('import_config', {}))
            s['instances'][args[2]] = new
            s['imported_index'] = index
        update(imported)
    else:
        def restore_instance(s):
            s['instances'][vm] = dict(s['removed'], status='Stopped')
        update(restore_instance)
elif args[:1] == ['start']:
    update(lambda s: s['instances'][vm].update(status='Running'))
elif args[:1] == ['export'] or args[:3] == ['storage', 'volume', 'export']:
    target = args[2] if args[0] == 'export' else args[5]
    if args[0] == 'export' and state.get('export_tar'):  # A minimal Incus-like archive with backup/index.yaml.
        import io, tarfile
        with tarfile.open(target, 'w:gz') as tar:
            for member, text in (('backup/index.yaml', state['index_yaml']), ('backup/container/rootfs/etc/hostname', 'ct\n')):
                info = tarfile.TarInfo(member); data = text.encode('utf-8'); info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        print('Backup exported successfully!', flush=True)
        sys.exit(0)
    if args[0] == 'export':  # Incus first stages a 24 h server-side backup.
        update(lambda s: s['server_backups'].append(
            {'name': 'backup0', 'created_at': now, 'expires_at': '2099-01-01T00:00:00Z'}))
    deadline = time.monotonic() + state.get('export_sleep', 0)
    while time.monotonic() < deadline:
        time.sleep(0.05)
    with open(target, 'wb') as handle:
        handle.write(b'archive')
    if args[0] == 'export':
        update(lambda s: s['server_backups'].clear())
    print('Backup exported successfully!', flush=True)
else:
    sys.stderr.write('fake incus: unsupported ' + repr(args) + '\n'); sys.exit(1)
'''


def base_state(vm='test-vm'):
    return {
        'vm': vm, 'calls': [], 'server_backups': [], 'description': '',
        'instances': {vm: {'name': vm, 'type': 'virtual-machine', 'status': 'Running', 'profiles': ['default'],
                           'expanded_devices': {'root': {'type': 'disk', 'path': '/', 'pool': 'pool1'}}}},
        'pools': [{'name': 'pool1', 'driver': 'btrfs', 'config': {}}],
        'profiles': [{'name': 'default', 'description': '', 'config': {}, 'devices': {}, 'used_by': []}],
        'networks': [], 'volumes': {},
    }


class FakeIncus:
    """Temporary fake incus, backup directory and config, in a path containing spaces."""

    def __init__(self, test, state=None, extra_config=''):
        self.tmp = tempfile.TemporaryDirectory(prefix='review fixes ')
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'bin dir').mkdir()
        (self.root / 'backups').mkdir()
        # A #! line cannot contain spaces, and the interpreter path may (virtual environments).
        (self.root / 'bin dir' / 'fake_incus.py').write_text(FAKE_INCUS, encoding='utf-8')
        incus = self.root / 'bin dir' / 'incus'
        incus.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B '
                         f'{shlex.quote(str(self.root / "bin dir" / "fake_incus.py"))} "$@"\n', encoding='utf-8')
        incus.chmod(0o755)
        self.state_path = self.root / 'state.json'
        self.write(state or base_state())
        self.config = self.root / 'config file.toml'
        self.config.write_text(f'vm = "{self.read()["vm"]}"\nbackup_directory = "{self.root / "backups"}"\n'
                               f'optimized_storage = false\nshutdown_timeout = 30\n' + extra_config, encoding='utf-8')
        self.env = {'PATH': f'{self.root / "bin dir"}:/usr/bin:/bin', 'FAKE_INCUS_STATE': str(self.state_path),
                    'LC_ALL': 'C.UTF-8', 'HOME': str(self.root)}

    def write(self, state):
        self.state_path.write_text(json.dumps(state), encoding='utf-8')

    def read(self):
        return json.loads(self.state_path.read_text(encoding='utf-8'))

    def command(self, *args):
        return [sys.executable, '-B', str(SCRIPT), '--config', str(self.config), *args]

    def wait_for_call(self, verb, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(call[:1] == [verb] and call[1:2] != ['--help'] for call in self.read()['calls']):
                time.sleep(0.3)
                return
            time.sleep(0.05)
        raise AssertionError(f'fake incus never received {verb!r}')

    def wait_for_status(self, status, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.read()['instances'][self.read()['vm']]['status'] != status:
            time.sleep(0.1)
        return self.read()['instances'][self.read()['vm']]['status']


def locale_available(name):
    probe = subprocess.run([sys.executable, '-c', 'import locale; locale.setlocale(locale.LC_ALL, "")'],
                           env={'LC_ALL': name}, capture_output=True)
    return probe.returncode == 0


class InterruptionSafety(unittest.TestCase):
    """The VM must be restarted when the run is interrupted or its console disappears."""

    def test_broken_console_pipe_still_restarts_vm(self):
        # 0.0.5: after the reader of stdout went away, the next status line raised
        # BrokenPipeError inside the restart path, so the stopped VM was never started.
        fake = FakeIncus(self)
        state = fake.read(); state['export_sleep'] = 1.0; fake.write(state)
        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, cwd=fake.root)
        fake.wait_for_call('export')
        process.stdout.close()  # e.g. `| tee` killed, or the pipe's reader exited.
        process.wait(timeout=30)
        self.assertEqual(fake.read()['instances']['test-vm']['status'], 'Running')
        self.assertIn(['start', 'test-vm'], fake.read()['calls'])

    def test_terminal_hangup_restarts_vm(self):
        # 0.0.5: SIGHUP (SSH connection dropped) killed Python at once; VM left stopped.
        fake = FakeIncus(self)
        state = fake.read(); state['export_sleep'] = 5.0; fake.write(state)
        master, slave = pty.openpty()

        def controlling_terminal():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdin=slave, stdout=slave, stderr=slave,
                                   cwd=fake.root, start_new_session=True, preexec_fn=controlling_terminal)
        os.close(slave)
        drained = []
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(
                    call[:1] == ['export'] and call[1:2] != ['--help'] for call in fake.read()['calls']):
                try:
                    drained.append(os.read(master, 65536))
                except OSError:
                    break
        finally:
            os.close(master)  # Terminal hangup: further writes fail with EIO.
        os.killpg(process.pid, signal.SIGHUP)
        process.wait(timeout=30)
        self.assertEqual(fake.read()['instances']['test-vm']['status'], 'Running')

    def test_repeated_hangup_does_not_interrupt_cleanup(self):
        # Found in the final verification run: a second SIGHUP a few tens of milliseconds after
        # the first (kernel plus shell on a dropped session) aborted the restart.
        for gap in (0.02, 0.035, 0.05, 0.07):
            with self.subTest(gap=gap):
                fake = FakeIncus(self)
                state = fake.read(); state['export_sleep'] = 5.0; fake.write(state)
                process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, cwd=fake.root, start_new_session=True)
                fake.wait_for_call('export')
                os.killpg(process.pid, signal.SIGHUP)
                time.sleep(gap)
                os.kill(process.pid, signal.SIGHUP)
                process.wait(timeout=30)
                self.assertEqual(fake.wait_for_status('Running', 3), 'Running')

    def test_nohup_ignored_hangup_is_respected(self):
        # Guard test: a caller that ignores SIGHUP (nohup) keeps that choice.
        code = ('import signal, runpy, sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); '
                f'sys.argv = [{str(SCRIPT)!r}, "--version"]; runpy.run_path(sys.argv[0], run_name="__main__")')
        result = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0)
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            app.install_signal_handlers()
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, previous)

    def test_interrupted_stop_waits_for_incus_and_restarts(self):
        # 0.0.5: SIGTERM during `incus stop` killed only the client; Incus kept shutting
        # the guest down, the cleanup saw "Running" and skipped the restart.
        fake = FakeIncus(self)
        state = fake.read(); state['stop_delay'] = 2.0; fake.write(state)
        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, cwd=fake.root, text=True)
        fake.wait_for_call('stop')
        process.send_signal(signal.SIGTERM)
        _, err = process.communicate(timeout=40)
        self.assertEqual(process.returncode, 1)
        time.sleep(2.5)  # Give the fake server-side stop time to complete if nobody waited.
        self.assertEqual(fake.read()['instances']['test-vm']['status'], 'Running', err)
        self.assertIn('stop request was interrupted', err)

    def test_interrupted_export_reports_server_side_backup(self):
        # 0.0.5: the interrupted export left Incus's staged backup on the host disk for
        # 24 hours without any message.
        fake = FakeIncus(self)
        state = fake.read(); state['export_sleep'] = 5.0; state['reject_project_flag'] = True; fake.write(state)
        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, cwd=fake.root, text=True)
        fake.wait_for_call('export')
        process.send_signal(signal.SIGTERM)
        _, err = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(fake.read()['instances']['test-vm']['status'], 'Running')
        self.assertIn('/1.0/instances/test-vm/backups/backup0', err)
        self.assertIn('incus query -X DELETE', err)
        self.assertNotIn('Traceback', err)

    def test_successful_backup_makes_no_server_backup_query(self):
        # Guard test: the extra query only runs after a failed export.
        fake = FakeIncus(self)
        result = subprocess.run(fake.command('backup'), env=fake.env, capture_output=True, text=True,
                                cwd=fake.root, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[:1] == ['query'] for call in fake.read()['calls']))


class ChildStandardInput(unittest.TestCase):
    def test_restore_create_profiles_with_open_stdin_pipe(self):
        # 0.0.5: `incus profile create` inherited an open stdin pipe and waited for EOF forever.
        fake = FakeIncus(self)
        state = fake.read(); state['profiles'][0]['used_by'] = []; state['instances']['test-vm']['profiles'] = ['default', 'extra']
        state['profiles'].append({'name': 'extra', 'description': 'saved', 'config': {}, 'devices': {}, 'used_by': []})
        fake.write(state)
        result = subprocess.run(fake.command('backup'), env=fake.env, capture_output=True, text=True, cwd=fake.root, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        folder = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        state = fake.read()
        state['removed'] = state['instances'].pop('test-vm')
        state['profiles'] = [p for p in state['profiles'] if p['name'] != 'extra']
        fake.write(state)
        err = tempfile.TemporaryFile()
        self.addCleanup(err.close)
        process = subprocess.Popen(fake.command('restore', str(folder), '--apply', '--create-profiles'), env=fake.env,
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, cwd=fake.root)
        try:
            process.wait(timeout=20)  # stdin stays open and empty, as under an automation wrapper.
        except subprocess.TimeoutExpired:
            process.kill(); process.wait()
            self.fail('restore hung on `incus profile create` reading the inherited stdin')
        finally:
            process.stdin.close()
        err.seek(0)
        self.assertEqual(process.returncode, 0, err.read())
        self.assertIn('extra', [p['name'] for p in fake.read()['profiles']])


class InterruptAfterSuccess(unittest.TestCase):
    def test_sigterm_while_notifying_keeps_success(self):
        # 0.0.5: a SIGTERM (e.g. host shutdown right after the job) during the success
        # notification turned a committed backup into exit 1, "ERROR" and a failure notice.
        fake = FakeIncus(self)
        mailer = fake.root / 'slow sendmail'
        calls = fake.root / 'mail calls'
        mailer.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexec sleep 20\n')
        mailer.chmod(0o755)
        with fake.config.open('a') as handle:
            handle.write(f'[postfix]\nenabled = true\nsend_on_successful = true\nsendmail_path = "{mailer}"\n'
                         'sender = "backup@example.com"\nrecipients = ["user@example.com"]\n')
        process = subprocess.Popen(fake.command('backup'), env=fake.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, cwd=fake.root, text=True)
        deadline = time.monotonic() + 20
        while not calls.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=30)
        self.assertIn('backup completed successfully', out)
        self.assertEqual(process.returncode, 0, err)
        self.assertNotIn('ERROR', err)
        self.assertEqual(len(calls.read_text().splitlines()), 1)  # No failure notice afterwards.
        self.assertTrue(any(p.is_dir() and not p.name.endswith('.partial') for p in (fake.root / 'backups').iterdir()))


class SharedVolumes(unittest.TestCase):
    """Custom volumes used by other instances through a profile must be detected."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = app.load_config(ROOT / 'config-example.toml')
        self.cfg['backup_directory'] = Path(self.tmp.name)
        self.vm = {'name': 'pbs-vm', 'status': 'Stopped', 'type': 'virtual-machine', 'profiles': ['default', 'data'],
                   'expanded_devices': {'root': {'type': 'disk', 'path': '/', 'pool': 'incus'},
                                        'data': {'type': 'disk', 'pool': 'incus', 'source': 'shared'}}}
        self.profiles = [{'name': 'default', 'description': '', 'config': {}, 'devices': {}, 'used_by': []},
                         {'name': 'data', 'description': '', 'config': {}, 'devices': {}, 'used_by': ['/1.0/instances/pbs-vm']}]
        self.volume = {'name': 'shared', 'type': 'custom', 'content_type': 'filesystem', 'used_by': ['/1.0/profiles/data']}
        self.calls = []
        for attr, fn in [('run', self.fake_run), ('listing', self.listing)]:
            p = patch.object(app, attr, fn); p.start(); self.addCleanup(p.stop)
        for fn in [redirect_stdout, redirect_stderr]:
            cm = fn(io.StringIO()); cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    def listing(self, *args):
        return copy.deepcopy({('list',): [self.vm], ('storage', 'list'): [{'name': 'incus', 'driver': 'zfs', 'config': {}}],
                              ('profile', 'list'): self.profiles, ('network', 'list'): [],
                              ('storage', 'volume', 'list', 'incus'): [self.volume]}[args])

    def fake_run(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'export' and args[1] != '--help' or args[:3] == ('storage', 'volume', 'export'):
            Path(args[2] if args[0] == 'export' else args[5]).write_bytes(b'data')
        return '' if kwargs.get('capture') else None

    def test_profile_shared_with_another_instance_refused(self):
        # Real Incus 6.0.x lists only the profile in the volume's used_by.
        self.profiles[1]['used_by'].append('/1.0/instances/other-vm')
        with self.assertRaisesRegex(RuntimeError, 'other-vm'):
            app.backup(self.cfg)
        self.assertFalse(any(call[0] == 'stop' for call in self.calls))

    def test_profile_shared_from_another_project_refused(self):
        self.profiles[1]['used_by'].append('/1.0/instances/pbs-vm?project=lab')
        with self.assertRaisesRegex(RuntimeError, 'project=lab'):
            app.backup(self.cfg)

    def test_same_name_instance_in_another_project_refused(self):
        self.volume['used_by'] = ['/1.0/instances/pbs-vm', '/1.0/instances/pbs-vm?project=lab']
        with self.assertRaisesRegex(RuntimeError, 'Shared volume'):
            app.backup(self.cfg)

    def test_profile_used_only_by_this_vm_allowed(self):
        # Guard test: a dedicated profile is not a shared volume.
        app.backup(self.cfg)
        self.assertTrue(any(call[:3] == ('storage', 'volume', 'export') for call in self.calls))


class ConfigurationMessages(unittest.TestCase):
    def config(self, data):
        handle = tempfile.NamedTemporaryFile(suffix='.toml', delete=False)
        handle.write(data); handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)

    def test_byte_order_mark_is_explained(self):
        path = self.config(b'\xef\xbb\xbfvm = "test-vm"\nbackup_directory = "/tmp"\n')
        with self.assertRaisesRegex(RuntimeError, 'byte-order mark'):
            app.load_config(path)

    def test_crlf_line_endings_accepted(self):
        # Guard test: CRLF already worked and must keep working.
        cfg = app.load_config(self.config(b'vm = "test-vm"\r\nbackup_directory = "/tmp"\r\n'))
        self.assertEqual(cfg['vm'], 'test-vm')

    def test_missing_required_setting_is_named(self):
        with self.assertRaisesRegex(RuntimeError, 'Missing required setting: vm'):
            app.load_config(self.config(b'backup_directory = "/tmp"\n'))

    def test_incus_missing_from_path_is_explained(self):
        with patch.dict(os.environ, {'PATH': '/nonexistent'}), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'incus command not found'):
                app.run('list', '--format=json', capture=True)


class TextEncoding(unittest.TestCase):
    """UTF-8 from Incus must survive a non-UTF-8 locale such as da_DK.ISO-8859-1."""

    @unittest.skipUnless(locale_available(LATIN1_LOCALE), f'{LATIN1_LOCALE} locale not installed')
    def test_manifest_keeps_utf8_names_under_latin1_locale(self):
        # 0.0.5 decoded Incus JSON with the locale codec, so "æøå" became "Ã¦Ã¸Ã¥" in the
        # manifest and a later restore saw a false profile difference.
        state = base_state()
        state['profiles'][0]['description'] = 'Sikkerhedskopi æøå'
        state['description'] = 'Sikkerhedskopi æøå'
        fake = FakeIncus(self, state)
        env = dict(fake.env, LC_ALL=LATIN1_LOCALE)
        result = subprocess.run(fake.command('backup'), env=env, capture_output=True, cwd=fake.root, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        folder = next(p for p in (fake.root / 'backups').iterdir() if p.is_dir())
        manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['profiles']['default']['description'], 'Sikkerhedskopi æøå')
        self.assertIn('Sikkerhedskopi æøå', (folder / 'instance.yaml').read_text(encoding='utf-8'))

    @unittest.skipUnless(locale_available(LATIN1_LOCALE), f'{LATIN1_LOCALE} locale not installed')
    def test_mqtt_worker_reads_utf8_under_latin1_locale(self):
        # 0.0.5's worker decoded its UTF-8 stdin with the locale codec (mojibake in HA names).
        with tempfile.TemporaryDirectory() as temp:
            fake_paho = Path(temp) / 'paho' / 'mqtt'
            fake_paho.mkdir(parents=True)
            (fake_paho.parent / '__init__.py').write_text('')
            (fake_paho / '__init__.py').write_text('')
            (fake_paho / 'publish.py').write_text(textwrap.dedent(f'''
                import json
                def multiple(msgs, **kwargs):
                    with open({str(Path(temp) / "sent.json")!r}, "w", encoding="utf-8") as h:
                        json.dump(msgs, h, ensure_ascii=False)
            '''))
            request = json.dumps({'broker': {'host': 'localhost', 'port': 1883, 'username': '', 'password': '', 'tls': False},
                                  'messages': [['t/x', {'name': 'Sikkerhedskopi æøå'}, False]], 'completion_topic': 't/c'},
                                 ensure_ascii=False)
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'mqtt_reporting.py'), '--mqtt-reporting-worker'],
                                    input=request.encode('utf-8'), capture_output=True, timeout=20,
                                    env={'LC_ALL': LATIN1_LOCALE, 'PYTHONPATH': temp, 'PATH': '/usr/bin:/bin'})
            self.assertEqual(result.returncode, 0, result.stderr)
            sent = json.loads((Path(temp) / 'sent.json').read_text(encoding='utf-8'))
            self.assertEqual(json.loads(sent[0]['payload'])['name'], 'Sikkerhedskopi æøå')


class NotificationMessages(unittest.TestCase):
    """Our own notification errors must say what is wrong, not only the exception type."""

    def setUp(self):
        self.cfg = app.load_config(ROOT / 'config-example.toml')
        self.cfg['mqtt'].update(enabled=True, username='backup', password_env='EXAMPLE_MQTT_PASSWORD')

    def warning(self):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            app.notify(self.cfg, 'backup', False, 'example failure')
        return err.getvalue()

    def test_missing_password_environment_variable_explained(self):
        # Typical under cron, which does not inherit the login shell's environment.
        sys.modules.pop('paho', None)
        fake = SimpleNamespace(CallbackAPIVersion=SimpleNamespace(VERSION2=2), MQTTv311=4)
        with patch.dict(os.environ, {}, clear=True), patch.dict(sys.modules, {'paho': SimpleNamespace(mqtt=SimpleNamespace(client=fake)),
                                                                             'paho.mqtt': SimpleNamespace(client=fake),
                                                                             'paho.mqtt.client': fake}):
            fake.Client = lambda *a, **k: SimpleNamespace(connect_timeout=0)
            text = self.warning()
        self.assertIn('EXAMPLE_MQTT_PASSWORD', text)
        self.assertIn('not set', text)

    def test_paho_1x_explained(self):
        old = SimpleNamespace(MQTTv311=4, Client=object)  # paho-mqtt 1.6 has no CallbackAPIVersion.
        with patch.dict(sys.modules, {'paho': SimpleNamespace(mqtt=SimpleNamespace(client=old)),
                                      'paho.mqtt': SimpleNamespace(client=old), 'paho.mqtt.client': old}):
            text = self.warning()
        self.assertIn('paho-mqtt 2.x', text)

    def test_third_party_error_text_still_hidden(self):
        # Guard test: foreign exception text (which may contain secrets) is not echoed.
        def explode(settings, event):
            raise OSError('secret-token-value in error text')
        with patch.object(app, 'send_mqtt', explode):
            text = self.warning()
        self.assertIn('OSError', text)
        self.assertNotIn('secret-token-value', text)


if __name__ == '__main__':
    unittest.main()
