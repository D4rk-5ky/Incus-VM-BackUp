"""Offline logging and notification tests; no mail server or broker required."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch
import incus_vm_backup as app


class Notifications(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = Path(__file__).with_name('config-example.toml')
        self.cfg = app.load_config(self.config_path)
        self.cfg['backup_directory'] = self.root
        self.cfg['logs_path'] = str(self.root / 'logs')
        self.cfg['postfix']['enabled'] = True
        self.cfg['mqtt']['enabled'] = True
        for redirect in (redirect_stdout, redirect_stderr):
            cm = redirect(io.StringIO()); cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    def test_default_disabled(self):
        cfg = app.load_config(self.config_path)
        self.assertEqual(cfg['logs_path'], '')
        with patch.object(app, 'send_postfix') as mail, patch.object(app, 'send_mqtt') as mqtt:
            app.notify(cfg, 'backup', False, 'failed')
            mail.assert_not_called(); mqtt.assert_not_called()

    def test_success_independent(self):
        self.cfg['postfix']['send_on_successful'] = True
        with patch.object(app, 'send_postfix') as mail, patch.object(app, 'send_mqtt') as mqtt:
            app.notify(self.cfg, 'backup', True, 'ok')
            mail.assert_called_once(); mqtt.assert_not_called()
            self.cfg['postfix']['send_on_successful'] = False
            self.cfg['mqtt']['send_on_successful'] = True
            app.notify(self.cfg, 'restore', True, 'ok')
            mqtt.assert_called_once()
            self.assertEqual(mail.call_count, 1)

    def test_failure_always_and_other_channel_continues(self):
        with patch.object(app, 'send_postfix', side_effect=OSError('failed')) as mail, patch.object(app, 'send_mqtt') as mqtt:
            app.notify(self.cfg, 'backup', False, 'export failed')
            mail.assert_called_once(); mqtt.assert_called_once()
            self.assertEqual(mqtt.call_args.args[1]['status'], 'error')

    def test_no_success_preflight(self):
        self.cfg['postfix']['send_on_successful'] = self.cfg['mqtt']['send_on_successful'] = True
        with patch.object(app, 'send_postfix') as mail, patch.object(app, 'send_mqtt') as mqtt:
            app.notify(self.cfg, 'restore-preflight', True, 'ok', preflight=True)
            mail.assert_not_called(); mqtt.assert_not_called()

    def test_log_split_and_child_output(self):
        fake = self.root / 'incus'
        fake.write_text('#!/bin/sh\necho child-out\necho child-err >&2\n')
        fake.chmod(0o700)
        with patch.dict(os.environ, {'PATH': str(self.root) + ':' + os.environ['PATH']}):
            with app.operation_logs(self.cfg, 'backup') as (log, err):
                print('normal line'); print('error line', file=sys.stderr)
                app.run('version')
                self.assertEqual(app.run('version', capture=True), 'child-out\n')
        self.assertIn('normal line', log.read_text())
        self.assertIn('child-out', log.read_text())
        self.assertNotIn('child-err', log.read_text())
        self.assertIn('error line', err.read_text())
        self.assertIn('child-err', err.read_text())
        self.assertNotIn('normal line', err.read_text())
        self.assertIsNone(app._LOG_FILES)

    def test_log_disabled(self):
        self.cfg['logs_path'] = ''
        with app.operation_logs(self.cfg, 'backup') as paths:
            self.assertIsNone(paths)
        self.assertFalse((self.root / 'logs').exists())

    def test_postfix_message(self):
        with patch.object(app.subprocess, 'run') as run:
            app.send_postfix(self.cfg['postfix'], {'vm': 'test-vm', 'action': 'backup', 'status': 'success'})
            self.assertEqual(run.call_args.args[0], ['/usr/sbin/sendmail', '-oi', '-t', '-f', 'root@localhost'])
            self.assertIn(b'Subject: [Incus] test-vm backup: SUCCESS', run.call_args.kwargs['input'])
            self.assertTrue(run.call_args.kwargs['check'])

    def mqtt_mock(self):
        package = ModuleType('paho'); package.__path__ = []
        subpackage = ModuleType('paho.mqtt'); subpackage.__path__ = []
        module = ModuleType('paho.mqtt.client')
        package.mqtt = subpackage; subpackage.client = module
        module.CallbackAPIVersion = SimpleNamespace(VERSION2=2)
        module.MQTTv311 = 4; module.MQTT_ERR_SUCCESS = 0
        client = MagicMock(); module.Client = MagicMock(return_value=client)
        client.connect.return_value = 0
        client.loop_start.side_effect = lambda: client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        client.publish.return_value.rc = 0
        client.publish.return_value.is_published.return_value = True
        return client, patch.dict(sys.modules, {'paho': package, 'paho.mqtt': subpackage, 'paho.mqtt.client': module})

    def test_mqtt_publish_and_cleanup(self):
        client, modules = self.mqtt_mock()
        self.cfg['mqtt'].update(username='user', password_env='TEST_MQTT_PASSWORD', tls=True)
        with modules, patch.dict(os.environ, {'TEST_MQTT_PASSWORD': 'test-secret'}):
            app.send_mqtt(self.cfg['mqtt'], {'status': 'success'})
        client.username_pw_set.assert_called_once_with('user', 'test-secret')
        client.tls_set_context.assert_called_once()
        self.assertEqual(json.loads(client.publish.call_args.args[1]), {'status': 'success'})
        self.assertEqual(client.publish.call_args.kwargs, {'qos': 1, 'retain': False})
        client.disconnect.assert_called_once(); client.loop_stop.assert_called_once()

    def test_mqtt_unconfirmed_publish(self):
        client, modules = self.mqtt_mock()
        client.publish.return_value.is_published.return_value = False
        with modules, self.assertRaisesRegex(RuntimeError, 'not confirmed'):
            app.send_mqtt(self.cfg['mqtt'], {'status': 'error'})
        client.disconnect.assert_called_once(); client.loop_stop.assert_called_once()

    def test_main_exit_codes_and_logs(self):
        self.cfg['postfix']['send_on_successful'] = True
        with patch.object(sys, 'argv', ['app', 'backup']), patch.object(app, 'load_config', return_value=self.cfg), patch.object(app, 'backup') as backup, patch.object(app, 'send_postfix', side_effect=OSError('offline')), patch.object(app, 'send_mqtt') as mqtt:
            self.assertEqual(app.main(), 0)
            backup.side_effect = RuntimeError('export failed')
            self.assertEqual(app.main(), 1)
            mqtt.assert_called_once()
        errors = list((self.root / 'logs').glob('*.err'))
        self.assertEqual(len(errors), 2)
        self.assertTrue(any('export failed' in x.read_text() for x in errors))
        self.assertTrue(all('notification failed' in x.read_text() for x in errors))

    def test_old_config_compatible(self):
        old = self.root / 'old.toml'
        old.write_text('vm="test-vm"\nbackup_directory="/tmp"\n')
        cfg = app.load_config(old)
        self.assertFalse(cfg['postfix']['enabled']); self.assertFalse(cfg['mqtt']['enabled'])
        self.assertEqual(cfg['logs_path'], '')


if __name__ == '__main__': unittest.main()
