import json
import os
import subprocess
import unittest

from helpers import BIN, MAC16, cfg_with, config, load_bin, temp_env

hook = load_bin('heavy-gate-hook')
G = '/opt/hg/heavy-gate'
HOME = os.path.expanduser('~')
REPO = f'{HOME}/Developer/app'
CUSTOM = {'mytool': {'hook': {'heavy_pattern': r'\bmytool\s+run\b', 'light_pattern': r'\bmytool\s+check\b',
                              'env': {'MYTOOL_THREADS': '2'}, 'nice': 5}}}


class HookTest(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_with(CUSTOM, enable=('flutter', 'go', 'docker', 'browser', 'rust', 'node', 'xcode'))

    def gated(self, cmd, cwd=REPO):
        return hook.gated(self.cfg, cmd, cwd, G)

    def guard(self, cmd):
        return hook.full_suite_reason(self.cfg, cmd)

    def test_domain_scoping(self):
        self.assertIsNone(self.gated('go test ./a/...', '/tmp'))
        self.assertTrue(self.gated('go test ./a/...', f'{HOME}/Projects/x').startswith(f'{G} go && {{'))
        self.assertTrue(self.gated('cd ~/Developer/app && go test ./a/...', '/tmp'))  # path in the command
        self.assertIsNone(self.gated('go test ./a/...', f'{HOME}/Developerx'))
        everywhere = cfg_with(domains=['*'])
        self.assertTrue(hook.gated(everywhere, 'go test ./a/...', '/tmp', G))
        self.assertIsNone(hook.gated(cfg_with(domains=[]), 'go test ./a/...', REPO, G))

    def test_heavy_light_classification(self):
        self.assertTrue(self.gated('flutter test test/a_test.dart').startswith(f'{G} flutter-light && {{'))
        self.assertTrue(self.gated('flutter test integration_test/a_test.dart -d macos').startswith(f'{G} flutter && {{'))
        self.assertTrue(self.gated('cd desktop && ~/sdk/flutter/bin/flutter build macos').startswith(f'{G} flutter && {{'))
        self.assertTrue(self.gated('docker compose -f e2e.yml up -d').startswith(f'{G} docker && {{'))
        self.assertTrue(self.gated('docker run --rm golangci/golangci-lint golangci-lint run').startswith(f'{G} docker && {{'))
        self.assertIn('--cpus=3', self.gated('docker run --rm alpine true'))
        self.assertTrue(self.gated('golangci-lint run ./...').startswith(f'{G} go && {{'))
        self.assertIn('--concurrency=3', self.gated('golangci-lint run ./...'))
        self.assertIsNone(self.gated('go run ./cmd/server'))
        self.assertTrue(self.gated('npx playwright test').startswith(f'{G} browser && {{'))
        self.assertTrue(self.gated('cargo test -p core').startswith(f'{G} rust && {{'))
        self.assertTrue(self.gated('pnpm test').startswith(f'{G} node-light && {{'))
        self.assertTrue(self.gated('pnpm run build').startswith(f'{G} node && {{'))
        self.assertTrue(self.gated('mytool run all').startswith(f'{G} mytool && {{'))
        self.assertTrue(self.gated('mytool check').startswith(f'{G} mytool-light && {{'))
        for cmd in ('flutter analyze lib && go vet ./...', 'git commit -m "run flutter test before go test"',
                    "git commit -F - <<'EOF'\nflutter test passes\nEOF", 'xcodebuild -list', 'ls'):
            self.assertIsNone(self.gated(cmd), cmd)

    def test_disabled_preset_is_ignored(self):
        self.assertIsNone(self.gated('pytest tests'))  # python preset is off in this config

    def test_flag_injection(self):
        r = self.gated('flutter test test/a_test.dart')
        self.assertIn('flutter test -j 2 test/a_test.dart', r)
        r = self.gated('flutter test test/a_test.dart -j 2')
        self.assertIn('flutter test test/a_test.dart -j 2', r)
        self.assertNotIn('-j 2 -j 2', r)
        self.assertNotIn('-j 2', self.gated('flutter test integration_test/x_test.dart -d macos'))  # light only
        self.assertIn('xcodebuild -jobs 6 -scheme App build', self.gated('xcodebuild -scheme App build'))

    def test_env_caps_and_renice(self):
        r = self.gated('go test ./internal/service/...')
        self.assertIn('renice +10 $$', r)
        self.assertIn('export GOMAXPROCS=6', r)
        self.assertTrue(r.endswith('go test ./internal/service/...\n}'))
        r = self.gated('mytool run')
        self.assertIn('renice +5 $$', r)
        self.assertIn('export MYTOOL_THREADS=2', r)
        self.assertIn("export NODE_OPTIONS=--max-old-space-size=4096", self.gated('vite build'))

    def test_already_gated(self):
        self.assertEqual(self.gated('heavy-gate flutter && flutter test test/a_test.dart'),
                         'heavy-gate flutter-light && flutter test -j 2 test/a_test.dart')
        self.assertIsNone(self.gated('~/.local/bin/heavy-gate flutter-light && flutter test -j 2 test/a_test.dart'))
        self.assertIsNone(self.gated('heavy-gate go && GOMAXPROCS=6 go test ./a/...'))

    def test_full_suite_guard(self):
        for cmd in ('flutter test', 'flutter test -j 2 --no-pub', 'flutter test test/', 'go test ./...',
                    'cd x && go test -count=1 ./... | tail'):
            self.assertIsNotNone(self.guard(cmd), cmd)
        for cmd in ('ALLOW_FULL_SUITE=1 flutter test', 'ALLOW_FULL_SUITE=1 go test ./...', 'flutter test test/a_test.dart',
                    'flutter test test/floating/', 'flutter test --name foo', 'flutter test --help',
                    'go test ./internal/service/...', 'git commit -m "go test ./..."'):
            self.assertIsNone(self.guard(cmd), cmd)
        self.assertIn('ALLOW_FULL_SUITE=1', self.guard('go test ./...'))

    def test_decide(self):
        deny = hook.decide(self.cfg, {'tool_input': {'command': 'go test ./...'}, 'cwd': REPO})
        self.assertEqual(deny['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIsNone(hook.decide(self.cfg, {'tool_input': {'command': 'go test ./...'}, 'cwd': '/tmp'}))
        out = hook.decide(self.cfg, {'tool_input': {'command': 'go test ./a/...', 'timeout': 5}, 'cwd': REPO})
        upd = out['hookSpecificOutput']['updatedInput']
        self.assertEqual(upd['timeout'], 5)  # other tool fields survive
        self.assertIn('heavy-gate', upd['command'])
        self.assertIn('127.0.0.1:8765', out['hookSpecificOutput']['additionalContext'])


class HookCliTest(unittest.TestCase):
    def run_hook(self, env, payload):
        return subprocess.run([os.path.join(BIN, 'heavy-gate-hook')], input=payload, env=env,
                              capture_output=True, text=True, timeout=10)

    def test_end_to_end(self):
        user = config.defaults(MAC16, {}, ['go'])
        user['domains'] = ['*']
        _, env = temp_env(user)
        r = self.run_hook(env, json.dumps({'tool_input': {'command': 'go build ./cmd/x'}, 'cwd': '/tmp'}))
        cmd = json.loads(r.stdout)['hookSpecificOutput']['updatedInput']['command']
        self.assertTrue(cmd.startswith(os.path.join(BIN, 'heavy-gate') + ' go && {'), cmd)
        self.assertEqual(self.run_hook(env, json.dumps({'tool_input': {'command': 'ls'}})).stdout, '')

    def test_broken_input_never_blocks(self):
        _, env = temp_env({})
        r = self.run_hook(env, 'not json')
        self.assertEqual((r.returncode, r.stdout), (0, ''))
        self.assertIn('heavy-gate-hook', r.stderr)


if __name__ == '__main__':
    unittest.main()
