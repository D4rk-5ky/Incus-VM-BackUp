"""Offline contract checks for the uploaded HA MQTT template integration."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import support
from incus_vm_backup import app
from incus_vm_backup.mqtt_reporting import MQTTReporter
import test_mock

ROOT = support.ROOT


class HAReporting(unittest.TestCase):
    def setUp(self):
        self.cfg = app.load_config(support.NEUTRAL_CONFIG)
        self.cfg['mqtt'].update(MQTT_JSON_Status=True, LiveMQTTEnabled=True, SendMQTTOnSuccess=True)
        self.messages = []

    def reporter(self, action='backup'):
        return app.ha_reporter(self.cfg, ROOT / 'config.toml', action)

    def collect(self, messages, cancel):
        self.messages.extend(messages)
        return True

    def test_defaults_and_legacy(self):
        cfg = app.load_config(support.NEUTRAL_CONFIG)
        self.assertIsNone(app.ha_reporter(cfg, ROOT / 'config.toml', 'backup'))
        cfg['mqtt']['enabled'] = True
        self.assertIsNone(app.ha_reporter(cfg, ROOT / 'config.toml', 'backup'))

    def test_contract_and_short_job_terminal(self):
        r = self.reporter()
        with patch.object(r, '_send', side_effect=self.collect):
            r.start()
            r.update(completed=2, total=2, phase='Done')
            r.append_stderr('diagnostic')
            result = r.finish(0, details={'action':'backup'})
        self.assertEqual(result['status'], 'success')
        self.assertIs(result['success'], True)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['stderr'], 'diagnostic')
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual([p for t,p,k in self.messages if t == r.topic], [result])
        terminal = [(p,k) for t,p,k in self.messages if t == r.result_topic]
        self.assertEqual(len(terminal), 1)
        self.assertTrue(terminal[0][1]); self.assertEqual(terminal[0][0]['progress_percent'], 100)
        self.assertIsNone(terminal[0][0]['transferred_bytes'])
        discovery = [p for t,p,k in self.messages if t.startswith('homeassistant/sensor/') and k]
        self.assertTrue(any('last_result' in p['unique_id'] and 'expire_after' not in p for p in discovery))
        self.assertTrue(any(p.get('expire_after') and 'live_preview_role' in p.get('json_attributes_template','') for p in discovery))
        self.assertIsNone(r.finish(0))

    def test_success_switch_and_failure(self):
        self.cfg['mqtt'].update(SendMQTTOnSuccess=False, LiveMQTTEnabled=False)
        r = self.reporter()
        with patch.object(r,'_send',side_effect=self.collect):
            r.start(); r.finish(0)
        self.assertEqual(self.messages, [])
        r = self.reporter()
        with patch.object(r,'_send',side_effect=self.collect):
            result = r.finish(1,error='export failed')
        self.assertEqual(result['status'], 'failure'); self.assertIs(result['success'], False)
        self.assertEqual(result['exit_code'], 1); self.assertEqual(len(self.messages), 1)

    def test_live_independent_of_completion(self):
        self.cfg['mqtt']['MQTT_JSON_Status'] = False
        r = self.reporter()
        with patch.object(r,'_send',side_effect=self.collect):
            r.start(); r.finish(0)
        self.assertTrue(any(t == r.result_topic and k for t,p,k in self.messages))
        self.assertFalse(any(t == r.topic for t,p,k in self.messages))

    def test_preflight_and_lock_failure_do_not_overwrite_live(self):
        for action in ('backup','restore-preflight'):
            r = self.reporter(action)
            self.messages.clear()
            with patch.object(r,'_send',side_effect=self.collect):
                app.finish_ha(self.cfg, action, False, 'failed', None, r)
            self.assertFalse(any(t == r.result_topic for t,p,k in self.messages))
            self.assertEqual(self.messages[0][1]['dry_run'], action == 'restore-preflight')

    def test_transport_failure_nonfatal(self):
        r = self.reporter()
        with patch.object(r,'_send',return_value=False):
            r.start()
            app.finish_ha(self.cfg,'backup',True,'ok',None,r)
        self.assertEqual(r.last_delivery['completion'],'failed')

    def test_id_and_topic_validation(self):
        self.assertEqual(self.reporter().device_id, self.reporter().device_id)
        self.assertNotEqual(self.reporter().device_id, self.reporter('restore').device_id)
        self.cfg['mqtt']['LiveDeviceID'] = 'my_job'
        self.assertEqual(self.reporter().device_id, 'my_job')
        self.assertEqual(self.reporter('restore').device_id, 'my_job_restore')
        self.cfg['mqtt'].update(enabled=True,topic=self.cfg['mqtt']['mqtt_json_topic'])
        with self.assertRaisesRegex(RuntimeError,'topics must differ'):
            app.configure_notifications(self.cfg)

    def test_stderr_capture_without_disk_logs(self):
        with tempfile.TemporaryDirectory() as folder:
            import os
            fake = Path(folder)/'incus'
            fake.write_text('#!/bin/sh\necho child-diagnostic >&2\necho output\n')
            fake.chmod(0o700)
            r = self.reporter()
            with patch.object(app,'_REPORTER',r), patch.dict(os.environ,{'PATH':folder+':'+os.environ['PATH']}):
                self.assertEqual(app.run('version',capture=True),'output\n')
            self.assertIn('child-diagnostic',r.snapshot()['stderr'])

    def test_example_payloads(self):
        final = json.loads((ROOT/'ha'/'automation-payload-example.json').read_text())
        live = json.loads((ROOT/'ha'/'live-preview-payload-example.json').read_text())
        self.assertEqual(final['status'],'failure'); self.assertIs(final['success'],False)
        self.assertEqual(live['manufacturer'],self.cfg['mqtt']['LiveManufacturer'])
        self.assertEqual(live['progress_percent'],50)


class HAWorkflow(unittest.TestCase):
    def test_actual_backup_stages(self):
        workflow = test_mock.Workflow('test_roundtrip')
        workflow.setUp()
        try:
            cfg = workflow.cfg
            cfg['mqtt'].update(MQTT_JSON_Status=True, SendMQTTOnSuccess=True)
            r = app.ha_reporter(cfg, ROOT/'config.toml','backup')
            with patch.object(app,'_REPORTER',r), patch.object(r,'_send',return_value=True):
                r.start(); workflow.make(); r.finish(0)
            snap = r.snapshot()
            self.assertEqual(snap['completed'],6)
            self.assertEqual(snap['total'],6)
            self.assertEqual(snap['status'],'success')
            self.assertEqual(snap['successful_dataset_count'],2)
        finally:
            workflow.doCleanups()

    def test_failed_export_reports_and_restarts(self):
        workflow = test_mock.Workflow('test_failed_export_restarts_vm')
        workflow.setUp()
        try:
            cfg = workflow.cfg; cfg['mqtt']['MQTT_JSON_Status'] = True
            r = app.ha_reporter(cfg, ROOT/'config.toml','backup')
            workflow.error = True
            with patch.object(app,'_REPORTER',r), patch.object(r,'_send',return_value=True):
                r.start()
                with self.assertRaises(RuntimeError): workflow.make()
                r.finish(1,error='export failed')
            self.assertEqual(workflow.vm['status'],'Running')
            self.assertEqual(r.snapshot()['failed_dataset_count'],1)
            self.assertEqual(r.snapshot()['status'],'failure')
        finally:
            workflow.doCleanups()


if __name__ == '__main__': unittest.main()
