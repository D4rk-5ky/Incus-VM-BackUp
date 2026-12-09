"""Offline checks of the actual CLI and supplied configuration."""
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
import support
from incus_vm_backup import app

ROOT = support.ROOT


class CLI(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'incus_vm_backup.py'), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=10)

    def test_version(self):
        result = self.cli('--version')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), app.VERSION)

    def test_global_help(self):
        result = self.cli('--help')
        self.assertEqual(result.returncode, 0)
        for value in ('--help', '--version', '--config', 'backup', 'verify', 'restore'):
            self.assertIn(value, result.stdout)
        self.assertIn('Export VM', result.stdout)
        self.assertIn('Verify backup', result.stdout)

    def test_command_help(self):
        for command, phrase in [('backup', 'checksummed backup'), ('verify', 'completed backup directory'),
                                ('restore', 'preflight only')]:
            with self.subTest(command=command):
                result = self.cli(command, '--help')
                self.assertEqual(result.returncode, 0)
                self.assertIn(phrase, ' '.join(result.stdout.split()))
        output = ' '.join(self.cli('restore', '--help').stdout.split())
        for flag, phrase in [('--apply', 'Perform the imports'), ('--create-profiles', 'Permit creation'),
                             ('--allow-different-resources', 'Accept reviewed differences'),
                             ('--use-existing-volumes', 'Allow independently recovered'),
                             ('--use-existing-folders', 'Allow existing host folders'),
                             ('--name', 'instead of its original name'), ('--map-pool', 'Use storage pool NEW'),
                             ('--map-path', 'Restore or attach host folders'), ('--map-listen', 'proxy device listen')]:
            self.assertIn(flag, output)
            self.assertIn(phrase, output)

    def test_invalid_invocation(self):
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.cli('restore').returncode, 2)

    def test_runtime_default(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cmd = [sys.executable, '-B', str(ROOT / 'incus_vm_backup.py'), 'backup']
            result = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn('config.toml', result.stderr)
            (root / 'config.toml').write_text('vm = false\n')
            result = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('No such file', result.stderr)

    @unittest.skipUnless(shutil.which('git'), 'Git is required for ignore rule testing')
    def test_gitignore(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copyfile(ROOT / '.gitignore', root / '.gitignore')
            subprocess.run(['git', 'init', '-q'], cwd=root, check=True, capture_output=True)
            for path, ignored in [('config.toml', True), ('config-pbs.toml', True),
                                  ('config-secret.json', True), ('nested/config.toml', True),
                                  ('nested/config-example.toml', True), ('config/private.txt', True),
                                  ('config/config.toml', True), ('config/config-pbs.toml', True),
                                  ('config/example-config-vm.toml', False), ('config/example-config-container.toml', False),
                                  ('incus_vm_backup/app.py', False), ('incus_vm_backup/__init__.py', False),
                                  ('tests/test_cli.py', False), ('tests/support.py', False), ('oidctokens/local.json', True),
                                  ('README.md', False),
                                  ('__pycache__/app.pyc', True), ('.env', True), ('logs/run.log', True),
                                  ('logs/run.err', True), ('.incus-vm-backup.lock', True), ('.venv/bin/python', True),
                                  ('incus-vm-backup-0.0.6.zip', True), ('vm-1.partial/instance.tar.gz', True),
                                  ('secrets/mqtt-password', True), ('verification-report.txt', True),
                                  ('ha/automation-payload-example.json', False), ('ha/live-preview-payload-example.json', False),
                                  ('ha/live-preview-card.yaml', False), ('ha/success-failure-automation.yaml', False),
                                  ('tests/sandbox/setup.sh', False), ('tests/sandbox/shim/incus', False),
                                  ('tests/sandbox/sendmail-standin', False), ('tests/sandbox/test_sandbox.py', False)]:
                with self.subTest(path=path):
                    result = subprocess.run(['git', 'check-ignore', '--no-index', '-q', '--', path],
                                            cwd=root, capture_output=True)
                    self.assertEqual(result.returncode, 0 if ignored else 1)

    def test_config_complete(self):
        """Each example lists every supported option, keeps notifications off and loads cleanly."""
        with tempfile.TemporaryDirectory() as temp:
            minimal = Path(temp) / 'config.toml'
            minimal.write_text('vm="test-vm"\nbackup_directory="/tmp"\n')
            effective = app.load_config(minimal)
        self.assertEqual(sorted(p.name for p in (ROOT / 'config').iterdir()),
                         ['example-config-container.toml', 'example-config-vm.toml'])
        for kind, path in support.EXAMPLES.items():
            with self.subTest(example=kind):
                example = tomllib.loads(path.read_text())
                self.assertEqual(set(example), set(effective))
                for section in ('postfix', 'mqtt'):
                    self.assertEqual(set(example[section]), set(effective[section]))
                    self.assertFalse(example[section]['enabled'])
                    self.assertFalse(example[section]['send_on_successful'])
                self.assertEqual(example['logs_path'], '')
                loaded = app.load_config(path)
                self.assertEqual(loaded['vm'], f'example-{"ct" if kind == "container" else "vm"}')
        self.assertEqual(tomllib.loads(support.EXAMPLES['container'].read_text())['devices'],
                         {'backup-data': 'data', 'web': 'config'})

    def test_code_map_complete(self):
        """Every Python function/class and shell function, tests and sandbox included, is in the code map."""
        import ast
        import re
        text = (ROOT / 'commented_code_map.md').read_text(encoding='utf-8')
        spans = ' '.join(re.findall(r'`([^`\n]+)`', text))
        sources = [p for p in ROOT.rglob('*') if p.is_file() and '__pycache__' not in p.parts and
                   (p.suffix == '.py' or p.read_bytes()[:40].startswith(b'#!/usr/bin/env python3'))]
        missing = []
        for path in sources:
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if not re.search(rf'(?<![A-Za-z0-9_]){re.escape(node.name)}(?![A-Za-z0-9_])', spans):
                        missing.append(f'{path.relative_to(ROOT)}: {node.name}')
        for path in ROOT.rglob('*.sh'):
            for name in re.findall(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\(\)\s*\{', path.read_text(encoding='utf-8'), re.M):
                if not re.search(rf'(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])', spans):
                    missing.append(f'{path.relative_to(ROOT)}: {name}')
        self.assertTrue(sources)
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
