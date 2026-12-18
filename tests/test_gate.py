import json
import os
import subprocess
import time
import unittest
from unittest import mock

from helpers import BIN, MAC16, OPEN_LIMITS, cfg_with, config, job, metrics, temp_env
from heavy_gate import core

MYTOOL = {'mytool': {'label': 'My tool', 'max_concurrent': 1, 'lock_ttl': 2, 'poll_step': 1,
                     'detect': {'heavy': r'(^|/)mytool\s+run\b'}, 'hook': {'heavy_pattern': r'\bmytool\s+run\b'}}}


class BusyTest(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_with(MYTOOL, enable=('flutter', 'go', 'docker', 'browser', 'rust', 'node'))
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        os.environ.pop('HEAVY_GATE_QUIET_OK', None)
        self.addCleanup(patcher.stop)

    def busy(self, key, cls='heavy', m=None, jobs=(), quiet=None):
        return core.busy(self.cfg, key, cls, m or metrics(), list(jobs), quiet)

    def test_idle_machine_lets_everyone_in(self):
        for key in ('flutter', 'go', 'docker', 'browser', 'rust', 'node', 'mytool'):
            self.assertIsNone(self.busy(key))
        self.assertIsNone(self.busy('flutter', 'light'))

    def test_global_limits(self):
        self.assertIn('load 31', self.busy('docker', m=metrics(load=31)))
        self.assertIn('critical', self.busy('go', m=metrics(pressure=4)))
        # Cold swap (pressure normal) between swap_max and swap_hard allows one solo job, blocks a second.
        self.assertIsNone(self.busy('go', m=metrics(swap=5200, pressure=1)))
        self.assertIn('memory warning', self.busy('go', m=metrics(swap=5200, pressure=1), jobs=[job('rust')]))
        # Warm swap (pressure >= warn) blocks at swap_max; hard swap always blocks.
        self.assertIn('swap 5200', self.busy('go', m=metrics(swap=5200, pressure=2)))
        self.assertIn('swap 8200', self.busy('go', m=metrics(swap=8200, pressure=1)))

    def test_idle_cpu_decay_bypass(self):
        high = {**metrics(load=45, pressure=1), 'cpu_idle': 65}
        self.assertIsNone(self.busy('go', m=high))
        self.assertIn('load 45', self.busy('go', m=high, jobs=[job('go')]))
        self.assertIn('load 45', self.busy('go', m={**high, 'cpu_idle': 20}))
        self.assertIn('load 45', self.busy('go', m={**high, 'pressure': 2}))

    def test_go_two_slots_when_calm_one_otherwise(self):
        one = [job('go')]
        self.assertIsNone(self.busy('go', jobs=one))
        self.assertIn('2/2', self.busy('go', jobs=one + [job('go', pid=2)]))
        self.assertIn('1/1', self.busy('go', m=metrics(load=16), jobs=one))      # load above load_calm
        self.assertIn('1/1', self.busy('go', m=metrics(swap=3100), jobs=one))    # swap above swap_calm

    def test_flutter_heavy_and_light(self):
        self.assertIn('1/1', self.busy('flutter', jobs=[job('flutter', 'light')]))  # heavy waits for any flutter job
        self.assertIsNone(self.busy('flutter', 'light', jobs=[job('flutter', 'light')]))  # 2 light when calm
        self.assertIn('light Flutter', self.busy('flutter', 'light', jobs=[job('flutter', 'light'), job('flutter', 'light', 2)]))
        self.assertIn('heavy Flutter', self.busy('flutter', 'light', jobs=[job('flutter')]))
        # another queue's job makes the machine not calm: back to one light slot
        self.assertIn('1/1', self.busy('flutter', 'light', jobs=[job('flutter', 'light'), job('go', pid=3)]))

    def test_cross_queue_memory_guard(self):
        warn = metrics(pressure=2)
        self.assertIsNone(self.busy('go', m=warn))  # one alone always passes
        self.assertIn('memory warning', self.busy('go', m=warn, jobs=[job('flutter', 'light')]))
        self.assertIn('memory warning', self.busy('mytool', m=metrics(swap=4100), jobs=[job('rust')]))
        # lock-only queues (no max_concurrent) never count, so a headless browser does not freeze the rest
        self.assertIsNone(self.busy('go', m=warn, jobs=[job('browser')]))

    def test_custom_queue_slots(self):
        self.assertIn('My tool', self.busy('mytool', jobs=[job('mytool')]))
        self.assertIsNone(self.busy('docker', jobs=[job('docker')] * 5))  # lock only

    def test_quiet_window(self):
        q = {'until': int(time.time()) + 600, 'who': 'benchmark'}
        self.assertIn('measurement window', self.busy('go', quiet=q))
        os.environ['HEAVY_GATE_QUIET_OK'] = '1'
        self.assertIsNone(self.busy('go', quiet=q))

    def test_read_quiet(self):
        d = os.path.dirname(temp_env({})[1]['HEAVY_GATE_CONFIG'])
        with open(os.path.join(d, 'quiet'), 'w') as f:
            f.write(f'{int(time.time()) + 60}\nperf run\n')
        self.assertEqual(core.read_quiet(d)['who'], 'perf run')
        self.assertIsNone(core.read_quiet(d, now=time.time() + 120))
        self.assertIsNone(core.read_quiet('/nonexistent'))


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.queues = config.enabled(cfg_with(MYTOOL, enable=('flutter', 'go', 'browser', 'rust', 'node', 'python', 'xcode')))

    def kind(self, args):
        return core.match_job(args, self.queues)

    def test_presets(self):
        flutter = '/x/bin/cache/dart-sdk/bin/dartvm --a=b /x/flutter_tools.snapshot'
        self.assertEqual(self.kind(f'{flutter} test test/a_test.dart -j 2'), ('flutter', 'light'))
        self.assertEqual(self.kind(f'{flutter} test integration_test/a_test.dart -d macos'), ('flutter', 'heavy'))
        self.assertEqual(self.kind(f'{flutter} build macos'), ('flutter', 'heavy'))
        self.assertIsNone(self.kind(f'{flutter} analyze'))
        self.assertEqual(self.kind('/usr/local/go/bin/go test ./internal/x/...'), ('go', 'heavy'))
        self.assertEqual(self.kind('/usr/local/bin/golangci-lint run ./...'), ('go', 'heavy'))
        self.assertEqual(self.kind('go run github.com/99designs/gqlgen generate'), ('go', 'heavy'))
        self.assertIsNone(self.kind('go run ./cmd/server'))
        self.assertIsNone(self.kind('go env GOPATH'))
        self.assertIsNone(self.kind('go vet ./...'))
        self.assertEqual(self.kind('/Users/a/.cargo/bin/cargo build --release'), ('rust', 'heavy'))
        self.assertEqual(self.kind('node /p/node_modules/.bin/vitest run'), ('node', 'light'))
        self.assertEqual(self.kind('node /p/node_modules/next/dist/bin/next build'), ('node', 'heavy'))
        self.assertEqual(self.kind('/p/.venv/bin/python -m pytest tests'), ('python', 'heavy'))
        self.assertEqual(self.kind('/Applications/Xcode.app/x/xcodebuild -scheme App build'), ('xcode', 'heavy'))
        self.assertIsNone(self.kind('xcodebuild -list'))
        self.assertEqual(self.kind('/x/Chromium --headless --remote-debugging-port=0'), ('browser', 'heavy'))
        self.assertIsNone(self.kind('/x/Chromium --type=renderer --headless'))

    def test_custom_queue(self):
        self.assertEqual(self.kind('/opt/bin/mytool run --all'), ('mytool', 'heavy'))
        self.assertIsNone(self.kind('mytool help'))

    def test_nested_child_job_is_deduplicated(self):
        rows = [
            {'pid': 100, 'ppid': 1, 'cpu': 0, 'rss_mb': 1, 'age_s': 10, 'args': '/opt/homebrew/bin/go run github.com/99designs/gqlgen generate'},
            {'pid': 101, 'ppid': 100, 'cpu': 0, 'rss_mb': 1, 'age_s': 9, 'args': '/tmp/gqlgen generate'},
            {'pid': 102, 'ppid': 101, 'cpu': 50, 'rss_mb': 10, 'age_s': 2, 'args': 'go build ./internal/graph/...'},
        ]
        jobs = core.jobs_of(rows, self.queues)
        self.assertEqual([j['pid'] for j in jobs], [100])

    def test_wrappers_and_gates_are_not_jobs(self):
        self.assertIsNone(self.kind("/bin/zsh -c cd /x && /usr/local/go/bin/go test ./a/..."))
        self.assertIsNone(self.kind('bash -lc "cargo build"'))
        self.assertIsNone(self.kind('/bin/sh /Users/u/.local/bin/go run github.com/99designs/gqlgen generate'))
        self.assertIsNone(self.kind('/bin/sh /Users/u/.local/bin/docker compose up -d'))
        self.assertIsNone(self.kind('python3 /h/.local/bin/heavy-gate go 600'))
        self.assertIsNone(self.kind('grep flutter_tools.snapshot test'))

    def test_waiter_queue(self):
        self.assertEqual(core.waiter_queue('/usr/bin/python3 /h/.local/bin/heavy-gate flutter-light 600'), 'flutter-light')
        self.assertEqual(core.waiter_queue('/bin/sh /h/.local/bin/heavy-gate go'), 'go')
        self.assertIsNone(core.waiter_queue('/bin/zsh -c heavy-gate go && go test'))
        self.assertIsNone(core.waiter_queue('python3 /h/bin/heavy-gate status'))
        self.assertIsNone(core.waiter_queue('python3 /h/bin/heavy-gate-hook'))

    def test_describe(self):
        q = self.queues
        self.assertEqual(core.describe('/x/dartvm --a=b /x/flutter_tools.snapshot test test/a_test.dart --no-pub -j 3',
                                       q['flutter']), 'flutter test test/a_test.dart -j 3')
        self.assertEqual(core.describe('/usr/local/go/bin/go test ./a/... --count=1', q['go']), 'go test ./a/...')

    def test_parsers(self):
        self.assertEqual((core.etime_s('05:02'), core.etime_s('01:00:00'), core.etime_s('2-00:00:01')), (302, 3600, 172801))
        self.assertEqual(core.parse_swapusage('total = 2048.00M  used = 1285.38M  free = 762.62M  (encrypted)'), (1285.38, 2048.0))
        self.assertEqual(core.parse_swapusage(''), (0.0, 0.0))
        m = core.parse_meminfo('MemTotal:       16000000 kB\nMemAvailable:    4000000 kB\nSwapTotal: 0 kB\n')
        self.assertEqual(m['MemAvailable'], 4000000)
        self.assertEqual(core.linux_pressure(m), 1)
        self.assertEqual(core.linux_pressure({'MemTotal': 100, 'MemAvailable': 10}), 2)
        self.assertEqual(core.linux_pressure({'MemTotal': 100, 'MemAvailable': 2}), 4)


class GateCliTest(unittest.TestCase):
    """heavy-gate itself, end to end, on limits no machine reaches."""

    def setUp(self):
        user = config.defaults(MAC16, {}, ['go'])
        user['limits'] = OPEN_LIMITS
        user['queues'].update(MYTOOL)
        # never count the real go jobs other agents may be running on this box
        user['queues']['go'].update(lock_ttl=30, poll_step=1, early_release_s=None, detect={'heavy': 'x^'})
        self.dir, self.env = temp_env(user)
        self.state = self.env['HEAVY_GATE_DIR']

    def gate(self, *args, env=None):
        return subprocess.run([os.path.join(BIN, 'heavy-gate'), *args], env=env or self.env,
                              capture_output=True, text=True, timeout=30)

    def events(self):
        with open(os.path.join(self.state, 'events.log')) as f:
            return [line.split()[1:4:2] for line in f]

    def test_free_queue_passes_and_holds_lock(self):
        r = self.gate('mytool', '5')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('go (mytool)', r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.state, 'mytool.lock')))
        self.assertEqual(self.events(), [['mytool', 'go']])

    def test_second_waiter_queues_behind_lock_and_gives_up(self):
        self.assertEqual(self.gate('go').returncode, 0)
        t = time.time()
        r = self.gate('go', '2')
        self.assertEqual(r.returncode, 1)
        self.assertIn('queued behind another go job', r.stderr)
        self.assertGreaterEqual(time.time() - t, 2)
        self.assertEqual(self.events(), [['go', 'go'], ['go', 'queued'], ['go', 'gave-up']])

    def test_stale_lock_is_released(self):
        lock = os.path.join(self.state, 'mytool.lock')
        os.makedirs(lock)
        os.utime(lock, (time.time() - 60, time.time() - 60))  # older than lock_ttl
        self.assertEqual(self.gate('mytool', '1').returncode, 0)

    def test_quiet_and_unquiet(self):
        self.assertEqual(self.gate('quiet', '5', 'perf', 'run').returncode, 0)
        r = self.gate('mytool', '1')
        self.assertEqual(r.returncode, 1)
        self.assertIn('measurement window', r.stderr)
        self.assertIn('perf run', r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'mytool.lock')))  # a waiter that gives up lets go
        self.assertEqual(self.gate('mytool', '1', env=dict(self.env, HEAVY_GATE_QUIET_OK='1')).returncode, 0)
        self.gate('unquiet')
        os.rmdir(os.path.join(self.state, 'mytool.lock'))
        self.assertEqual(self.gate('mytool', '1').returncode, 0)

    def test_aliases_unknown_and_disabled(self):
        with open(self.env['HEAVY_GATE_CONFIG']) as f:
            user = json.load(f)
        user['auto_queues'] = {'enabled': False}
        with open(self.env['HEAVY_GATE_CONFIG'], 'w') as f:
            json.dump(user, f)
        r = self.gate('nope')
        self.assertEqual(r.returncode, 2)
        self.assertIn('unknown queue', r.stderr)
        r = self.gate('rust')  # a preset left disabled: never blocks
        self.assertEqual(r.returncode, 0)
        self.assertIn('disabled', r.stderr)
        self.assertEqual(self.gate('go', 'soon').returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'dynamic')))

    def test_status(self):
        r = self.gate('status')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('mytool', r.stdout)
        self.assertIn('free', r.stdout)


class AutoQueueTest(unittest.TestCase):
    """Tiers 2 and 3: disabled presets and unknown names, with auto_queues on."""

    def setUp(self):
        self.dir, self.env = temp_env({})
        self.state = self.env['HEAVY_GATE_DIR']
        self.cfg = cfg_with(enable=('go',), state_dir=self.state)
        self.now = 1_000_000

    def res(self, name, now=None):
        with mock.patch.dict(os.environ, {'HEAVY_GATE_DIR': self.state}):
            return config.resolve_queue(self.cfg, name, now or self.now)

    def dyn(self, now=None):
        with mock.patch.dict(os.environ, {'HEAVY_GATE_DIR': self.state}):
            return config.load_dynamic(self.cfg, now or self.now)

    def test_preset_aliases(self):
        for name, key in (('cargo', 'rust'), ('xcodebuild', 'xcode'), ('pnpm', 'node'), ('pytest', 'python'),
                          ('vite', 'node'), ('playwright', 'browser'), ('uv-light', 'python')):
            self.assertEqual(self.res(name)[0], key, name)
        cfg = cfg_with(enable=('rust', 'node'))
        self.assertEqual(config.find_queue(cfg, 'cargo-light'), ('rust', 'light'))
        self.assertEqual(config.find_queue(cfg, 'npm'), ('node', 'heavy'))
        own = cfg_with({'npm': {'label': 'npm'}}, enable=('node',))
        self.assertEqual(config.find_queue(own, 'npm'), ('npm', 'heavy'))

    def test_enabled_queue_is_untouched(self):
        self.assertEqual(self.res('go')[:2], ('go', 'heavy'))
        self.assertIsNone(self.res('go')[3])
        self.assertEqual(self.dyn(), {})

    def test_disabled_preset_is_turned_on(self):
        key, cls, q, note = self.res('cargo')
        self.assertEqual((key, cls, q['enabled'], q['auto'], q['max_concurrent']), ('rust', 'heavy', True, True, 1))
        self.assertIn('detect', q)
        self.assertEqual(note, 'auto-queue enabled preset: rust')
        self.assertIsNone(self.res('rust')[3])  # noted once
        self.assertEqual(self.dyn()['rust']['source'], 'preset')
        with mock.patch.dict(os.environ, {'HEAVY_GATE_DIR': self.state}):
            self.assertTrue(config.with_dynamic(self.cfg, self.now)['queues']['rust']['enabled'])
        self.assertFalse(self.cfg['queues']['rust']['enabled'])  # config itself never changes

    def test_dynamic_queues_then_other(self):
        for i, name in enumerate(('ffmpeg', 'blender', 'my-tool'), 1):
            key, _, q, note = self.res(name)
            self.assertEqual((key, q['max_concurrent'], q['lock_ttl'], q['auto']), (name, None, 30, True))
            self.assertEqual(note, f'auto-queue created: {name} ({i}/3)')
        self.assertIsNone(self.res('ffmpeg')[3])  # known: touched, not created
        key, cls, q, note = self.res('latex-light')
        self.assertEqual((key, cls, q['label']), ('other', 'light', 'Other'))
        self.assertEqual(note, 'auto-queue cap reached -> other (requested: latex)')
        self.assertEqual(self.res('sass')[0], 'other')
        self.assertEqual(self.res('latex')[0], 'other')
        d = self.dyn()
        self.assertEqual(sorted(d), ['blender', 'ffmpeg', 'my-tool', 'other'])
        self.assertEqual(d['other']['aliases'], ['latex', 'sass'])
        self.assertEqual(self.res('cargo')[0], 'rust')  # presets never count against the cap
        with open(os.path.join(self.state, 'dynamic', 'ffmpeg.json')) as f:
            self.assertEqual(set(json.load(f)), {'key', 'label', 'color', 'source', 'created_at', 'last_seen'})

    def test_invalid_names(self):
        for name in ('../x', 'MyQueue', 'a', 'a' * 25, 'x y', '9lives', 'status', 'other', 'lb', '/tmp/x'):
            with self.assertRaises(ValueError, msg=name):
                self.res(name)
        self.assertEqual(self.dyn(), {})

    def test_ttl_prunes(self):
        self.res('ffmpeg')
        self.res('cargo')
        later = self.now + 86400 + 1
        self.assertEqual(self.dyn(later), {})
        self.assertEqual(os.listdir(os.path.join(self.state, 'dynamic')), [])
        self.assertEqual(self.res('ffmpeg', later)[3], 'auto-queue created: ffmpeg (1/3)')

    def test_dynamic_queue_obeys_global_limits(self):
        self.res('ffmpeg')
        with mock.patch.dict(os.environ, {'HEAVY_GATE_DIR': self.state}):
            cfg = config.with_dynamic(self.cfg, self.now)
        os.environ.pop('HEAVY_GATE_QUIET_OK', None)
        self.assertIsNone(core.busy(cfg, 'ffmpeg', 'heavy', metrics(), []))
        self.assertIn('load 31', core.busy(cfg, 'ffmpeg', 'heavy', metrics(load=31), []))
        self.assertIn('critical', core.busy(cfg, 'ffmpeg', 'heavy', metrics(pressure=4), []))
        self.assertIn('swap 8200', core.busy(cfg, 'ffmpeg', 'heavy', metrics(swap=8200), []))
        self.assertIn('memory warning', core.busy(cfg, 'ffmpeg', 'heavy', metrics(pressure=2), [job('go')]))
        q = {'until': int(time.time()) + 600, 'who': 'bench'}
        self.assertIn('measurement window', core.busy(cfg, 'ffmpeg', 'heavy', metrics(), [], q))


class AutoQueueCliTest(unittest.TestCase):
    def setUp(self):
        user = config.defaults(MAC16, {}, ['go'])
        user['limits'] = OPEN_LIMITS
        user['auto_queues'] = {'max_dynamic': 1}
        self.dir, self.env = temp_env(user)
        self.state = self.env['HEAVY_GATE_DIR']

    gate = GateCliTest.gate
    events = GateCliTest.events

    def notes(self):
        with open(os.path.join(self.state, 'events.log')) as f:
            return [line.split(' ', 4)[4].strip() for line in f if ' lb ' in line]

    def test_create_lock_and_cap(self):
        r = self.gate('ffmpeg', '5')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('go (ffmpeg)', r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.state, 'ffmpeg.lock')))
        r = self.gate('ffmpeg', '2')  # lock held for lock_ttl: the second caller waits
        self.assertEqual(r.returncode, 1)
        self.assertIn('queued behind another ffmpeg job', r.stderr)
        self.assertEqual(self.gate('latex', '5').returncode, 0)
        self.assertEqual(self.notes(), ['auto-queue created: ffmpeg (1/1)',
                                        'auto-queue cap reached -> other (requested: latex)'])
        r = self.gate('status')
        self.assertIn('ffmpeg (auto)', r.stdout)
        self.assertIn('other (auto)', r.stdout)
        with open(self.env['HEAVY_GATE_CONFIG']) as f:
            self.assertNotIn('ffmpeg', f.read())

    def test_invalid_name_and_quiet(self):
        for name in ('../x', 'MyQueue', 'a', 'f' * 25):
            r = self.gate(name, '1')
            self.assertEqual(r.returncode, 2, name)
            self.assertIn('invalid queue name', r.stderr)
        self.gate('quiet', '5', 'bench')
        r = self.gate('ffmpeg', '1')
        self.assertEqual(r.returncode, 1)
        self.assertIn('measurement window', r.stderr)

    def test_disabled_preset_gates(self):
        r = self.gate('cargo', '5')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('go (rust)', r.stderr)
        self.assertEqual(self.notes(), ['auto-queue enabled preset: rust'])


if __name__ == '__main__':
    unittest.main()
