import json
import os
import subprocess
import unittest

from helpers import BIN, MAC16, ROOT, config, load_bin, temp_env


def host(os_, cores, ram):
    return {'os': os_, 'arch': 'x', 'cores': cores, 'ram_gb': ram}


class TuneTest(unittest.TestCase):
    def test_macos_tiers(self):
        cases = {  # (cores, ram) -> (load_max, load_calm, swap_max, swap_warn)
            (8, 8): (24, 12, 3000, 2000),
            (10, 16): (30, 15, 5000, 4000),
            (12, 32): (36, 18, 8000, 6000),
            (16, 64): (48, 24, 12000, 9000),
            (4, 128): (12, 6, 12000, 9000),  # load floor of 12 on a small Mac
        }
        for (cores, ram), want in cases.items():
            t = config.tune(host('darwin', cores, ram))
            self.assertEqual((t['load_max'], t['load_calm'], t['swap_max_mb'], t['swap_warn_mb']), want, (cores, ram))
            self.assertEqual((t['pressure_warn'], t['pressure_crit']), (2, 4))
            self.assertEqual(t['swap_calm_mb'], t['swap_warn_mb'] * 3 // 4)

    def test_linux_tiers(self):
        cases = {(8, 8): (16, 12, 3000), (10, 16): (20, 15, 5000), (12, 32): (24, 18, 8000),
                 (32, 64): (64, 48, 12000), (2, 4): (8, 3, 3000)}
        for (cores, ram), want in cases.items():
            t = config.tune(host('linux', cores, ram))
            self.assertEqual((t['load_max'], t['load_calm'], t['swap_max_mb']), want, (cores, ram))

    def test_flags_scale_with_host(self):
        def flags(h):
            p = config.presets(h)
            return (p['flutter']['hook']['inject_flags'][0]['flags'], p['go']['hook']['env']['GOMAXPROCS'],
                    p['node']['hook']['env']['NODE_OPTIONS'])
        self.assertEqual(flags(host('darwin', 8, 8)), ('-j 1', '5', '--max-old-space-size=2048'))
        self.assertEqual(flags(host('darwin', 10, 16)), ('-j 2', '6', '--max-old-space-size=4096'))
        self.assertEqual(flags(host('darwin', 12, 32)), ('-j 3', '7', '--max-old-space-size=8192'))
        self.assertEqual(flags(host('linux', 16, 64)), ('-j 4', '10', '--max-old-space-size=8192'))

    def test_detect_host_is_sane(self):
        h = config.detect_host()
        self.assertGreater(h['cores'], 0)
        self.assertGreater(h['ram_gb'], 0)
        self.assertIn(h['os'], ('darwin', 'linux', 'freebsd'))


class PresetTest(unittest.TestCase):
    def test_all_presets_shipped(self):
        self.assertEqual(set(config.presets(MAC16)),
                         {'flutter', 'go', 'docker', 'browser', 'node', 'rust', 'python', 'xcode'})

    def test_detected_toolchains_enable_presets(self):
        found = config.detect_toolchains(which=lambda b: b in ('go', 'cargo', 'pnpm'), exists=lambda p: False)
        cfg = config.defaults(MAC16, found)
        on = {k for k, q in cfg['queues'].items() if q['enabled']}
        self.assertEqual(on, {'go', 'rust', 'node'})
        self.assertEqual(found['gradle'], [])

    def test_app_bundle_enables_browser(self):
        found = config.detect_toolchains(which=lambda b: None, exists=lambda p: p.endswith('Google Chrome.app'))
        self.assertTrue(config.defaults(MAC16, found)['queues']['browser']['enabled'])

    def test_explicit_enable_list(self):
        cfg = config.defaults(MAC16, {}, ['docker'])
        self.assertEqual([k for k, q in cfg['queues'].items() if q['enabled']], ['docker'])

    def test_defaults_shape(self):
        cfg = config.defaults(MAC16, {})
        self.assertEqual(cfg['owners'], {})
        self.assertEqual(cfg['domains'], ['~/Developer', '~/Projects'])
        self.assertEqual(cfg['limits']['load_max'], 30)
        json.dumps(cfg)  # writable as config.json


class ResolveTest(unittest.TestCase):
    def test_minimal_custom_queue_gets_defaults(self):
        cfg = config.resolve({'host': MAC16, 'queues': {'mytool': {'hook': {'heavy_pattern': r'\bmytool\s+run\b'}}}})
        q = cfg['queues']['mytool']
        self.assertEqual((q['label'], q['lock_ttl'], q['max_concurrent'], q['enabled']), ('Mytool', 45, None, True))
        self.assertEqual(q['hook']['heavy_pattern'], r'\bmytool\s+run\b')
        self.assertEqual(list(cfg['queues']), ['mytool'])  # user's queues replace the preset list

    def test_preset_named_queue_is_merged(self):
        cfg = config.resolve({'host': MAC16, 'queues': {'rust': {'max_concurrent': 3, 'hook': {'nice': 5}}}})
        q = cfg['queues']['rust']
        self.assertEqual(q['max_concurrent'], 3)
        self.assertEqual(q['hook']['nice'], 5)
        self.assertIn('CARGO_BUILD_JOBS', q['hook']['env'])  # kept from the preset
        self.assertEqual(q['label'], 'Rust')

    def test_limits_merge(self):
        cfg = config.resolve({'host': MAC16, 'limits': {'load_max': 99}, 'queues': {}})
        self.assertEqual(cfg['limits']['load_max'], 99)
        self.assertEqual(cfg['limits']['swap_max_mb'], 5000)

    def test_bad_queue_name(self):
        for bad in ('My-Tool', '../x', 'a b'):
            with self.assertRaises(ValueError):
                config.resolve({'host': MAC16, 'queues': {bad: {}}})

    def test_find_queue(self):
        cfg = config.resolve(config.defaults(MAC16, {}))
        self.assertEqual(config.find_queue(cfg, 'flutter-light'), ('flutter', 'light'))
        self.assertEqual(config.find_queue(cfg, 'chrome'), ('browser', 'heavy'))
        self.assertEqual(config.find_queue(cfg, 'playwright'), ('browser', 'heavy'))
        self.assertIsNone(config.find_queue(cfg, 'nope'))

    def test_state_dir_env_override(self):
        cfg = config.resolve({'host': MAC16, 'queues': {}, 'state_dir': '/tmp/a'})
        old = os.environ.pop('HEAVY_GATE_DIR', None)
        try:
            self.assertEqual(config.state_dir(cfg), '/tmp/a')
            os.environ['HEAVY_GATE_DIR'] = '/tmp/b'
            self.assertEqual(config.state_dir(cfg), '/tmp/b')
        finally:
            os.environ.pop('HEAVY_GATE_DIR', None)
            if old is not None:
                os.environ['HEAVY_GATE_DIR'] = old


class ReadmeExampleTest(unittest.TestCase):
    def test_readme_config_example_works(self):
        with open(os.path.join(ROOT, 'README.md')) as f:
            text = f.read()
        block = text.split('```json\n', 1)[1].split('```', 1)[0]
        cfg = config.resolve({**json.loads(block), 'host': MAC16})
        self.assertEqual(list(cfg['queues']), ['go', 'rust', 'mytool'])
        self.assertEqual(config.find_queue(cfg, 'mt'), ('mytool', 'heavy'))
        hook = load_bin('heavy-gate-hook')
        cwd = os.path.expanduser('~/Projects/x')
        self.assertIn('mytool build --jobs 4', hook.gated(cfg, 'mytool build', cwd, 'g'))
        self.assertTrue(hook.gated(cfg, 'mytool check', cwd, 'g').startswith('g mytool-light'))
        self.assertIsNotNone(hook.full_suite_reason(cfg, 'mytool bench'))
        self.assertIsNone(hook.full_suite_reason(cfg, 'mytool bench --only parse'))


class InitCliTest(unittest.TestCase):
    def run_gate(self, env, *args):
        return subprocess.run([os.path.join(BIN, 'heavy-gate'), *args], env=env, capture_output=True, text=True)

    def test_init_writes_then_refuses(self):
        d, env = temp_env({})
        path = env['HEAVY_GATE_CONFIG']
        os.remove(path)
        r = self.run_gate(env, 'init', '--queues', 'go,rust')
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(path) as f:
            cfg = json.load(f)
        self.assertEqual([k for k, q in cfg['queues'].items() if q['enabled']], ['go', 'rust'])
        self.assertEqual(self.run_gate(env, 'init').returncode, 1)
        self.assertEqual(self.run_gate(env, 'init', '--force').returncode, 0)

    def test_print_and_detect(self):
        d, env = temp_env({})
        out = json.loads(self.run_gate(env, 'init', '--print').stdout)
        self.assertIn('queues', out)
        det = json.loads(self.run_gate(env, 'init', '--detect').stdout)
        self.assertGreater(det['host']['cores'], 0)


if __name__ == '__main__':
    unittest.main()
