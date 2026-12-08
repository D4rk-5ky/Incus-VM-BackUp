#!/usr/bin/env python3
"""Local Incus VM or container export/import with a checksummed recovery directory."""
import argparse
import socket
import ssl
import threading
from email.message import EmailMessage
import datetime as dt
import fcntl
import hashlib
import shutil
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
import tomllib
import tempfile
import urllib.parse
import host_folders
from mqtt_reporting import MQTTReporter
from contextlib import contextmanager, redirect_stdout, redirect_stderr, ExitStack

VERSION = '0.0.8'
_LOG_FILES = None
_REPORTER = None
_REPORT_WARNING = False
_SAFE_STDERR = None


class ReportedError(RuntimeError):
    """An error whose message was written by this program and is safe to show in warnings."""


def fail(message):
    raise RuntimeError(message)


def emergency(message):
    """Best-effort console warning that can never raise during cleanup."""
    try:
        print(message, file=_SAFE_STDERR or sys.__stderr__, flush=True)
    except Exception:
        pass


class SafeConsole:
    """Console stream that survives a closed pipe, terminal hangup or unencodable text.

    A lost console (EPIPE, EIO) must not abort the restart of a stopped VM. After the
    first failure the console file descriptor is pointed at /dev/null, so Python and
    later child processes keep running instead of failing or receiving SIGPIPE.
    """

    def __init__(self, stream):
        # A missing console (no file descriptor 1 or 2) behaves like a lost one.
        self.stream, self.broken = stream, stream is None

    def _lost(self):
        self.broken = True
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, self.stream.fileno())
            finally:
                os.close(null)
        except Exception:
            pass

    def write(self, value):
        if self.broken:
            return len(value)
        try:
            return self.stream.write(value)
        except UnicodeEncodeError:
            encoding = self.stream.encoding or 'ascii'
            try:
                return self.stream.write(value.encode(encoding, 'backslashreplace').decode(encoding))
            except OSError:
                self._lost()
        except OSError:
            self._lost()
        return len(value)

    def flush(self):
        if self.broken:
            return
        try:
            self.stream.flush()
        except OSError:
            self._lost()

    def __getattr__(self, attribute):
        return getattr(self.stream, attribute)


def _interrupt(signum, _frame):
    if signum == signal.SIGHUP:
        # A lost terminal can deliver SIGHUP more than once (kernel and shell); a repeat
        # carries no new intent and must not interrupt the cleanup that restarts the VM.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    raise KeyboardInterrupt()


def install_signal_handlers():
    """SIGTERM and SIGHUP follow the Ctrl-C cleanup path; an ignored SIGHUP (nohup) stays ignored."""
    signal.signal(signal.SIGTERM, _interrupt)
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _interrupt)


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value) or value in ('.', '..'):
        fail(f'Unsupported resource name: {value!r}')
    return value


def run(*args, capture=False, data=None, project=True):
    # `incus query` rejects --project; its callers put project=default in the URL instead.
    command = ['incus', '--force-local', *(['--project', 'default'] if project else []), *args]
    return execute(command, capture=capture, data=data)


def execute(command, capture=False, data=None):
    """Run a command list (no shell): printed, logged, empty stdin, UTF-8 output, exit status checked."""
    print('+ ' + shlex.join(command), flush=True)
    # Preserve captured JSON/YAML for callers; do not duplicate sensitive config in logs.
    out, err = _LOG_FILES or (None, None)
    # Capture child diagnostics only for an active HA report, using disk rather than unbounded RAM.
    scratch = None
    if _REPORTER is not None:
        try:
            scratch = tempfile.TemporaryFile()
        except OSError:
            pass  # Reporting must not block Incus.
    try:
        # Incus create/edit commands read YAML from stdin whenever it is not a terminal, so an
        # inherited open pipe could hang them or be parsed as settings: give them /dev/null.
        stdin = {'input': data} if data is not None else {'stdin': subprocess.DEVNULL}
        # Incus always writes UTF-8; never decode it with a non-UTF-8 locale codec.
        result = subprocess.run(command, encoding='utf-8', errors='replace', **stdin,
                                stdout=subprocess.PIPE if capture else out,
                                stderr=scratch if scratch is not None else err, check=True)
    except FileNotFoundError as exc:
        if exc.filename != command[0]:
            raise
        fail(f'{command[0]} command not found in PATH; scheduled jobs use a short PATH, so set PATH in the cron entry or service')
    finally:
        if scratch is not None:
            try:
                scratch.seek(0, os.SEEK_END)
                scratch.seek(max(0, scratch.tell() - 4000))
                report_call('append_stderr', scratch.read())
                scratch.seek(0)
                for block in iter(lambda: scratch.read(65536), b''):
                    (err or sys.stderr).write(block.decode('utf-8', errors='replace'))
                (err or sys.stderr).flush()
            except Exception:
                emergency('WARNING: Could not capture MQTT diagnostics.')
            finally:
                scratch.close()
    return result.stdout if capture else None


def listing(*args):
    return json.loads(run(*args, '--format=json', capture=True))


def indexed(items):
    return {item['name']: item for item in items}


INSTANCE_TYPES = ('virtual-machine', 'container')


def instance(vm):
    item = indexed(listing('list')).get(vm)
    if not item or item.get('type') not in INSTANCE_TYPES:
        fail(f'{vm}: VM or container not found in local default project')
    return item


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def load_config(path):
    raw = path.read_bytes()
    if raw.startswith(b'\xef\xbb\xbf'):
        # Some Windows editors add a byte-order mark; TOML forbids it and tomllib's message is cryptic.
        fail(f'{path} starts with a UTF-8 byte-order mark (BOM), which TOML does not allow; '
             'save it as UTF-8 without BOM, for example: sed -i "1s/^\\xEF\\xBB\\xBF//" FILE')
    try:
        cfg = tomllib.loads(raw.decode('utf-8'))
    except UnicodeDecodeError:
        fail(f'{path} is not valid UTF-8 text; TOML files must be UTF-8')
    except tomllib.TOMLDecodeError as exc:
        fail(f'Invalid TOML in {path}: {exc}')
    allowed = {'vm', 'backup_directory', 'optimized_storage', 'include_snapshots', 'include_custom_volumes', 'allow_external_devices', 'shutdown_timeout', 'start_after_restore', 'logs_path', 'host_folder_copy', 'volume_copy', 'compression', 'extra_files', 'devices', 'postfix', 'mqtt'}
    if set(cfg) - allowed:
        fail(f'Unknown TOML keys: {set(cfg) - allowed}')
    for key in ('vm', 'backup_directory'):
        if key not in cfg:
            fail(f'Missing required setting: {key}')
    cfg['vm'] = name(cfg['vm'])
    root = Path(cfg['backup_directory']).expanduser()
    if not root.is_absolute():
        fail('backup_directory must be an absolute path')
    cfg['backup_directory'] = root.resolve()
    for key, default in [('optimized_storage', True), ('include_snapshots', True), ('include_custom_volumes', True), ('allow_external_devices', False), ('start_after_restore', False)]:
        cfg.setdefault(key, default)
        if type(cfg[key]) is not bool:
            fail(f'{key} must be true or false')
    cfg.setdefault('shutdown_timeout', 300)
    if type(cfg['shutdown_timeout']) is not int or cfg['shutdown_timeout'] < 1:
        fail('shutdown_timeout must be a positive integer')
    configure_devices(cfg)
    configure_notifications(cfg)
    return cfg


def configure_devices(cfg):
    """Validate per-device choices, extra host files and the host folder copy method."""
    devices = cfg.setdefault('devices', {})
    if not isinstance(devices, dict):
        fail('[devices] must be a table of DEVICE = "data" or "config"')
    for device, mode in devices.items():
        name(device)
        if mode not in ('data', 'config'):
            fail(f'devices.{device} must be "data" or "config"')
    cfg.setdefault('host_folder_copy', 'snapshot')
    if cfg['host_folder_copy'] not in ('snapshot', 'stopped'):
        fail('host_folder_copy must be "snapshot" or "stopped"')
    cfg.setdefault('volume_copy', 'stopped')  # Default keeps the behaviour of earlier releases.
    if cfg['volume_copy'] not in ('snapshot', 'stopped'):
        fail('volume_copy must be "snapshot" or "stopped"')
    cfg.setdefault('compression', '')
    # Incus accepts "none" or a compressor command on the server, optionally with arguments.
    if not isinstance(cfg['compression'], str) or (cfg['compression'] and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._=-]{0,63}', cfg['compression'])):
        fail('compression must be empty (Incus server default), "none", or a compressor such as "zstd" or "zstd -T0"')
    files = cfg.setdefault('extra_files', [])
    if not isinstance(files, list) or not all(isinstance(f, str) and Path(f).is_absolute() for f in files):
        fail('extra_files must be a list of absolute file paths')


def configure_notifications(cfg):
    """Validate optional settings without importing optional dependencies."""
    path = cfg.setdefault('logs_path', '')
    if not isinstance(path, str) or (path and not Path(path).expanduser().is_absolute()):
        fail('logs_path must be empty or an absolute directory path')
    defaults = {
        'postfix': {'enabled': False, 'send_on_successful': False, 'sendmail_path': '/usr/sbin/sendmail',
                    'sender': 'root@localhost', 'recipients': [], 'timeout': 30},
        'mqtt': {'enabled': False, 'send_on_successful': False, 'host': 'localhost', 'port': 1883,
                 'topic': 'incus/vm-backup/status', 'username': '', 'password': '', 'password_env': '',
                 'tls': False, 'ca_file': '', 'qos': 1, 'retain': False, 'timeout': 15,
                 'broker_address': 'localhost', 'broker_port': 1883, 'mqtt_username': '', 'mqtt_password': '',
                 'MQTTTLS': False, 'MQTT_JSON_Status': False,
                 'mqtt_json_topic': 'homeassistant/Incus-VM-Backup/pbs-vm/status', 'SendMQTTOnSuccess': False,
                 'LiveMQTTEnabled': False, 'LiveMQTTDiscovery': True, 'LiveBackupName': '',
                 'LiveManufacturer': 'Incus VM Backup', 'LiveHeartbeatSeconds': 60,
                 'LiveNotifyStart': False, 'LiveNotifySuccess': True, 'LiveNotifyFailure': True,
                 'LiveDeviceID': ''},
    }
    for section, values in defaults.items():
        table = cfg.setdefault(section, {})
        if not isinstance(table, dict) or set(table) - set(values):
            fail(f'Invalid or unknown settings in [{section}]')
        for key, default in values.items():
            value = table.setdefault(key, default)
            if type(value) is not type(default) and not (section == 'mqtt' and key == 'LiveHeartbeatSeconds' and type(value) is float):
                fail(f'{section}.{key} must have type {type(default).__name__}')
        if table['timeout'] < 1:
            fail(f'{section}.timeout must be positive')
    mail = cfg['postfix']
    if mail['enabled']:
        if not Path(mail['sendmail_path']).is_absolute():
            fail('postfix.sendmail_path must be absolute')
        for addr in [mail['sender'], *mail['recipients']]:
            if not isinstance(addr, str) or not re.fullmatch(r'[^\s@,<>\x00-\x1f]+@[^\s@,<>\x00-\x1f]+', addr) or addr.startswith('-'):
                fail('Postfix addresses must be plain email addresses')
        if not mail['recipients']:
            fail('postfix.recipients must contain at least one address')
    mqtt = cfg['mqtt']
    if mqtt['enabled']:
        if not mqtt['host'] or not 1 <= mqtt['port'] <= 65535 or mqtt['qos'] not in (0, 1, 2):
            fail('Invalid MQTT host, port or QoS')
        if not mqtt['topic'] or any(c in mqtt['topic'] for c in ('#', '+', '\x00')):
            fail('mqtt.topic must be a valid publish topic (no wildcards)')
        if mqtt['password'] and mqtt['password_env']:
            fail('Set mqtt.password or mqtt.password_env, not both')
        if (mqtt['password'] or mqtt['password_env']) and not mqtt['username']:
            fail('MQTT password requires a username')
        if mqtt['ca_file'] and not mqtt['tls']:
            fail('mqtt.ca_file requires tls=true')

    if mqtt['MQTT_JSON_Status'] or mqtt['LiveMQTTEnabled']:
        if mqtt['enabled'] and mqtt['MQTT_JSON_Status'] and mqtt['topic'] == mqtt['mqtt_json_topic']:
            fail('Legacy and HA completion topics must differ; disable legacy MQTT or use distinct topics')
        # Validate template settings before any Incus mutation; no broker connection is made.
        ha_reporter(cfg, Path('config.toml'), 'backup')


def ha_reporter(cfg, config_path, action):
    """Build a template reporter with a stable per-VM/per-operation identity."""
    if not cfg:
        return None
    settings = dict(cfg['mqtt'])
    if not (settings['MQTT_JSON_Status'] or settings['LiveMQTTEnabled']):
        return None
    display = settings['LiveBackupName'] or cfg['vm']
    if action != 'backup':
        display += ' — ' + action
    if settings['LiveDeviceID']:
        if action != 'backup':
            suffix = '_' + action.replace('-', '_')
            settings['LiveDeviceID'] = settings['LiveDeviceID'][:80-len(suffix)] + suffix
    else:
        settings.pop('LiveDeviceID')
    return MQTTReporter(config_path, settings=settings, job=f"incus-vm-backup:{cfg['vm']}:{action}",
                        name=display, dry_run=action == 'restore-preflight')


def report_call(method, *args, **kwargs):
    """Keep a reporting problem separate from an Incus operation or cleanup."""
    if _REPORTER is not None:
        try:
            return getattr(_REPORTER, method)(*args, **kwargs)
        except Exception as exc:
            print(f'WARNING: HA MQTT {method} failed ({type(exc).__name__}).', file=sys.stderr, flush=True)


def progress(phase, current_item='', **counts):
    report_call('update', phase=phase, current_item=current_item, **counts)


def report_warning():
    global _REPORT_WARNING
    _REPORT_WARNING = True


def finish_ha(cfg, action, success, detail, logs, reporter):
    """Send typed completion and terminal live state without changing operation result."""
    if reporter is None:
        return
    try:
        if action == 'restore-preflight' and success:
            reporter.completion_enabled = False
        extras = {'version': VERSION, 'vm': cfg['vm'], 'action': action, 'message': detail}
        if logs:
            extras.update(log=str(logs[0]), error_log=str(logs[1]))
        reporter.finish(0 if success else 1, error='' if success else detail,
                        warning=_REPORT_WARNING, details=extras)
        for channel, result in reporter.last_delivery.items():
            if result == 'failed':
                print(f'WARNING: HA MQTT {channel} delivery failed.', file=sys.stderr, flush=True)
    except Exception as exc:
        print(f'WARNING: HA MQTT finish failed ({type(exc).__name__}).', file=sys.stderr, flush=True)
    finally:
        reporter.close()


class Tee:
    def __init__(self, console, logfile):
        self.console, self.logfile = console, logfile
        self.failed = False

    def _record(self, value=None):
        if self.failed:
            return
        try:
            if value is not None:
                self.logfile.write(value)
            self.logfile.flush()
        except OSError:
            self.failed = True
            # A logging failure must not prevent VM restart/cleanup.
            emergency('WARNING: Unable to write disk log; continuing operation.')

    def write(self, value):
        self._record(value)
        return self.console.write(value)

    def flush(self):
        self._record()
        self.console.flush()


@contextmanager
def operation_logs(cfg, action):
    global _LOG_FILES
    if not cfg or not cfg['logs_path']:
        yield None
        return
    folder = Path(cfg['logs_path']).expanduser()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    base = folder / f"{cfg['vm']}-{action}-{stamp}-{os.getpid()}"
    log, err = Path(str(base) + '.log'), Path(str(base) + '.err')
    with log.open('x', encoding='utf-8', buffering=1) as out, err.open('x', encoding='utf-8', buffering=1) as errors:
        _LOG_FILES = (out, errors)
        try:
            with redirect_stdout(Tee(sys.stdout, out)), redirect_stderr(Tee(sys.stderr, errors)):
                print(f'Log: {log}\nError log: {err}', flush=True)
                yield (log, err)
        finally:
            _LOG_FILES = None


def send_postfix(settings, event):
    msg = EmailMessage()
    msg['From'] = settings['sender']
    msg['To'] = ', '.join(settings['recipients'])
    msg['Subject'] = f"[Incus] {event['vm']} {event['action']}: {event['status'].upper()}"
    msg.set_content(json.dumps(event, indent=2, ensure_ascii=False))
    subprocess.run([settings['sendmail_path'], '-oi', '-t', '-f', settings['sender']],
                   input=msg.as_bytes(), capture_output=True, timeout=settings['timeout'], check=True)


def send_mqtt(settings, event):
    try:
        import paho.mqtt.client as mqtt
    except ImportError as exc:
        raise ReportedError('legacy MQTT requires paho-mqtt 2.x (python3-paho-mqtt) for this Python interpreter') from exc
    if not hasattr(mqtt, 'CallbackAPIVersion'):
        raise ReportedError('legacy MQTT requires paho-mqtt 2.x; an older 1.x version is installed')
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    client.connect_timeout = settings['timeout']
    if settings['username']:
        password = settings['password']
        if settings['password_env']:
            password = os.environ.get(settings['password_env'])
            if password is None:
                # Typical under cron/systemd, which do not inherit a login shell's environment.
                raise ReportedError(f"environment variable {settings['password_env']} (mqtt.password_env) is not set "
                                    'in this process; set it in the scheduler or service environment')
        client.username_pw_set(settings['username'], password)
    if settings['tls']:
        client.tls_set_context(ssl.create_default_context(cafile=settings['ca_file'] or None))
    connected = threading.Event()
    accepted = []

    def on_connect(_client, _userdata, _flags, reason_code, _properties):
        accepted.append(not reason_code.is_failure)
        connected.set()

    client.on_connect = on_connect
    if client.connect(settings['host'], settings['port'], keepalive=30) != mqtt.MQTT_ERR_SUCCESS:
        fail('MQTT connection failed')
    client.loop_start()
    try:
        if not connected.wait(settings['timeout']) or not accepted[0]:
            fail('MQTT broker did not accept the connection')
        info = client.publish(settings['topic'], json.dumps(event), qos=settings['qos'], retain=settings['retain'])
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            fail(f'MQTT publish failed (code {info.rc})')
        info.wait_for_publish(timeout=settings['timeout'])
        if not info.is_published():
            fail('MQTT publish was not confirmed before timeout')
    finally:
        try:
            client.disconnect()
        finally:
            client.loop_stop()


def notify(cfg, action, success, detail, logs=None, preflight=False):
    if not cfg:
        return
    event = {'version': VERSION, 'host': socket.gethostname(), 'vm': cfg['vm'],
             'action': action, 'status': 'success' if success else 'error',
             'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(), 'message': detail}
    if logs:
        event.update(log=str(logs[0]), error_log=str(logs[1]))
    for section, send in [('postfix', send_postfix), ('mqtt', send_mqtt)]:
        settings = cfg[section]
        if not settings['enabled'] or (success and (preflight or not settings['send_on_successful'])):
            continue
        try:
            send(settings, event)
            print(f'{section}: notification submitted', flush=True)
        except ReportedError as exc:
            # Our own message: no third-party text, so it is safe to show.
            print(f'WARNING: {section} notification failed: {exc}', file=sys.stderr, flush=True)
        except Exception as exc:
            # A failed notification must not change the result of a completed export/import.
            # Do not echo third-party error text, which may contain secrets.
            print(f'WARNING: {section} notification failed ({type(exc).__name__}); check integration settings.', file=sys.stderr, flush=True)


@contextmanager
def lock(root):
    # Require an existing directory: avoids silently backing up onto the OS disk.
    if not root.is_dir():
        fail(f'Backup directory must already exist: {root}')
    with (root / '.incus-vm-backup.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail('Another backup/restore is using this directory')
        yield


def flags(cfg, volume=False):
    result = []
    if cfg['optimized_storage']:
        result.append('--optimized-storage')
    if not cfg['include_snapshots']:
        result.append('--volume-only' if volume else '--instance-only')
    if cfg.get('compression'):
        result += ['--compression', cfg['compression']]
    return result


VOLUME_SNAPSHOT_PREFIX = 'incus-vm-backup-'
TEMPORARY_VOLUME_MARKER = '-ivbtmp-'
SNAPSHOT_COPY_DRIVERS = ('zfs', 'btrfs')


def remove_volume_temporaries(temporaries, volume_snapshots):
    """Delete the temporary volume copies, then the volume snapshots, this run created (exact names)."""
    pending = [('volume', t) for t in temporaries] + [('snapshot', v) for v in volume_snapshots]

    def command(kind, item):
        if kind == 'volume':
            return f'incus storage volume delete {item[0]} {item[1]}'
        return f'incus storage volume snapshot delete {item[0]} {item[1]} {item[2]}'

    while pending:
        kind, item = pending.pop(0)
        try:
            if kind == 'volume':
                pool, temporary = item
                if TEMPORARY_VOLUME_MARKER not in temporary:
                    raise RuntimeError(f'refusing to delete unexpected volume {temporary!r}')
                deadline = time.monotonic() + 10  # An interrupted copy may still be completing on the server.
                while not any(v['name'] == temporary and v['type'] == 'custom' for v in listing('storage', 'volume', 'list', pool)):
                    if time.monotonic() > deadline:
                        break
                    time.sleep(1)
                else:
                    try:
                        run('storage', 'volume', 'delete', pool, temporary)
                    except subprocess.CalledProcessError:
                        time.sleep(2)
                        run('storage', 'volume', 'delete', pool, temporary)
            else:
                pool, volume, snapshot = item
                if not snapshot.startswith(VOLUME_SNAPSHOT_PREFIX):
                    raise RuntimeError(f'refusing to delete unexpected snapshot {snapshot!r}')
                try:
                    run('storage', 'volume', 'snapshot', 'delete', pool, volume, snapshot)
                except subprocess.CalledProcessError:
                    time.sleep(2)
                    run('storage', 'volume', 'snapshot', 'delete', pool, volume, snapshot)
        except KeyboardInterrupt:
            for left_kind, left in [(kind, item)] + pending:
                report_warning()
                emergency(f'WARNING: Temporary Incus {left_kind} not removed; remove it with: {command(left_kind, left)}')
            raise
        except Exception as exc:
            report_warning()
            emergency(f'WARNING: Could not remove temporary Incus {kind} ({type(exc).__name__}); '
                      f'remove it after checking: {command(kind, item)}')


def discover(vm, item):
    """Classify the instance's expanded devices.

    Returns the root pool, all pools, custom volumes (with the devices using them), host
    folders (disk devices whose source is an existing absolute host directory), managed
    networks, and other external devices (unmanaged NICs, passthrough, proxy, other disks).
    """
    devices = item.get('expanded_devices')
    if not isinstance(devices, dict):
        fail('Incus list did not provide expanded_devices')
    roots = [d.get('pool') for d in devices.values() if d.get('type') == 'disk' and d.get('path') == '/']
    if len(roots) != 1 or not roots[0]:
        fail('Could not identify exactly one managed root disk')
    root = name(roots[0])
    pools, volumes, folders, external, managed = {root}, {}, [], [], set()
    networks = indexed(listing('network', 'list'))
    for device, d in sorted(devices.items()):
        if d.get('type') == 'disk' and d.get('path') != '/':
            pool, source = d.get('pool'), d.get('source')
            if pool and source and not source.startswith('/'):
                pool = name(pool)
                volumes.setdefault((pool, name(source.removeprefix('custom/'))), []).append(name(device))
                pools.add(pool)
            elif not pool and isinstance(source, str) and source.startswith('/') and os.path.isdir(source):
                folders.append({'device': name(device), 'settings': d})
            else:
                external.append({'device': device, 'settings': d})
        elif d.get('type') == 'nic':
            network = d.get('network') or d.get('parent')
            if network and networks.get(network, {}).get('managed'):
                managed.add(name(network))
            else:
                external.append({'device': device, 'settings': d})
        elif d.get('type') in ('unix-char', 'unix-block', 'unix-hotplug', 'usb', 'gpu', 'pci', 'infiniband', 'tpm', 'proxy'):
            # Record host dependencies; TPM state is not independently exported here.
            external.append({'device': device, 'settings': d})
    return {'root_pool': root, 'pools': sorted(pools), 'volumes': dict(sorted(volumes.items())),
            'folders': folders, 'networks': sorted(managed), 'external': external}


def classify_devices(cfg, vm, item, found):
    """Apply [devices] choices: per-volume mode, host folders to save, and acknowledged external devices."""
    devices, listed = item['expanded_devices'], cfg['devices']
    unknown = sorted(set(listed) - set(devices))
    if unknown:
        fail(f'[devices] names devices that {vm} does not have: {unknown}')
    for device in listed:
        if devices[device].get('type') == 'disk' and devices[device].get('path') == '/':
            fail(f'[devices] {device}: the root disk is always exported; remove it from [devices]')
    volume_modes = {}
    for key, users in found['volumes'].items():
        modes = {listed[d] for d in users if d in listed}
        if len(modes) > 1:
            fail(f'[devices] gives conflicting choices for volume {key[0]}/{key[1]} used by {users}')
        volume_modes[key] = modes.pop() if modes else ('data' if cfg['include_custom_volumes'] else 'config')
    folders, external = [], []
    for f in found['folders']:
        mode = listed.get(f['device'])
        if mode is None:  # Unlisted host folders keep the previous "external" behaviour.
            external.append(dict(f, acknowledged=False))
        else:
            folders.append(dict(f, mode=mode))
    for x in found['external']:
        mode = listed.get(x['device'])
        if mode == 'data':
            fail(f'[devices] {x["device"]}: only Incus custom volumes and host folders can be saved with "data"')
        external.append(dict(x, acknowledged=mode == 'config'))
    return volume_modes, folders, external


def check_folders(cfg, vm, folders):
    """Resolve host folders, record their owner, and refuse unsafe data copies before anything stops."""
    data = [f for f in folders if f['mode'] == 'data']
    if data and os.geteuid() != 0:
        fail('Saving host folder data requires root (files keep their numeric owners)')
    others = json.loads(run('list', '--all-projects', '--format=json', capture=True, project=False)) if data else []
    root = str(cfg['backup_directory'])
    for f in folders:
        f['resolved'] = os.path.realpath(f['settings']['source'])
        f['owner'] = host_folders.folder_facts(f['resolved'])
        if f['mode'] != 'data':
            continue
        src = f['resolved']
        if host_folders.inside(root, src) or host_folders.inside(src, root):
            fail(f'{f["device"]}: host folder {src} and backup_directory overlap')
        nested = host_folders.submounts(src)
        if nested:
            fail(f'{f["device"]}: other filesystems are mounted below {src} ({nested}); they would be skipped. '
                 'Attach them as separate devices or set the device to "config"')
        users = []
        for other in others:
            if (other['name'], other.get('project', 'default')) == (vm, 'default'):
                continue
            for d in (other.get('expanded_devices') or {}).values():
                source = d.get('source')
                if d.get('type') == 'disk' and isinstance(source, str) and source.startswith('/') and (
                        host_folders.inside(os.path.realpath(source), src) or host_folders.inside(src, os.path.realpath(source))):
                    users.append(f"{other['name']} (project {other.get('project', 'default')})")
        if users:
            fail(f'Shared host folder {src} is also attached to: {sorted(set(users))}')


def copy_folder(f, source, partial, count):
    progress('Copying host folder', f['device'], completed=count)
    try:
        host_folders.archive_folder(source, str(partial / f['archive']), execute)
    except BaseException:
        report_call('record_dataset', 'failure', source=f['resolved'], destination=f['archive'], reason='Copy failed or interrupted')
        raise
    report_call('record_dataset', 'success', source=f['resolved'], destination=f['archive'])


def remove_snapshots(snapshots):
    """Remove the temporary host snapshots this run created; report any that remain."""
    pending = list(snapshots)
    while pending:
        plan = pending.pop(0)
        try:
            try:
                host_folders.destroy_snapshot(plan, execute)
            except subprocess.CalledProcessError:
                time.sleep(2)  # A just-finished reader can keep a snapshot busy briefly.
                host_folders.destroy_snapshot(plan, execute)
        except KeyboardInterrupt:
            for left in [plan] + pending:
                report_warning()
                emergency(f'WARNING: Temporary snapshot not removed; remove it with: {host_folders.removal_command(left)}')
            raise
        except Exception as exc:
            report_warning()
            emergency(f'WARNING: Could not remove temporary snapshot ({type(exc).__name__}); '
                      f'remove it after checking: {host_folders.removal_command(plan)}')


def api_reference(url):
    """Split an Incus used_by URL into (kind, name, project); project defaults to 'default'."""
    parts = urllib.parse.urlsplit(url)
    segments = parts.path.strip('/').split('/')
    project = urllib.parse.parse_qs(parts.query).get('project', ['default'])[0]
    if len(segments) < 3:
        return '', '', project
    return segments[1], urllib.parse.unquote(segments[2]), project


def other_volume_users(vm, used_by, profile_data):
    """Return references to instances other than this VM that use a custom volume.

    Incus lists a profile, not the instances behind it, when a volume is attached through a
    profile; follow default-project profiles to their instances (any project). A profile in
    another project cannot be inspected through the default project, so treat it as shared.
    """
    def other(ref):
        kind, ident, project = api_reference(ref)
        return kind == 'instances' and (ident, project) != (vm, 'default')

    others = []
    for url in used_by or []:
        kind, ident, project = api_reference(url)
        if kind == 'instances' and other(url):
            others.append(url)
        elif kind == 'profiles':
            profile = profile_data.get(ident) if project == 'default' else None
            if profile is None:
                others.append(url)
            else:
                others.extend(f'{url} -> {ref}' for ref in profile.get('used_by') or [] if other(ref))
    return others


def server_backups_since(path, started):
    """List Incus server-side backups under an API path created at or after `started` (UTC)."""
    found = []
    for item in json.loads(run('query', f'{path}?recursion=1&project=default', capture=True, project=False)):
        created = str(item.get('created_at', ''))
        stamp = re.sub(r'(\.\d{6})\d+', r'\1', created).replace('Z', '+00:00')
        if dt.datetime.fromisoformat(stamp) >= started - dt.timedelta(seconds=5):
            found.append((f"{path}/{item['name']}", item.get('expires_at', 'unknown')))
    return found


def warn_server_backups(path, started):
    """After a failed/interrupted export, report Incus's staged backup left on the host disk.

    Incus builds the complete export archive on the server first (by default under
    /var/lib/incus/backups, or storage.backups_volume) and the incus client deletes it only
    after a finished download. A killed client leaves it in place until it expires (24 h).
    This is reported, not deleted: the backup belongs to Incus and may still be in use.
    """
    try:
        leftovers = server_backups_since(path, started)
    except Exception as exc:
        emergency(f'WARNING: Could not check for a leftover Incus server-side backup under {path} ({type(exc).__name__}).')
        return
    for backup_url, expires in leftovers:
        report_warning()
        emergency(f'WARNING: Incus still holds a server-side export backup from this run: {backup_url} '
                  f'(expires {expires}). It occupies host disk space (default /var/lib/incus/backups) until then. '
                  f'After checking that no export is running, remove it with: incus query -X DELETE {shlex.quote(backup_url)}')


def wait_until_stopped(vm, timeout):
    """Poll an interrupted stop that Incus is still completing; return the last status."""
    deadline = time.monotonic() + timeout
    status = instance(vm)['status'].lower()
    while status != 'stopped' and time.monotonic() < deadline:
        time.sleep(1)
        status = instance(vm)['status'].lower()
    return status


def backup(cfg):
    vm, root = cfg['vm'], cfg['backup_directory']
    progress('Discovering instance and dependencies', vm)
    item = instance(vm)
    state = item['status'].lower()
    if state not in ('running', 'stopped'):
        fail(f'Unsupported instance state: {state}')
    found = discover(vm, item)
    root_pool, pools, networks = found['root_pool'], found['pools'], found['networks']
    volume_modes, folders, external = classify_devices(cfg, vm, item, found)
    unacknowledged = [x['device'] for x in external if not x['acknowledged']]
    if unacknowledged and not cfg['allow_external_devices']:
        fail(f'External devices require manual backup/recovery: {unacknowledged}. Review and set allow_external_devices=true, '
             'or list each under [devices] ("config" records its settings; host folders also accept "data").')
    pool_data = indexed(listing('storage', 'list'))
    profile_data = indexed(listing('profile', 'list'))
    profiles = [name(p) for p in item.get('profiles', [])]
    network_data = indexed(listing('network', 'list'))
    for p in pools:
        if p not in pool_data:
            fail(f'Missing pool: {p}')
        if cfg['optimized_storage'] and pool_data[p]['driver'] not in ('zfs', 'btrfs'):
            fail(f'Optimized export unsupported by this utility for {p}; set optimized_storage=false')
    volume_info = []
    for i, ((pool, vol), users) in enumerate(found['volumes'].items()):
        matches = [v for v in listing('storage', 'volume', 'list', pool) if v['name'] == vol and v['type'] == 'custom']
        if len(matches) != 1:
            fail(f'Custom volume not found: {pool}/{vol}')
        v = matches[0]
        if v.get('content_type') not in ('block', 'filesystem'):
            fail(f'Unsupported custom volume content type: {pool}/{vol}')
        mode = volume_modes[(pool, vol)]
        # Other instances may write to a shared volume during export, also through a shared profile.
        other = other_volume_users(vm, v.get('used_by'), profile_data)
        if mode == 'data' and other:
            fail(f'Shared volume {pool}/{vol} has other instance references: {other}')
        volume_info.append({'pool': pool, 'name': vol, 'devices': users, 'mode': mode,
                            'archive': f'volume-{i}.tar.gz' if mode == 'data' else None, 'metadata': v})
    check_folders(cfg, vm, folders)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    data_folders = [f for f in folders if f['mode'] == 'data']
    for i, f in enumerate(data_folders):
        f['archive'], f['plan'], f['method'] = f'folder-{i}.tar', None, 'stopped'
        if cfg['host_folder_copy'] == 'snapshot':
            try:
                plan, reason = host_folders.snapshot_plan(f['resolved'], f'{host_folders.SNAPSHOT_PREFIX}{stamp}-{i}', execute)
            except (OSError, host_folders.FolderError, subprocess.CalledProcessError) as exc:
                plan, reason = None, f'the snapshot check failed ({type(exc).__name__})'
            if plan is None:
                print(f'NOTE: {f["device"]}: copying {f["resolved"]} while {vm} is stopped because {reason}.', flush=True)
            f['plan'] = plan
    volume_plans = {}  # index -> (snapshot name, temporary copy name) for snapshot-then-export
    for i, v in enumerate(volume_info):
        if not v['archive']:
            continue
        v['method'] = 'stopped'
        if cfg['volume_copy'] != 'snapshot':
            continue
        driver = pool_data[v['pool']]['driver']
        if cfg['include_snapshots']:
            reason = "include_snapshots = true needs the volume's own snapshot history, which a temporary copy does not have"
        elif driver not in SNAPSHOT_COPY_DRIVERS:
            reason = f'its pool driver ({driver}) has no near-instant snapshots and copies'
        else:
            volume_plans[i] = (f'{VOLUME_SNAPSHOT_PREFIX}{stamp.lower()}', f'{v["name"]}{TEMPORARY_VOLUME_MARKER}{stamp.lower()}')
            continue
        print(f'NOTE: {v["pool"]}/{v["name"]}: exporting while {vm} is stopped because {reason}.', flush=True)
    for path in cfg['extra_files']:
        if not Path(path).is_file():
            fail(f'extra_files: {path} is not a readable file')
    dest = root / f'{vm}-{stamp}'
    partial = root / (dest.name + '.partial')
    partial.mkdir(mode=0o700)
    count = 0
    total = 5 + sum(bool(v['archive']) for v in volume_info) + len(data_folders)
    progress('Saving configuration', vm, completed=count, total=total)
    try:
        # Collect human-readable configuration before stopping the guest.
        for filename, args in [('instance.yaml', ('config', 'show', vm)), ('instance-expanded.yaml', ('config', 'show', vm, '--expanded')), ('project.yaml', ('project', 'show', 'default'))]:
            (partial / filename).write_text(run(*args, capture=True), encoding='utf-8')
        for kind, names in [('profile', profiles), ('network', networks), ('storage', pools)]:
            for i, resource in enumerate(names):
                (partial / f'{kind}-{i}.yaml').write_text(run(kind, 'show', resource, capture=True), encoding='utf-8')
        for i, v in enumerate(volume_info):
            (partial / f'volume-{i}.yaml').write_text(run('storage', 'volume', 'show', v['pool'], v['name'], capture=True), encoding='utf-8')
        extra = []
        for i, path in enumerate(cfg['extra_files']):
            shutil.copyfile(path, partial / f'extra-{i}')
            extra.append({'path': path, 'file': f'extra-{i}'})
        count += 1
        progress('Preparing instance shutdown', vm, completed=count)
        if unacknowledged:
            report_warning()
            print('WARNING: External device data is not exported.', file=sys.stderr)
        if any(v['mode'] == 'config' for v in volume_info) or any(f['mode'] == 'config' for f in folders):
            report_warning()
            print('WARNING: Custom volume or host folder contents are excluded (settings recorded only).', file=sys.stderr)
        root_flag = ['--root-only'] if '--root-only' in run('export', '--help', capture=True) else []
        stop_interrupted = False
        snapshots, volume_snapshots, temporaries = [], [], []
        try:
            try:
                if state == 'running':
                    try:
                        run('stop', vm, '--timeout', str(cfg['shutdown_timeout']))
                    except KeyboardInterrupt:
                        # Killing the incus client does not cancel the stop: Incus keeps shutting the guest down.
                        stop_interrupted = True
                        raise
                if instance(vm)['status'].lower() != 'stopped':
                    fail('Instance is not stopped; refusing export')
                count += 1
                progress('Exporting instance root disk', vm, completed=count)
                started = dt.datetime.now(dt.timezone.utc)
                try:
                    run('export', vm, str(partial / 'instance.tar.gz'), *flags(cfg), *root_flag)
                except BaseException:
                    report_call('record_dataset', 'failure', source=vm, destination='instance.tar.gz', reason='Export failed or interrupted')
                    warn_server_backups(f'/1.0/instances/{vm}/backups', started)
                    raise
                count += 1
                report_call('record_dataset', 'success', source=vm, destination='instance.tar.gz')
                for i, v in enumerate(volume_info):
                    resource = v['pool'] + '/' + v['name']
                    if i in volume_plans:
                        # Snapshot while stopped; the copy is exported after the restart.
                        progress('Snapshotting custom volume', resource, completed=count)
                        snapshot = volume_plans[i][0]
                        try:
                            run('storage', 'volume', 'snapshot', 'create', v['pool'], v['name'], snapshot, '--no-expiry')
                        except subprocess.CalledProcessError:
                            report_warning()
                            emergency(f'WARNING: {resource}: snapshot failed; exporting while stopped instead.')
                            del volume_plans[i]
                        else:
                            volume_snapshots.append((v['pool'], v['name'], snapshot))
                            v['method'] = 'snapshot'
                            continue
                    if v['archive']:
                        progress('Exporting custom volume', resource, completed=count)
                        started = dt.datetime.now(dt.timezone.utc)
                        try:
                            run('storage', 'volume', 'export', v['pool'], v['name'], str(partial / v['archive']), *flags(cfg, True))
                        except BaseException:
                            report_call('record_dataset', 'failure', source=resource, destination=v['archive'], reason='Export failed or interrupted')
                            warn_server_backups(f"/1.0/storage-pools/{v['pool']}/volumes/custom/{v['name']}/backups", started)
                            raise
                        count += 1
                        report_call('record_dataset', 'success', source=resource, destination=v['archive'])
                    else:
                        report_call('record_dataset', 'skipped', source=resource, reason='Settings only by configuration')
                for f in folders:
                    if f['mode'] == 'config':
                        report_call('record_dataset', 'skipped', source=f['resolved'], reason='Settings only by configuration')
                # Host folders: snapshot while stopped (copy after restart), or copy now while stopped.
                for f in data_folders:
                    plan = f['plan']
                    if plan is not None:
                        progress('Snapshotting host folder', f['device'], completed=count)
                        try:
                            host_folders.create_snapshot(plan, execute)
                        except (subprocess.CalledProcessError, OSError, host_folders.FolderError) as exc:
                            report_warning()
                            emergency(f'WARNING: {f["device"]}: snapshot failed ({type(exc).__name__}); copying while stopped instead.')
                            f['plan'] = plan = None
                        else:
                            snapshots.append(plan)
                            if not os.path.isdir(plan['read_path']):
                                report_warning()
                                emergency(f'WARNING: {f["device"]}: snapshot not readable at {plan["read_path"]}; copying while stopped instead.')
                                f['plan'] = plan = None
                            else:
                                f['method'] = 'snapshot-' + plan['kind']
                    if plan is None:
                        copy_folder(f, f['resolved'], partial, count)
                        count += 1
            finally:
                progress('Restoring original instance state', vm, completed=count)
                if state == 'running':
                    current = instance(vm)['status'].lower()
                    if stop_interrupted and current != 'stopped':
                        report_warning()
                        emergency(f'WARNING: The stop request was interrupted, but Incus may still be shutting {vm} down. '
                                  f'Waiting up to {cfg["shutdown_timeout"]} s so it can be restarted; '
                                  'interrupting again leaves it as it is (check with: incus list).')
                        current = wait_until_stopped(vm, cfg['shutdown_timeout'])
                    if current == 'stopped':
                        run('start', vm)
            # The instance runs again; export volume copies made from their snapshots.
            for i, v in enumerate(volume_info):
                if i not in volume_plans:
                    continue
                resource = v['pool'] + '/' + v['name']
                snapshot, temporary = volume_plans[i]
                progress('Exporting custom volume from snapshot', resource, completed=count)
                temporaries.append((v['pool'], temporary))  # Registered first: an interrupted copy may still appear.
                try:
                    run('storage', 'volume', 'copy', f"{v['pool']}/{v['name']}/{snapshot}", f"{v['pool']}/{temporary}")
                    run('storage', 'volume', 'export', v['pool'], temporary, str(partial / v['archive']), *flags(cfg, True))
                except BaseException:
                    report_call('record_dataset', 'failure', source=resource, destination=v['archive'], reason='Export failed or interrupted')
                    # Deleting the temporary copy also discards anything Incus staged for its export.
                    emergency(f'NOTE: Incus may continue reading the temporary copy of {resource} in the background for a while; '
                              'its staged export is discarded with the copy.')
                    raise
                count += 1
                report_call('record_dataset', 'success', source=resource, destination=v['archive'])
            # Copy host folders from their snapshots.
            for f in data_folders:
                if f['plan'] is not None:
                    copy_folder(f, f['plan']['read_path'], partial, count)
                    count += 1
        finally:
            try:
                remove_volume_temporaries(temporaries, volume_snapshots)
            finally:
                remove_snapshots(snapshots)
        count += 1
        progress('Calculating checksums and saving manifest', vm, completed=count)
        # Hash after restarting to minimize downtime.
        files = {p.name: {'size': p.stat().st_size, 'sha256': digest(p)} for p in sorted(partial.iterdir()) if p.is_file()}
        required = ['instance.tar.gz'] + [v['archive'] for v in volume_info if v['archive']] + [f['archive'] for f in data_folders]
        if any(a not in files or (files[a]['size'] == 0 and not a.startswith('folder-')) for a in required):
            fail('Missing or empty export file')
        folder_info = [{'device': f['device'], 'source': f['settings']['source'], 'resolved': f['resolved'],
                        'path': f['settings'].get('path'), 'mode': f['mode'], 'archive': f.get('archive'),
                        'method': f.get('method'), 'owner': f['owner'], 'settings': f['settings']} for f in folders]
        manifest = {'schema': 2, 'version': VERSION, 'vm': vm, 'instance_type': item['type'], 'timestamp': stamp,
                    'root_pool': root_pool, 'pools': {p: pool_data[p] for p in pools},
                    'profiles': {p: profile_data[p] for p in profiles}, 'profile_order': profiles,
                    'networks': {n: network_data[n] for n in networks}, 'volumes': volume_info, 'folders': folder_info,
                    'external': external, 'idmap': host_folders.instance_idmap(item.get('config')), 'extra_files': extra,
                    'instance': item, 'optimized_storage': cfg['optimized_storage'],
                    'include_snapshots': cfg['include_snapshots'], 'files': files}
        write_json(partial / 'manifest.json', manifest)
        partial.rename(dest)
        progress('Backup committed', vm, completed=total)
    except BaseException:
        print(f'Backup incomplete; retained for inspection: {partial}', file=sys.stderr)
        raise
    print(f'Backup complete: {dest}')


def verify(folder, report_progress=True):
    folder = folder.resolve()
    if not folder.is_dir() or folder.name.endswith('.partial'):
        fail('Not a completed backup directory')
    m = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    if m.get('schema') not in (1, 2):
        fail('Unsupported manifest schema')
    name(m['vm'])
    name(m['root_pool'])
    for key in ('pools', 'profiles', 'networks'):
        for n in m[key]:
            name(n)
    for v in m['volumes']:
        name(v['pool']); name(v['name'])
    folders = m.get('folders', [])
    for f in folders:
        name(f['device'])
        if not isinstance(f.get('source'), str) or not f['source'].startswith('/'):
            fail(f'Unsafe host folder path in manifest: {f.get("source")!r}')
    expected = ({'instance.tar.gz'} | {v['archive'] for v in m['volumes'] if v['archive']}
                | {f['archive'] for f in folders if f.get('archive')} | {e['file'] for e in m.get('extra_files', [])})
    if not expected.issubset(m['files']):
        fail('Manifest is missing required archives')
    for i, (filename, info) in enumerate(m['files'].items()):
        if report_progress:
            progress('Verifying checksums', filename, completed=i, total=len(m['files']))
        if Path(filename).name != filename or filename in ('.', '..', 'manifest.json'):
            fail(f'Unsafe manifest path: {filename}')
        p = folder / filename
        if p.is_symlink() or not p.is_file() or p.stat().st_size != info['size'] or digest(p) != info['sha256']:
            fail(f'Integrity check failed: {p}')
        print(f'Verified: {filename}', flush=True)
    if report_progress:
        progress('Integrity verified', completed=len(m['files']), total=len(m['files']))
    return m


def profile_settings(p):
    return {k: p.get(k) or ('' if k == 'description' else {}) for k in ('description', 'config', 'devices')}


def absolute_path(value):
    if not value.startswith('/') or os.path.normpath(value) != value.rstrip('/') or value.rstrip('/') == '':
        fail(f'Path must be absolute, normalized and not "/": {value!r}')
    return value


def listen_value(value):
    if not value or any(c.isspace() for c in value):
        fail(f'Proxy listen value must be non-empty without spaces: {value!r}')
    return value


def parse_maps(values, option, check):
    """Turn repeated OLD=NEW options into a dict, validating both sides."""
    result = {}
    for item in values or []:
        old, sep, new = item.partition('=')
        if not sep or not old or not new:
            fail(f'{option} expects OLD=NEW, got {item!r}')
        if old in result:
            fail(f'{option} given twice for {old}')
        result[check(old)] = check(new)
    return result


def map_path(path, path_map):
    """Apply the longest matching --map-path prefix to a host path."""
    path = os.path.normpath(path)
    for old in sorted(path_map, key=len, reverse=True):
        if host_folders.inside(path, os.path.normpath(old)):
            return os.path.normpath(path_map[old] + path[len(os.path.normpath(old)):])
    return path


class Remap:
    """Requested restore remapping of pools, host folder paths and proxy listen addresses."""

    def __init__(self, pools, paths, listens):
        self.pools, self.paths, self.listens = pools, paths, listens

    def __bool__(self):
        return bool(self.pools or self.paths or self.listens)

    def pool(self, value):
        return self.pools.get(value, value)

    def device(self, d):
        """Return a remapped copy of one device's settings."""
        d = dict(d)
        if d.get('type') == 'disk':
            if d.get('pool'):
                d['pool'] = self.pool(d['pool'])
            source = d.get('source')
            if not d.get('pool') and isinstance(source, str) and source.startswith('/'):
                d['source'] = map_path(source, self.paths)
        if d.get('type') == 'proxy' and d.get('listen') in self.listens:
            d['listen'] = self.listens[d['listen']]
        return d

    def devices(self, devices):
        return {k: self.device(v) if isinstance(v, dict) else v for k, v in (devices or {}).items()}

    def tree(self, value):
        """Remap every devices/expanded_devices table inside an Incus backup YAML structure."""
        if isinstance(value, dict):
            return {k: (self.devices(v) if k in ('devices', 'expanded_devices') and isinstance(v, dict) else self.tree(v))
                    for k, v in value.items()}
        if isinstance(value, list):
            return [self.tree(v) for v in value]
        return value


def rewrite_instance_archive(source, target, remap):
    """Copy an Incus instance export, remapping device settings in its backup YAML files.

    `incus import` validates devices (host folder paths, pools) before anything can be
    changed, so remapped values must be in the archive itself. The original archive is
    never modified. Needs PyYAML (python3-yaml). Writes gzip level 1 with PAX headers, so
    owners, modes and extended attributes of the instance files are kept.
    """
    import io
    import tarfile
    try:
        import yaml
    except ImportError:
        fail('Restoring with --map-pool, --map-path or --map-listen requires PyYAML (apt install python3-yaml)')

    class Loader(yaml.SafeLoader):
        pass

    class Dumper(yaml.SafeDumper):
        pass

    # Keep timestamps as the exact strings Incus wrote (Go parses RFC 3339, not PyYAML's format).
    for cls, base in ((Loader, yaml.SafeLoader), (Dumper, yaml.SafeDumper)):
        cls.yaml_implicit_resolvers = {k: [r for r in v if r[0] != 'tag:yaml.org,2002:timestamp']
                                       for k, v in base.yaml_implicit_resolvers.items()}
    with open(source, 'rb') as handle:
        magic = handle.read(4)
    decompressor = {b'\x28\xb5\x2f\xfd': 'zstd', b'\x04\x22\x4d\x18': 'lz4'}.get(magic)
    process = None
    if decompressor:
        # tarfile reads gzip, bzip2 and xz itself; zstd and lz4 go through the system tool.
        print('+ ' + shlex.join([decompressor, '-dc', source]), flush=True)
        try:
            process = subprocess.Popen([host_folders.tool(decompressor), '-dc', source], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE)
        except host_folders.FolderError:
            fail(f'The instance archive is {decompressor}-compressed; install {decompressor} to restore it with remapping')
    try:
        opened = tarfile.open(fileobj=process.stdout, mode='r|') if process else tarfile.open(source, 'r|*')
        with opened as inp, tarfile.open(target, 'w:gz', compresslevel=1, format=tarfile.PAX_FORMAT) as out:
            for member in inp:
                parts = member.name.lstrip('./').split('/')
                if member.isfile() and parts[0] == 'backup' and (parts[1:] == ['index.yaml'] or (len(parts) == 3 and parts[2] == 'backup.yaml')):
                    data = remap.tree(yaml.load(inp.extractfile(member).read(), Loader=Loader))
                    text = yaml.dump(data, Dumper=Dumper, default_flow_style=False, sort_keys=False, allow_unicode=True).encode('utf-8')
                    member.size = len(text)
                    out.addfile(member, io.BytesIO(text))
                else:
                    out.addfile(member, inp.extractfile(member) if member.isfile() else None)
    except tarfile.TarError as exc:
        fail(f'Cannot rewrite the instance archive for remapping ({exc}); supported: gzip, bzip2, xz, zstd, lz4 or uncompressed')
    finally:
        if process:
            process.stdout.close()
            if process.wait() != 0:
                fail(f'{decompressor} could not decompress the instance archive')


def folder_users(path, all_instances, skip=None):
    """Instances (any project) with a host disk device on, above or below path."""
    users = []
    for other in all_instances:
        if skip and (other['name'], other.get('project', 'default')) == skip:
            continue
        for d in (other.get('expanded_devices') or {}).values():
            source = d.get('source')
            if d.get('type') == 'disk' and isinstance(source, str) and source.startswith('/') and (
                    host_folders.inside(os.path.realpath(source), path) or host_folders.inside(path, os.path.realpath(source))):
                users.append(f"{other['name']} (project {other.get('project', 'default')})")
    return sorted(set(users))


def restore(cfg, folder, args):
    progress('Checking backup and restore prerequisites')
    m = verify(folder, report_progress=False)
    vm = cfg['vm']
    if vm != m['vm']:
        fail('TOML vm name must match the backup; use --name to restore under another name')
    target = name(getattr(args, 'name', None) or vm)
    remap = Remap(parse_maps(getattr(args, 'map_pool', None), '--map-pool', name),
                  parse_maps(getattr(args, 'map_path', None), '--map-path', absolute_path),
                  parse_maps(getattr(args, 'map_listen', None), '--map-listen', listen_value))
    if set(remap.pools) - set(m['pools']):
        fail(f'--map-pool names pools not in the backup: {sorted(set(remap.pools) - set(m["pools"]))}')
    listens = {d.get('listen') for d in (m['instance'].get('expanded_devices') or {}).values() if d.get('type') == 'proxy'}
    if set(remap.listens) - listens:
        fail(f'--map-listen names listen values not in the backup: {sorted(set(remap.listens) - listens)}')
    if target in indexed(listing('list')):
        fail(f'Instance already exists: {target}. Nothing overwritten.')
    pools = indexed(listing('storage', 'list'))
    profiles = indexed(listing('profile', 'list'))
    networks = indexed(listing('network', 'list'))
    missing_profiles = []
    differences = []
    for p, saved in m['pools'].items():
        t = remap.pool(p)
        if t not in pools:
            fail(f'Missing storage pool {t}; recreate from saved YAML manually or use --map-pool')
        if m['optimized_storage'] and pools[t]['driver'] != saved['driver']:
            fail(f'Optimized backup requires {saved["driver"]} pool: {t}')
        if t == p and (pools[p].get('config') != saved.get('config') or pools[p].get('driver') != saved.get('driver')):
            differences.append(f'storage pool {p}')
    for n, saved in m['networks'].items():
        if n not in networks or not networks[n].get('managed'):
            fail(f'Missing managed network {n}; recreate from saved YAML manually')
        if any(networks[n].get(k) != saved.get(k) for k in ('type', 'config')):
            differences.append(f'network {n}')
    wanted_profiles = {}
    for p, saved in m['profiles'].items():
        settings = profile_settings(saved)
        settings['devices'] = remap.devices(settings['devices'])
        wanted_profiles[p] = settings
        if p not in profiles:
            missing_profiles.append(p)
        elif profile_settings(profiles[p]) != settings:
            differences.append(f'profile {p}')
    if missing_profiles and not args.create_profiles:
        fail(f'Missing profiles: {missing_profiles}; use --create-profiles or recreate manually')
    if differences and not args.allow_different_resources:
        fail(f'Existing resources differ: {differences}; review saved YAML; use --allow-different-resources only if intentional')
    if differences:
        report_warning()
        print(f'WARNING: Existing resources will NOT be modified: {differences}', file=sys.stderr)
    if any(not x.get('acknowledged') for x in m['external']) and not cfg['allow_external_devices']:
        fail('Backup references external devices; review and set allow_external_devices=true')
    for v in m['volumes']:
        pool = remap.pool(v['pool'])
        exists = any(x['name'] == v['name'] and x['type'] == 'custom' for x in listing('storage', 'volume', 'list', pool))
        if v['archive'] and exists:
            fail(f'Custom volume already exists: {pool}/{v["name"]}; nothing overwritten')
        if not v['archive'] and not exists:
            fail(f'Excluded volume must be recovered separately: {pool}/{v["name"]}')
        if not v['archive'] and not args.use_existing_volumes:
            fail('Excluded volumes contain independently managed data; use --use-existing-volumes after checking them')
    used = {old for old in remap.paths for f in m.get('folders', [])
            if host_folders.inside(os.path.normpath(f['source']), os.path.normpath(old))}
    if set(remap.paths) - used:
        fail(f'--map-path entries match no host folder in the backup: {sorted(set(remap.paths) - used)}')
    folders = []
    all_instances = None
    for f in m.get('folders', []):
        new = map_path(f['source'], remap.paths)
        if all_instances is None:
            all_instances = json.loads(run('list', '--all-projects', '--format=json', capture=True, project=False))
        users = folder_users(os.path.realpath(new), all_instances)
        if users:
            fail(f'Host folder {new} (device {f["device"]}) is used by {users}; use --map-path to restore elsewhere')
        path = Path(new)
        if f.get('archive'):
            if os.geteuid() != 0:
                fail('Restoring host folder data requires root (files keep their numeric owners)')
            if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
                fail(f'Host folder target {new} exists and is not an empty directory; nothing overwritten. Use --map-path')
            if not path.parent.is_dir():
                fail(f'Parent directory of host folder target {new} does not exist; create or mount it first')
        else:
            if not path.is_dir():
                fail(f'Host folder {new} (device {f["device"]}, settings only) must exist; recover it separately or use --map-path')
            if not getattr(args, 'use_existing_folders', False):
                fail('Host folders saved as settings only contain independently managed data; use --use-existing-folders after checking them')
        folders.append((f, new))
    if remap:
        try:
            import yaml  # noqa: F401 - checked before any change is made.
        except ImportError:
            fail('Restoring with --map-pool, --map-path or --map-listen requires PyYAML (apt install python3-yaml)')
    print(f'Restore plan: {m.get("instance_type", "virtual-machine")} {vm} as {target}, root pool {remap.pool(m["root_pool"])}, '
          f'create profiles {missing_profiles}, import volumes {[remap.pool(v["pool"]) + "/" + v["name"] for v in m["volumes"] if v["archive"]]}, '
          f'host folders {[(f["device"], new, "data" if f.get("archive") else "existing") for f, new in folders]}')
    for e in m.get('extra_files', []):
        print(f'Saved host file (not restored automatically): {e["path"]} -> {folder / e["file"]}')
    if not args.apply:
        print('Preflight only; no changes made. Add --apply to restore.')
        return
    count = 0
    total = len(missing_profiles) + sum(bool(v['archive']) for v in m['volumes']) + sum(bool(f.get('archive')) for f, _ in folders) + 2
    scratch = None
    try:
        for p in missing_profiles:
            progress('Creating missing profile', p, completed=count, total=total)
            run('profile', 'create', p)
            run('profile', 'edit', p, data=json.dumps(wanted_profiles[p]))
            count += 1
        for v in m['volumes']:
            pool = remap.pool(v['pool'])
            resource = pool + '/' + v['name']
            if v['archive']:
                progress('Importing custom volume', resource, completed=count, total=total)
                try:
                    run('storage', 'volume', 'import', pool, str(folder / v['archive']), v['name'])
                except BaseException:
                    report_call('record_dataset', 'failure', source=v['archive'], destination=resource, reason='Import failed or interrupted')
                    raise
                count += 1
                report_call('record_dataset', 'success', source=v['archive'], destination=resource)
            else:
                report_call('record_dataset', 'skipped', source=resource, reason='Independently recovered volume')
        for f, new in folders:
            if f.get('archive'):
                progress('Restoring host folder', new, completed=count, total=total)
                try:
                    Path(new).mkdir(mode=0o700, exist_ok=True)
                    host_folders.extract_folder(str(folder / f['archive']), new, execute)
                except BaseException:
                    report_call('record_dataset', 'failure', source=f['archive'], destination=new, reason='Extract failed or interrupted')
                    raise
                count += 1
                report_call('record_dataset', 'success', source=f['archive'], destination=new)
            else:
                report_call('record_dataset', 'skipped', source=new, reason='Independently recovered host folder')
        archive = folder / 'instance.tar.gz'
        if remap:
            progress('Preparing remapped instance archive', target, completed=count)
            scratch = Path(tempfile.mkdtemp(prefix='.incus-vm-backup-restore-', dir=cfg['backup_directory']))
            rewrite_instance_archive(str(archive), str(scratch / 'instance.tar.gz'), remap)
            archive = scratch / 'instance.tar.gz'
        progress('Importing instance', target, completed=count, total=total)
        try:
            run('import', str(archive), target, '--storage', remap.pool(m['root_pool']))
        except BaseException:
            report_call('record_dataset', 'failure', source='instance.tar.gz', destination=target, reason='Import failed or interrupted')
            raise
        count += 1
        report_call('record_dataset', 'success', source='instance.tar.gz', destination=target)
        progress('Checking restored instance', target, completed=count)
        restored = instance(target)
        if target != vm:
            # A copy under a new name is a new instance: let Incus generate new MAC addresses
            # (the backup's would clash with the original on the same network).
            for key in sorted(k for k in restored.get('config', {}) if re.fullmatch(r'volatile\.[^.]+\.hwaddr', k)):
                run('config', 'unset', target, key)
        # Incus applies volatile.idmap.next at the next start; the imported last_state is the original's map.
        old_map = m.get('idmap') or []
        new_map = host_folders.parse_idmap(restored.get('config', {}).get('volatile.idmap.next'))
        for f, new in folders:
            expected = host_folders.translate_owner(f['owner'], old_map, new_map) if old_map and new_map else (f['owner']['uid'], f['owner']['gid'])
            if f.get('archive') and old_map and new_map and old_map != new_map:
                print(f'Shifting ownership of {new} to the restored container ID range', flush=True)
                changed, unmapped = host_folders.shift_tree(new, old_map, new_map)
                print(f'Ownership shifted for {changed} entries', flush=True)
                if unmapped:
                    report_warning()
                    print(f'WARNING: {unmapped} owner/group IDs in {new} were outside the saved container range and were left unchanged.', file=sys.stderr)
            info = os.lstat(new)
            if (info.st_uid, info.st_gid) != expected:
                if f.get('archive'):
                    fail(f'Host folder {new} has owner {info.st_uid}:{info.st_gid}, expected {expected[0]}:{expected[1]}')
                report_warning()
                print(f'WARNING: Existing host folder {new} is owned by {info.st_uid}:{info.st_gid}; the restored container '
                      f'expects {expected[0]}:{expected[1]} for the saved owner. Check before starting.', file=sys.stderr)
        if restored.get('profiles') != m['profile_order']:
            fail('Restored profile order differs; inspect instance before starting')
        if restored['status'].lower() != 'stopped':
            fail('Restored instance is unexpectedly not stopped; inspect immediately')
        if cfg['start_after_restore']:
            run('start', target)
    except BaseException:
        print('Restore interrupted or failed. Some resources may have been created. No automatic deletion or rollback; inspect Incus before retrying.', file=sys.stderr)
        raise
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    progress('Restore completed', target, completed=total)
    print(f'Restore completed: {target}. Start manually if desired: incus start {target}')


def main():
    global _REPORTER, _REPORT_WARNING, _SAFE_STDERR
    _REPORT_WARNING = False
    reporter = None
    os.umask(0o077)
    consoles = sys.stdout, sys.stderr
    # A closed pipe or hung-up terminal must not abort cleanup (for example restarting the VM).
    sys.stdout, sys.stderr = SafeConsole(sys.stdout), SafeConsole(sys.stderr)
    _SAFE_STDERR = sys.stderr
    try:
        return _main()
    finally:
        sys.stdout, sys.stderr = consoles
        _SAFE_STDERR = None


def _main():
    global _REPORTER
    reporter = None
    parser = argparse.ArgumentParser(description=__doc__, epilog='Use COMMAND --help for command-specific options. Global options precede the command. Read README.md and test in a disposable environment before use.')
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--config', type=Path, default=None, help='TOML settings file (default: config.toml in the current directory; create from config-example.toml; optional for verify if absent)')
    sub = parser.add_subparsers(dest='action', required=True, metavar='COMMAND')
    sub.add_parser('backup', help='Export VM or container, configuration, selected custom volumes and host folders',
                   description='Create a timestamped, checksummed backup. Temporarily stop a running instance and attempt to restart it after export.')
    v = sub.add_parser('verify', help='Verify backup file sizes and SHA-256 hashes',
                       description='Check a completed backup directory for missing or corrupted files without accessing Incus.')
    v.add_argument('folder', type=Path, help='Path to a completed backup directory containing manifest.json')
    r = sub.add_parser('restore', help='Check or restore a completed backup',
                       description='Check integrity and Incus resource conflicts. Default: preflight only; no Incus changes. Existing instances, included volumes and non-empty host folders are never overwritten.')
    r.add_argument('folder', type=Path, help='Path to the completed backup directory to restore')
    r.add_argument('--apply', action='store_true', help='Perform the imports after preflight; otherwise preflight only')
    r.add_argument('--create-profiles', action='store_true', help='Permit creation of missing saved profiles during an applied restore; never edit existing profiles')
    r.add_argument('--allow-different-resources', action='store_true', help='Accept reviewed differences in existing pools, networks or profiles; never modify them or bypass an optimized storage driver mismatch')
    r.add_argument('--use-existing-volumes', action='store_true', help='Allow independently recovered existing custom volumes whose data was excluded from the backup; never overwrite included volumes')
    r.add_argument('--use-existing-folders', action='store_true', help='Allow existing host folders whose data was excluded from the backup (settings only); never overwrite restored folders')
    r.add_argument('--name', metavar='NAME', help='Restore the instance under NAME instead of its original name (a new, unused name)')
    r.add_argument('--map-pool', metavar='OLD=NEW', action='append', help='Use storage pool NEW wherever the backup used pool OLD (root disk, volumes, devices); repeatable')
    r.add_argument('--map-path', metavar='OLD=NEW', action='append', help='Restore or attach host folders under NEW instead of OLD (path prefix); repeatable')
    r.add_argument('--map-listen', metavar='OLD=NEW', action='append', help='Replace a proxy device listen value, for example tcp:192.0.2.10:8007=tcp:192.0.2.20:8007; repeatable')
    args = parser.parse_args()
    cfg = None
    handled = (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError, KeyboardInterrupt)
    try:
        config_path = args.config or Path('config.toml')
        if args.action != 'verify' or args.config is not None or config_path.exists():
            cfg = load_config(config_path)
        action = 'restore-preflight' if args.action == 'restore' and not args.apply else args.action
        reporter = ha_reporter(cfg, config_path, action)
        with operation_logs(cfg, action) as logs, ExitStack() as stack:
            try:
                print(f'{dt.datetime.now(dt.timezone.utc).isoformat()} | {action} started', flush=True)
                if args.action != 'verify':
                    stack.enter_context(lock(cfg['backup_directory']))
                _REPORTER = reporter
                report_call('start')
                if args.action == 'verify':
                    manifest = verify(args.folder)
                    if cfg:
                        cfg = dict(cfg, vm=manifest['vm'])
                elif args.action == 'backup':
                    backup(cfg)
                else:
                    restore(cfg, args.folder.resolve(), args)
            except handled as exc:
                detail = str(exc) or type(exc).__name__
                print(f'ERROR: {detail}', file=sys.stderr, flush=True)
                try:
                    finish_ha(cfg, action, False, detail, logs, reporter)
                    notify(cfg, action, False, detail, logs)
                except KeyboardInterrupt:
                    emergency('WARNING: Interrupted while sending failure notifications.')
                return 1
            print(f'{dt.datetime.now(dt.timezone.utc).isoformat()} | {action} completed successfully', flush=True)
            try:
                finish_ha(cfg, action, True, f'{action} completed successfully', logs, reporter)
                notify(cfg, action, True, f'{action} completed successfully', logs, preflight=action == 'restore-preflight')
            except KeyboardInterrupt:
                # The operation itself is complete: an interrupt now (for example a shutdown right
                # after the job) must not turn it into a reported failure.
                emergency(f'WARNING: Interrupted while sending notifications; the {action} itself completed successfully.')
            return 0
    except handled as exc:
        detail = str(exc) or type(exc).__name__
        print(f'ERROR: {detail}', file=sys.stderr, flush=True)
        finish_ha(cfg, args.action, False, detail, None, reporter)
        notify(cfg, args.action, False, detail)
        return 1
    finally:
        _REPORTER = None
        if reporter is not None:
            reporter.close()


if __name__ == '__main__':
    # SIGTERM and SIGHUP follow the same cleanup path as Ctrl-C where Python can handle it.
    install_signal_handlers()
    sys.exit(main())
