import json
import os
import subprocess
import tempfile
import unittest

from helpers import ROOT

SCRIPT = os.path.join(ROOT, 'install.sh')


class InstallTest(unittest.TestCase):
    """install.sh against a throwaway HOME: never the real one."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = {'HOME': self.home, 'PATH': os.environ['PATH']}

    def install(self, *args):
        return subprocess.run(['sh', SCRIPT, *args], env=self.env, capture_output=True, text=True, timeout=60)

    def settings(self):
        with open(self.path('.claude', 'settings.json')) as f:
            return json.load(f)

    def path(self, *p):
        return os.path.join(self.home, *p)

    def test_dry_run_touches_nothing(self):
        r = self.install('--dry-run')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('would run', r.stdout)
        self.assertEqual(os.listdir(self.home), [])

    def test_install_merges_hook_once_with_backup(self):
        os.makedirs(self.path('.claude'))
        with open(self.path('.claude', 'settings.json'), 'w') as f:
            json.dump({'model': 'x', 'hooks': {'PreToolUse': [{'matcher': 'Edit', 'hooks': []}]}}, f)
        os.makedirs(self.path('.local', 'bin'))
        with open(self.path('.local', 'bin', 'heavy-gate'), 'w') as f:
            f.write('old\n')
        r = self.install('--no-service')
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        for name in ('heavy-gate', 'heavy-gate-hook', 'lb-dashboard'):
            link = self.path('.local', 'bin', name)
            self.assertTrue(os.path.islink(link), name)
            self.assertTrue(os.path.exists(os.path.join(os.path.dirname(os.path.realpath(link)), 'lb-dashboard.html')))
        self.assertTrue(any(n.startswith('heavy-gate.bak.') for n in os.listdir(self.path('.local', 'bin'))))
        self.assertTrue(os.path.exists(self.path('.config', 'heavy-gate', 'config.json')))
        s = self.settings()
        self.assertEqual(s['model'], 'x')
        self.assertEqual([e['matcher'] for e in s['hooks']['PreToolUse']], ['Edit', 'Bash'])
        self.assertTrue(any(n.startswith('settings.json.bak.') for n in os.listdir(self.path('.claude'))))
        r = self.install('--no-service')  # idempotent
        self.assertIn('hook already', r.stdout)
        self.assertIn('keeping', r.stdout)
        s = self.settings()
        self.assertEqual(len(s['hooks']['PreToolUse']), 2)
        # the installed gate runs from its symlink
        g = subprocess.run([self.path('.local', 'bin', 'heavy-gate'), 'status'], env=self.env, capture_output=True, text=True)
        self.assertEqual(g.returncode, 0, g.stderr)

    def test_no_hook(self):
        r = self.install('--no-hook', '--no-service')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.path('.claude')))

    def test_unknown_option(self):
        self.assertEqual(self.install('--bogus').returncode, 2)


if __name__ == '__main__':
    unittest.main()
