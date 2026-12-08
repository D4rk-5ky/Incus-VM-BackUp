"""Real-service sandbox tests for incus_vm_backup.py (see README.md in this folder).

Skipped unless INCUS_VM_BACKUP_SANDBOX=1 and INCUS_VM_BACKUP_SANDBOX_STATE points to the
sandbox.json written by setup.sh. Uses the real Incus daemon, a real Mosquitto broker with
password authentication on 127.0.0.1 and the sendmail stand-in. The only simulated part is
the instance type: a busybox container presented as a VM by shim/incus.
"""
import fcntl
import glob
import hashlib
import json
import os
import pty
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent.parent
SCRIPT = PROJECT / 'incus_vm_backup.py'
TARGET = Path(os.environ.get('INCUS_VM_BACKUP_SANDBOX_TARGET', str(SCRIPT)))
STATE_PATH = os.environ.get('INCUS_VM_BACKUP_SANDBOX_STATE', '')
ENABLED = os.environ.get('INCUS_VM_BACKUP_SANDBOX') == '1' and STATE_PATH and Path(STATE_PATH).is_file()
LATIN1 = 'da_DK.ISO-8859-1'
BAD_MARKERS = ('Traceback (most recent call last)', 'Exception ignored', '--- Logging error ---')


def load_state():
    return json.loads(Path(STATE_PATH).read_text(encoding='utf-8'))


@unittest.skipUnless(ENABLED, 'sandbox not enabled (set INCUS_VM_BACKUP_SANDBOX=1 and run setup.sh)')
class Sandbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = load_state()
        cls.secret = Path(cls.s['mqtt_password_file']).read_text().strip()
        cls.blob_sha = (Path(cls.s['work']) / 'blob.sha256').read_text().split()[0]
        # Mosquitto clients read default options from $XDG_CONFIG_HOME/mosquitto_sub: keeps the
        # password out of the subscriber's command line.
        cls.client_config = Path(cls.s['work']) / 'secrets' / 'client'
        cls.client_config.mkdir(mode=0o700, exist_ok=True)
        options = cls.client_config / 'mosquitto_sub'
        options.write_text(f"-h 127.0.0.1\n-p {cls.s['mqtt_port']}\n-u {cls.s['mqtt_user']}\n-P {cls.secret}\n")
        options.chmod(0o600)

    def mosquitto_sub(self, *args, **kwargs):
        return subprocess.Popen(['mosquitto_sub', *args], env={'XDG_CONFIG_HOME': str(self.client_config),
                                                               'PATH': '/usr/bin:/bin'}, stdin=subprocess.DEVNULL, **kwargs)

    # ---------------------------------------------------------------- helpers
    def incus(self, *args, check=True, data=None):
        result = subprocess.run([self.s['real_incus'], '--force-local', '--project', 'default', *args],
                                input=data, capture_output=True, text=True, timeout=600,
                                stdin=None if data is not None else subprocess.DEVNULL)
        if check and result.returncode:
            self.fail(f'incus {args} failed: {result.stderr}')
        return result.stdout

    def status(self, name=None):
        items = json.loads(self.incus('list', '--format=json'))
        found = [i for i in items if i['name'] == (name or self.s['vm'])]
        return found[0]['status'] if found else None

    def wait_status(self, wanted, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status() == wanted:
                return True
            time.sleep(0.5)
        return False

    def run_dir(self):
        folder = Path(tempfile.mkdtemp(prefix='run dir ', dir=self.s['work']))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / 'backup target').mkdir()
        return folder

    def config(self, folder, **extra):
        lines = [f'vm = "{self.s["vm"]}"', f'backup_directory = "{folder / "backup target"}"',
                 'shutdown_timeout = 60']
        tables = {k: v for k, v in extra.items() if isinstance(v, dict)}
        for key, value in extra.items():
            if not isinstance(value, dict):
                lines.append(f'{key} = {json.dumps(value)}')
        for table, values in tables.items():
            lines.append(f'[{table}]')
            lines.extend(f'{k} = {json.dumps(v)}' for k, v in values.items())
        path = folder / 'config file.toml'
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        path.chmod(0o600)
        return path

    def env(self, **extra):
        env = {'PATH': f'{self.s["shim_dir"]}:/usr/bin:/bin', 'HOME': '/root', 'LC_ALL': 'C.UTF-8',
               'INCUS_VM_BACKUP_SANDBOX_REAL_INCUS': self.s['real_incus'],
               'INCUS_VM_BACKUP_SANDBOX_PREFIX': self.s['id']}
        env.update(extra)
        return env

    def cli(self, folder, config, *args, env=None, **popen):
        command = [sys.executable, '-B', str(TARGET), '--config', str(config), *args]
        process = subprocess.Popen(command, cwd=folder, env=env or self.env(), **popen)
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdout, process.stderr):
            if stream and not stream.closed:
                stream.close()

    def run_cli(self, folder, config, *args, env=None, timeout=600):
        process = self.cli(folder, config, *args, env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = process.communicate(timeout=timeout)
        self.assert_clean(out + err)
        return process.returncode, out, err

    def assert_clean(self, text, *extra_files):
        """No hidden traceback/logging error and no secret, whatever the exit status."""
        blobs = [text] + [Path(f).read_text(encoding='utf-8', errors='replace') for f in extra_files]
        for blob in blobs:
            for marker in BAD_MARKERS:
                self.assertNotIn(marker, blob)
            self.assertNotIn(self.secret, blob)

    def backups(self, folder):
        return sorted(p for p in (folder / 'backup target').iterdir() if p.is_dir())

    def wait_for_line(self, stream, pattern, timeout=120):
        lines, found = [], threading.Event()

        def reader():
            for line in stream:
                lines.append(line)
                if re.search(pattern, line):
                    found.set()
        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        self.assertTrue(found.wait(timeout), f'never saw {pattern!r}: {lines[-5:]}')
        return lines

    def server_backups(self, path):
        result = subprocess.run([self.s['real_incus'], '--force-local', 'query', f'{path}?recursion=1'],
                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return json.loads(result.stdout) if result.returncode == 0 else []

    def delete_server_backups(self, path):
        for _ in range(120):
            remaining = self.server_backups(path)
            if not remaining:
                return
            for item in remaining:
                subprocess.run([self.s['real_incus'], '--force-local', 'query', '-X', 'DELETE', f'{path}/{item["name"]}'],
                               capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            time.sleep(1)
        self.fail(f'server-side backups under {path} could not be removed')

    def guest_blob_sha(self):
        return self.incus('exec', self.s['vm'], '--', '/bin/busybox', 'sha256sum', '/data/blob').split()[0]

    def set_shutdown_delay(self, seconds):
        self.incus('exec', self.s['vm'], '--', '/bin/busybox', 'sh', '-c', f'echo {seconds} > /etc/shutdown-delay')

    def ensure_running(self):
        if self.status() != 'Running':
            self.incus('start', self.s['vm'])
        self.assertTrue(self.wait_status('Running', 60))

    def subscribe(self, folder):
        """Real subscriber on the real broker; returns (process, output path)."""
        output = folder / 'mqtt.txt'
        handle = output.open('w')
        process = self.mosquitto_sub('-t', '#', '-F', '%t\t%r\t%p', stdout=handle, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (process.terminate(), process.wait(), handle.close()))
        time.sleep(0.5)
        return process, output

    def messages(self, output):
        rows = []
        for line in output.read_text(encoding='utf-8').splitlines():
            topic, retained, payload = line.split('\t', 2)
            try:
                payload = json.loads(payload)
            except ValueError:
                pass
            rows.append((topic, retained == '1', payload))
        return rows

    # ------------------------------------------------------------------ tests
    def test_01_backup_verify_restore_roundtrip(self):
        """Real optimized btrfs export with snapshots, byte-for-byte checks, restore of VM and volume."""
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=True, include_snapshots=True, logs_path=str(folder / 'log files'))
        code, out, err = self.run_cli(folder, config, 'backup')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status(), 'Running')
        backup = self.backups(folder)[-1]
        self.assertFalse(backup.name.endswith('.partial'))
        manifest = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
        for name, info in manifest['files'].items():  # Independent SHA-256 of every saved file.
            self.assertEqual(hashlib.sha256((backup / name).read_bytes()).hexdigest(), info['sha256'], name)
        self.assertEqual([v['name'] for v in manifest['volumes']], [self.s['volume']])
        logs = glob.glob(str(folder / 'log files' / '*'))
        self.assertEqual(len(logs), 2)
        self.assert_clean('', *logs)
        code, out, err = self.run_cli(folder, config, 'verify', str(backup))
        self.assertEqual(code, 0, err)

        # Restore needs the VM and its included volume to be absent; both belong to the sandbox.
        code, out, err = self.run_cli(folder, config, 'restore', str(backup))
        self.assertEqual(code, 1)
        self.assertIn('already exists', err)
        self.incus('delete', '--force', self.s['vm'])
        self.incus('storage', 'volume', 'delete', self.s['data_pool'], self.s['volume'])
        code, out, err = self.run_cli(folder, config, 'restore', str(backup))
        self.assertEqual(code, 0, err)
        self.assertIn('Preflight only', out)
        self.assertIsNone(self.status())
        code, out, err = self.run_cli(folder, config, 'restore', str(backup), '--apply')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status(), 'Stopped')
        self.incus('start', self.s['vm'])
        self.assertEqual(self.guest_blob_sha(), self.blob_sha)
        self.assertIn('snap0', self.incus('snapshot', 'list', self.s['vm'], '--format=csv'))
        self.assertIn('vsnap0', self.incus('storage', 'volume', 'snapshot', 'list', self.s['data_pool'], self.s['volume'], '--format=csv'))

    def test_02_shared_volume_through_profile_refused(self):
        """Real used_by lists the profile, not the instances; the other user must still be found."""
        self.ensure_running()
        sid, pool = self.s['id'], self.s['data_pool']
        shared_profile, shared_volume, other = f'{sid}-shared', f'{sid}-shared-vol', f'{sid}-other'
        self.incus('storage', 'volume', 'create', pool, shared_volume, f'user.sandbox-id={sid}')
        self.incus('profile', 'create', shared_profile)
        self.addCleanup(self.incus, 'storage', 'volume', 'delete', pool, shared_volume, check=False)
        self.addCleanup(self.incus, 'profile', 'delete', shared_profile, check=False)
        self.incus('profile', 'set', shared_profile, f'user.sandbox-id={sid}')
        self.incus('profile', 'device', 'add', shared_profile, 'shared', 'disk', f'pool={pool}', f'source={shared_volume}', 'path=/shared')
        self.incus('init', '--empty', other, '-s', self.s['root_pool'], '-p', shared_profile, '-c', f'user.sandbox-id={sid}')
        self.addCleanup(self.incus, 'delete', '--force', other, check=False)
        # Hot-plugging a volume shared by unprivileged containers needs idmap shifting, which
        # this kernel may lack; attach while stopped (the refusal happens before any stop).
        self.incus('stop', self.s['vm'])
        self.addCleanup(self.ensure_running)
        self.incus('profile', 'add', self.s['vm'], shared_profile)
        self.addCleanup(self.incus, 'profile', 'remove', self.s['vm'], shared_profile, check=False)
        used_by = [v for v in json.loads(self.incus('storage', 'volume', 'list', pool, '--format=json')) if v['name'] == shared_volume][0]['used_by']
        self.assertEqual(used_by, [f'/1.0/profiles/{shared_profile}'])  # The real Incus behaviour this fix targets.
        folder = self.run_dir()
        code, out, err = self.run_cli(folder, self.config(folder, optimized_storage=False), 'backup')
        self.assertEqual(code, 1)
        self.assertIn('Shared volume', err)
        self.assertIn(other, err)
        self.assertEqual(self.status(), 'Stopped')  # Untouched: it was stopped before the run.
        self.assertEqual(self.backups(folder), [])  # Refused before creating anything.

    def test_03_sigterm_during_stop_restarts_vm(self):
        """Incus finishes a stop after its client is killed; the VM must still be restarted."""
        self.ensure_running()
        self.set_shutdown_delay(6)
        self.addCleanup(self.set_shutdown_delay, 0)
        folder = self.run_dir()
        process = self.cli(folder, self.config(folder, optimized_storage=False), 'backup', stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lines = self.wait_for_line(process.stdout, r'incus .* stop ')
        time.sleep(1.5)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=180)
        time.sleep(1)
        output = ''.join(lines)
        self.assert_clean(output)
        self.assertEqual(process.returncode, 1)
        self.assertIn('stop request was interrupted', output)
        self.assertTrue(self.wait_status('Running', 30), output)

    def test_04_sigterm_during_export_reports_server_backup(self):
        """An interrupted export leaves Incus's staged backup on the host; it must be reported."""
        self.ensure_running()
        folder = self.run_dir()
        process = self.cli(folder, self.config(folder, optimized_storage=False), 'backup', stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lines = self.wait_for_line(process.stdout, r'incus .* storage volume export ')
        time.sleep(2)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=180)
        time.sleep(1)
        output = ''.join(lines)
        self.assert_clean(output)
        path = f'/1.0/storage-pools/{self.s["data_pool"]}/volumes/custom/{self.s["volume"]}/backups'
        self.addCleanup(self.delete_server_backups, path)
        leftovers = self.server_backups(path)
        self.assertTrue(leftovers, 'expected a real leftover server-side backup')
        self.assertIn(f'{path}/{leftovers[0]["name"]}', output)
        self.assertIn('incus query -X DELETE', output)
        self.assertEqual(self.status(), 'Running')
        self.assertTrue(self.backups(folder)[-1].name.endswith('.partial'))

    def test_05_terminal_hangup_restarts_vm(self):
        """SSH-style hangup: SIGHUP to the process group and a dead terminal (EIO)."""
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=False)
        master, slave = pty.openpty()
        process = self.cli(folder, config, 'backup', stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                           preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(slave)
        seen = b''
        deadline = time.monotonic() + 120
        while b'storage volume export' not in seen and time.monotonic() < deadline:
            try:
                seen += os.read(master, 65536)
            except OSError:
                break
        time.sleep(1)
        os.close(master)
        os.killpg(process.pid, signal.SIGHUP)
        process.wait(timeout=180)
        self.addCleanup(self.delete_server_backups,
                        f'/1.0/storage-pools/{self.s["data_pool"]}/volumes/custom/{self.s["volume"]}/backups')
        self.assertTrue(self.wait_status('Running', 30))

    def test_06_broken_stdout_pipe_restarts_vm(self):
        self.ensure_running()
        folder = self.run_dir()
        process = self.cli(folder, self.config(folder, optimized_storage=False), 'backup', stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        seen = b''
        while b'storage volume export' not in seen:
            chunk = process.stdout.read1(65536)
            if not chunk:
                break
            seen += chunk
        process.stdout.close()
        process.wait(timeout=300)
        self.addCleanup(self.delete_server_backups,
                        f'/1.0/storage-pools/{self.s["data_pool"]}/volumes/custom/{self.s["volume"]}/backups')
        self.assertTrue(self.wait_status('Running', 30))

    @unittest.skipUnless(subprocess.run([sys.executable, '-c', 'import locale; locale.setlocale(locale.LC_ALL, "")'],
                                        env={'LC_ALL': LATIN1}, capture_output=True).returncode == 0, f'{LATIN1} missing')
    def test_07_latin1_locale_keeps_utf8_names(self):
        self.ensure_running()
        original = self.incus('profile', 'get', self.s['profile'], 'description', '--property').strip()
        self.incus('profile', 'set', self.s['profile'], 'description', 'Sikkerhedskopi æøå', '--property')
        self.addCleanup(self.incus, 'profile', 'set', self.s['profile'], 'description', original, '--property')
        folder = self.run_dir()
        code, out, err = self.run_cli(folder, self.config(folder, optimized_storage=False, include_custom_volumes=False),
                                      'backup', env=self.env(LC_ALL=LATIN1))
        self.assertEqual(code, 0, err)
        manifest = json.loads((self.backups(folder)[-1] / 'manifest.json').read_text(encoding='utf-8'))
        live = [p for p in json.loads(self.incus('profile', 'list', '--format=json')) if p['name'] == self.s['profile']][0]
        self.assertEqual(manifest['profiles'][self.s['profile']]['description'], live['description'])
        self.assertIn('Sikkerhedskopi æøå', (self.backups(folder)[-1] / 'profile-0.yaml').read_text(encoding='utf-8'))

    def test_08_cron_like_run_with_all_notifications(self):
        """env -i, short PATH plus shim, no TTY, stdin closed, spaces everywhere, real broker and mail."""
        self.ensure_running()
        folder = self.run_dir()
        mqtt = dict(enabled=True, send_on_successful=True, host='127.0.0.1', port=self.s['mqtt_port'],
                    topic='example/backup/legacy', username=self.s['mqtt_user'], password_env='EXAMPLE_MQTT_PASSWORD',
                    broker_address='127.0.0.1', broker_port=self.s['mqtt_port'], mqtt_username=self.s['mqtt_user'],
                    mqtt_password=self.secret, MQTT_JSON_Status=True, mqtt_json_topic='example/backup/status',
                    SendMQTTOnSuccess=True, LiveMQTTEnabled=True, LiveHeartbeatSeconds=1, LiveNotifyStart=True,
                    LiveBackupName='Sandbox æøå backup', LiveDeviceID=f'{self.s["id"]}_sandbox')
        postfix = dict(enabled=True, send_on_successful=True, sendmail_path=self.s['sendmail'],
                       sender='backup@example.com', recipients=['user@example.com'])
        config = self.config(folder, optimized_storage=True, logs_path=str(folder / 'log files'), postfix=postfix, mqtt=mqtt)
        _, output = self.subscribe(folder)
        env = self.env(EXAMPLE_MQTT_PASSWORD=self.secret)
        env.pop('LC_ALL')  # cron: no locale variables.
        start = time.monotonic()
        result = subprocess.run([sys.executable, '-B', str(TARGET), '--config', str(config), 'backup'], cwd=folder,
                                env=env, capture_output=True, text=True, timeout=600, start_new_session=True,
                                preexec_fn=lambda: os.close(0))
        duration = time.monotonic() - start
        time.sleep(1)
        logs = glob.glob(str(folder / 'log files' / '*'))
        self.assert_clean(result.stdout + result.stderr, *logs, *glob.glob(self.s['maildir'] + '/*'), output)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('WARNING', result.stderr)
        self.assertEqual(self.status(), 'Running')
        rows = self.messages(output)
        legacy = [p for t, r, p in rows if t == 'example/backup/legacy']
        self.assertEqual(legacy[-1]['status'], 'success')
        completion = [p for t, r, p in rows if t == 'example/backup/status']
        self.assertEqual(len(completion), 1)
        self.assertIs(completion[0]['success'], True)
        self.assertEqual(completion[0]['exit_code'], 0)
        self.assertEqual(completion[0]['name'], 'Sandbox æøå backup')
        device = f'{self.s["id"]}_sandbox'
        results = [p for t, r, p in rows if t == f'job-live/{device}/last_result']
        self.assertEqual(results[-1]['status'], 'success')
        self.assertEqual(results[-1]['progress_percent'], 100)
        discovery = {t for t, r, p in rows if t.startswith(f'homeassistant/sensor/job_live_{device}_')}
        self.assertEqual(len(discovery), 14)
        states = [p for t, r, p in rows if t == f'job-live/{device}/state']
        self.assertGreaterEqual(len(states), 2)
        events = [p['event'] for t, r, p in rows if t == f'job-live/{device}/events']
        self.assertEqual(events, ['started', 'completed'])
        retained = self.mosquitto_sub('-t', f'job-live/{device}/last_result', '-C', '1', '-W', '5',
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, _ = retained.communicate(timeout=20)
        self.assertEqual(json.loads(out)['status'], 'success')
        mails = [json.loads(Path(p).read_text()) for p in sorted(glob.glob(self.s['maildir'] + '/*.json'))]
        self.assertEqual(mails[-1]['subject'], f'[Incus] {self.s["vm"]} backup: SUCCESS')
        self.assertEqual(mails[-1]['recipients'], ['user@example.com'])
        self.assertLess(duration, 300)

    def test_09_cron_without_password_variable_explains(self):
        folder = self.run_dir()
        mqtt = dict(enabled=True, send_on_successful=True, host='127.0.0.1', port=self.s['mqtt_port'],
                    topic='example/backup/legacy', username=self.s['mqtt_user'], password_env='EXAMPLE_MQTT_PASSWORD')
        config = self.config(folder, mqtt=mqtt)
        backup = self.make_quick_backup()
        code, out, err = self.run_cli(folder, config, 'verify', str(backup))
        self.assertEqual(code, 0)
        self.assertIn('EXAMPLE_MQTT_PASSWORD', err)
        self.assertIn('not set', err)

    def make_quick_backup(self):
        folder = self.run_dir()
        code, out, err = self.run_cli(folder, self.config(folder, optimized_storage=False, include_custom_volumes=False), 'backup')
        self.assertEqual(code, 0, err)
        self.ensure_running()
        return self.backups(folder)[-1]

    def test_10_outside_failures_broker_down_and_silent(self):
        """Broker refused and broker that accepts TCP but never answers: bounded, nonfatal."""
        backup = self.make_quick_backup()
        silent = socket.socket()
        silent.bind(('127.0.0.1', 0))
        silent.listen(5)
        self.addCleanup(silent.close)
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        closed_port = closed.getsockname()[1]
        closed.close()
        for port in (closed_port, silent.getsockname()[1]):
            with self.subTest(port=port):
                folder = self.run_dir()
                mqtt = dict(enabled=True, send_on_successful=True, host='127.0.0.1', port=port, timeout=3,
                            broker_address='127.0.0.1', broker_port=port, MQTT_JSON_Status=True, SendMQTTOnSuccess=True,
                            LiveMQTTEnabled=True)
                start = time.monotonic()
                code, out, err = self.run_cli(folder, self.config(folder, mqtt=mqtt), 'verify', str(backup))
                self.assertEqual(code, 0, err)
                self.assertIn('WARNING', err)
                self.assertLess(time.monotonic() - start, 40)

    def test_11_concurrent_backups_same_destination(self):
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=False)
        first = self.cli(folder, config, 'backup', stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
        lines = self.wait_for_line(first.stdout, r"incus .* export \S+ '?/")
        code, out, err = self.run_cli(folder, config, 'backup')
        self.assertEqual(code, 1)
        self.assertIn('Another backup/restore is using this directory', err)
        first.wait(timeout=600)
        self.assertEqual(first.returncode, 0, ''.join(lines))
        self.assertEqual(len(self.backups(folder)), 1)
        self.assertEqual(self.status(), 'Running')

    def test_12_long_run_heartbeat_resources(self):
        """Hours of heartbeats compressed: resource use must stay flat (default 120 s at 1 s heartbeat)."""
        seconds = int(os.environ.get('INCUS_VM_BACKUP_SANDBOX_LONG_SECONDS', '120'))
        folder = self.run_dir()
        _, output = self.subscribe(folder)
        probe = folder / 'probe.py'
        probe.write_text(f'''
import json, os, sys, time
sys.path.insert(0, {str(PROJECT)!r})
from incus_vm_backup.mqtt_reporting import MQTTReporter
def sample():
    status = dict(line.split(':', 1) for line in open('/proc/self/status') if ':' in line)
    children = 0
    for p in os.listdir('/proc'):
        try:
            children += p.isdigit() and open(f'/proc/{{p}}/stat').read().rsplit(')', 1)[1].split()[1] == str(os.getpid())
        except OSError:
            pass
    return dict(rss=int(status['VmRSS'].split()[0]), threads=int(status['Threads']), fds=len(os.listdir('/proc/self/fd')), children=children)
settings = dict(MQTT_JSON_Status=False, LiveMQTTEnabled=True, LiveHeartbeatSeconds=1, broker_address='127.0.0.1',
                broker_port={self.s['mqtt_port']}, mqtt_username={self.s['mqtt_user']!r}, mqtt_password={self.secret!r},
                LiveDeviceID='{self.s["id"]}_long', LiveManufacturer='Incus VM Backup')
r = MQTTReporter('x.toml', job='long', settings=settings)
r.start(); time.sleep(5); first = sample(); end = time.monotonic() + {seconds}; i = 0
while time.monotonic() < end:
    i += 1; r.update(phase='Exporting', current_item=str(i), completed=0, total=1); time.sleep(0.5)
last = sample(); r.finish(0); print(json.dumps(dict(first=first, last=last)))
''', encoding='utf-8')
        result = subprocess.run([sys.executable, '-B', str(probe)], capture_output=True, text=True, timeout=seconds + 120)
        self.assert_clean(result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.strip().splitlines()[-1])
        first, last = report['first'], report['last']
        self.assertLess(last['rss'] - first['rss'], 8 * 1024, report)  # KiB
        self.assertLessEqual(last['threads'], first['threads'], report)
        self.assertLessEqual(last['fds'], first['fds'], report)
        self.assertLessEqual(last['children'], 1, report)  # At most the worker in flight.
        time.sleep(1)
        states = [p for t, r, p in self.messages(output) if t == f'job-live/{self.s["id"]}_long/state']
        self.assertGreater(len(states), seconds * 0.6)
        print(f'\nlong run: {len(states)} live updates in {seconds} s; {report}', file=sys.stderr)

    # ------------------------------------------------- 0.0.7: containers and host folders
    def ct_status(self, name=None):
        return self.status(name or self.s['ct'])

    def test_13_guide_layout_container_host_folder_roundtrip(self):
        """Unprivileged container on a dir pool, btrfs host-folder datastore, proxy; restore a copy elsewhere."""
        ct, sid = self.s['ct'], self.s['id']
        if self.ct_status() != 'Running':
            self.incus('start', ct)
        store = Path(self.s['datastore'])
        chunk = store / '.chunks' / '0a' / 'c1'
        chunk_sha = hashlib.sha256(chunk.read_bytes()).hexdigest()
        owner = os.stat(chunk).st_uid
        folder = self.run_dir()
        unit = folder / 'example.service'
        unit.write_text('[Unit]\nDescription=example\n')
        config = self.config(folder, vm=ct, optimized_storage=False, include_snapshots=False,
                             host_folder_copy='snapshot', extra_files=[str(unit)],
                             devices={'backup-data': 'data', 'web': 'config'})
        text = config.read_text().replace(f'vm = "{self.s["vm"]}"\n', '', 1)  # config() writes the sandbox VM first.
        config.write_text(text)
        code, out, err = self.run_cli(folder, config, 'backup', env=self.env(PATH='/usr/bin:/bin'))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.ct_status(), 'Running')
        self.assertLess(out.index(f'incus --force-local --project default start {ct}'), out.index('--create'))  # Copied after restart.
        backup = self.backups(folder)[-1]
        m = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual((m['instance_type'], m['folders'][0]['method']), ('container', 'snapshot-btrfs'))
        self.assertEqual(m['extra_files'][0]['path'], str(unit))
        self.assertFalse((Path(self.s['hostfs']) / '.incus-vm-backup-snapshots').exists())
        copy_name, target = f'{sid}-ctcopy', Path(self.s['hostfs']) / 'copy-datastore'
        self.addCleanup(shutil.rmtree, target, True)
        self.addCleanup(self.incus, 'delete', '--force', copy_name, check=False)
        listen = f'tcp:127.0.0.1:{self.s["web_port"]}'
        new_listen = f'tcp:127.0.0.1:{self.s["web_port"] + 1}'
        args = ['restore', str(backup), '--name', copy_name, '--map-pool', f'{self.s["dir_pool"]}={self.s["dir_pool2"]}',
                '--map-path', f'{store}={target}', '--map-listen', f'{listen}={new_listen}']
        code, out, err = self.run_cli(folder, config, *args, '--apply')
        self.assertEqual(code, 0, err)
        shown = self.incus('config', 'show', copy_name)
        self.assertIn(f'source: {target}', shown)
        self.assertIn(f'listen: {new_listen}', shown)
        self.assertEqual(json.loads(self.incus('list', '--format=json', copy_name))[0]['expanded_devices']['root']['pool'], self.s['dir_pool2'])
        base = int(self.incus('config', 'get', copy_name, 'volatile.idmap.base').strip())
        info = os.stat(target / '.chunks' / '0a' / 'c1')
        self.assertEqual((info.st_uid, info.st_gid), (base + 34, base + 34))
        self.assertNotEqual(info.st_uid, owner)
        self.assertEqual(hashlib.sha256((target / '.chunks' / '0a' / 'c1').read_bytes()).hexdigest(), chunk_sha)
        self.assertEqual(os.stat(chunk).st_uid, owner)  # Original untouched.
        self.incus('start', copy_name)
        inside = self.incus('exec', copy_name, '--user', '34', '--group', '34', '--', '/bin/busybox', 'sh', '-c',
                            'cat /mnt/datastore/marker && echo ok > /mnt/datastore/written && echo written')
        self.assertEqual(inside.split(), ['marker', 'written'])
        macs = [self.incus('config', 'get', n, 'volatile.eth0.hwaddr').strip() for n in (ct, copy_name)]
        self.assertNotEqual(macs[0], macs[1])
        self.assertEqual(self.ct_status(), 'Running')

    @unittest.skipUnless(os.environ.get('INCUS_VM_BACKUP_SANDBOX_ZFS') == '1', 'ZFS sandbox pool not requested')
    def test_14_zfs_host_folder_snapshot(self):
        """ZFS snapshot is created while stopped and always removed; zfs-fuse has no .zfs folder, so it falls back."""
        ct, pool = self.s['ct'], self.s['zfs_pool']
        mountpoint = subprocess.run(['zfs', 'get', '-H', '-o', 'value', 'mountpoint', f'{pool}/store'],
                                    capture_output=True, text=True, check=True).stdout.strip()
        zstore = Path(mountpoint) / 'datastore'
        zstore.mkdir(exist_ok=True)
        base = int(self.incus('config', 'get', ct, 'volatile.idmap.base').strip())
        os.chown(zstore, base + 34, base + 34)
        (zstore / 'z.txt').write_text('zfs data')
        self.incus('config', 'device', 'add', ct, 'zdata', 'disk', f'source={zstore}', 'path=/mnt/zdata')
        self.addCleanup(self.incus, 'config', 'device', 'remove', ct, 'zdata', check=False)
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=False, devices={'zdata': 'data', 'backup-data': 'config', 'web': 'config'})
        config.write_text(config.read_text().replace(f'vm = "{self.s["vm"]}"', f'vm = "{ct}"', 1))
        code, out, err = self.run_cli(folder, config, 'backup', env=self.env(PATH='/usr/bin:/bin'))
        self.assertEqual(code, 0, err)
        self.assertIn(f'zfs snapshot {pool}/store@incus-vm-backup-', out)
        self.assertIn(f'zfs destroy {pool}/store@incus-vm-backup-', out)
        snapshots = subprocess.run(['zfs', 'list', '-H', '-t', 'snapshot', '-o', 'name'], capture_output=True, text=True).stdout
        self.assertNotIn('incus-vm-backup-', snapshots)
        m = json.loads((self.backups(folder)[-1] / 'manifest.json').read_text(encoding='utf-8'))
        method = [f['method'] for f in m['folders'] if f['device'] == 'zdata'][0]
        readable = os.path.isdir(Path(mountpoint) / '.zfs')
        self.assertEqual(method, 'snapshot-zfs' if readable else 'stopped')
        self.assertEqual(self.ct_status(), 'Running')

    def test_15_vm_volume_restore_copy_into_other_pool(self):
        """VM with an Incus custom volume: restore a copy under a new name with the volume in another pool."""
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=False, include_snapshots=False)
        code, out, err = self.run_cli(folder, config, 'backup')
        self.assertEqual(code, 0, err)
        backup = self.backups(folder)[-1]
        copy_name = f'{self.s["id"]}-vmcopy'
        self.addCleanup(self.incus, 'storage', 'volume', 'delete', self.s['data_pool2'], self.s['volume'], check=False)
        self.addCleanup(self.incus, 'delete', '--force', copy_name, check=False)
        code, out, err = self.run_cli(folder, config, 'restore', str(backup), '--apply', '--name', copy_name,
                                      '--map-pool', f'{self.s["data_pool"]}={self.s["data_pool2"]}')
        self.assertEqual(code, 0, err)
        device = json.loads(self.incus('list', '--format=json', copy_name))[0]['expanded_devices']['data']
        self.assertEqual(device['pool'], self.s['data_pool2'])
        self.incus('start', copy_name)
        self.assertEqual(self.incus('exec', copy_name, '--', '/bin/busybox', 'sha256sum', '/data/blob').split()[0], self.blob_sha)
        self.assertEqual(self.status(), 'Running')

    # ----------------------------------------- 0.0.8: volume snapshot-then-export, compression
    def leftover_temporaries(self):
        pool, vol = self.s['data_pool'], self.s['volume']
        names = [v['name'] for v in json.loads(self.incus('storage', 'volume', 'list', pool, '--format=json'))]
        return [n for n in names if '-ivbtmp-' in n or (n.startswith(vol + '/') and 'incus-vm-backup-' in n)]

    @unittest.skipUnless(shutil.which('zstd'), 'zstd not installed on the Incus host')
    def test_16_volume_snapshot_copy_with_zstd_and_restore(self):
        """The VM runs again before its data volume is exported; zstd archives; remapped restore reads zstd."""
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=True, include_snapshots=False, volume_copy='snapshot', compression='zstd')
        code, out, err = self.run_cli(folder, config, 'backup')
        self.assertEqual(code, 0, err)
        start = out.index(f'incus --force-local --project default start {self.s["vm"]}')
        self.assertLess(out.index('storage volume snapshot create'), start)
        self.assertLess(start, out.index('storage volume export'))
        self.assertEqual(self.leftover_temporaries(), [])
        backup = self.backups(folder)[-1]
        for archive in ('instance.tar.gz', 'volume-0.tar.gz'):
            self.assertEqual((backup / archive).read_bytes()[:4], b'\x28\xb5\x2f\xfd', archive)  # zstd
        m = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(m['volumes'][0]['method'], 'snapshot')
        copy_name = f'{self.s["id"]}-vmzcopy'
        self.addCleanup(self.incus, 'storage', 'volume', 'delete', self.s['data_pool2'], self.s['volume'], check=False)
        self.addCleanup(self.incus, 'delete', '--force', copy_name, check=False)
        code, out, err = self.run_cli(folder, config, 'restore', str(backup), '--apply', '--name', copy_name,
                                      '--map-pool', f'{self.s["data_pool"]}={self.s["data_pool2"]}')
        self.assertEqual(code, 0, err)
        self.incus('start', copy_name)
        self.assertEqual(self.incus('exec', copy_name, '--', '/bin/busybox', 'sha256sum', '/data/blob').split()[0], self.blob_sha)

    def test_17_interrupted_volume_copy_export_cleans_up(self):
        """SIGTERM while the temporary copy is exported: VM running, copy and snapshot removed."""
        self.ensure_running()
        folder = self.run_dir()
        config = self.config(folder, optimized_storage=False, include_snapshots=False, volume_copy='snapshot', compression='gzip')  # slow enough to interrupt
        process = self.cli(folder, config, 'backup', stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
        lines = self.wait_for_line(process.stdout, r'storage volume export .*-ivbtmp-')
        time.sleep(1.5)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=300)
        time.sleep(1)
        output = ''.join(lines)
        self.assert_clean(output)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(self.status(), 'Running')
        self.assertEqual(self.leftover_temporaries(), [], output)
        self.assertTrue(self.backups(folder)[-1].name.endswith('.partial'))
        # Incus finishes its (non-cancellable) operation in the background; wait so later tests start clean.
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and '"Running"' in subprocess.run(
                [self.s['real_incus'], 'query', '/1.0/operations?recursion=1'], capture_output=True, text=True).stdout:
            time.sleep(1)


if __name__ == '__main__':
    unittest.main()
