import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from helpers import BIN, MAC16, config, load_bin, metrics, temp_env

user = config.defaults(MAC16, {}, ['flutter', 'go'])
user['queues']['mytool'] = {'label': 'My tool', 'color': '#123456', 'max_concurrent': 1,
                            'detect': {'heavy': r'(^|/)mytool\s+run\b'}}
user['owners'] = {'feature-x': 'Feature X'}
user['t3_discovery'] = False
_dir, _env = temp_env(user)
with mock.patch.dict(os.environ, {k: _env[k] for k in ('HEAVY_GATE_CONFIG', 'HEAVY_GATE_DIR')}):
    dash = load_bin('lb-dashboard')
os.makedirs(dash.GATE_DIR, exist_ok=True)


class ParserTest(unittest.TestCase):
    def test_docker_up(self):
        self.assertEqual((dash.up_s('Up 3 minutes'), dash.up_s('Up About an hour'), dash.up_s('Up 2 hours (healthy)'),
                          dash.up_s('Exited (0)')), (180, 3600, 7200, 0))

    def test_short_path_and_owner(self):
        self.assertEqual(dash.short_path('/a/repo/worktrees/feature-x/desktop'), 'feature-x/desktop')
        self.assertEqual(dash.owner('/a/worktrees/feature-x/desktop'), 'Feature X')
        self.assertIsNone(dash.owner('/elsewhere'))
        self.assertEqual(dash.place_owner('/a/worktrees/feature-x'), 'Feature X')
        self.assertIsNone(dash.place_owner('/nowhere'))

    def test_cpu(self):
        self.assertEqual(dash.parse_iostat('   12  7 81  3.10 2.95 2.80'), (12, 7, 81))
        self.assertIsNone(dash.parse_iostat('    us sy id   1m   5m   15m'))
        a = dash.parse_proc_stat('cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 2 3\n')
        b = dash.parse_proc_stat('cpu  130 0 60 850 60 0 0 0 0 0\n')
        self.assertEqual(dash.cpu_pct(a, b), (30, 10, 60))

    def test_events(self):
        rows = dash.parse_events(['100 go 7 queued /x/worktrees/feature-x\n', '130 go 7 go /x/worktrees/feature-x\n',
                                  '140 chrome 8 go /tmp\n', '150 lb 0 note restarted the stack\n', 'garbage\n'])
        self.assertEqual([e['event'] for e in rows], ['queued', 'go', 'go', 'note'])
        self.assertEqual((rows[1]['waited_s'], rows[1]['owner']), (30, 'Feature X'))
        self.assertEqual(rows[2]['kind'], 'browser')  # aliases resolve
        self.assertEqual(rows[3]['text'], 'restarted the stack')


class QueueSnapshotTest(unittest.TestCase):
    rows = [
        {'pid': 99901, 'ppid': 1, 'cpu': 9, 'rss_mb': 1, 'age_s': 5,
         'args': '/x/dartvm --a=b /x/flutter_tools.snapshot test test/a_test.dart -j 3'},
        {'pid': 99902, 'ppid': 1, 'cpu': 0, 'rss_mb': 1, 'age_s': 40, 'args': '/usr/bin/python3 /h/bin/heavy-gate go 3000'},
        {'pid': 99903, 'ppid': 1, 'cpu': 50, 'rss_mb': 1, 'age_s': 2, 'args': '/opt/mytool run --fast'},
        {'pid': 99904, 'ppid': 1, 'cpu': 0, 'rss_mb': 1, 'age_s': 1, 'args': '/bin/sh /h/bin/heavy-gate mytool'},
        {'pid': 99905, 'ppid': 1, 'cpu': 0, 'rss_mb': 1, 'age_s': 1, 'args': 'grep flutter_tools.snapshot'},
    ]

    def test_classify_dynamic_queues(self):
        jobs, waiters = dash.classify([dict(r) for r in self.rows], config.enabled(dash.CFG))
        self.assertEqual([(j['kind'], j['what']) for j in jobs],
                         [('flutter', 'flutter test test/a_test.dart -j 3'), ('mytool', 'mytool run')])
        self.assertEqual([w['kind'] for w in waiters], ['go', 'mytool'])
        self.assertTrue(all('args' not in r for r in jobs + waiters))

    def test_gates_follow_config(self):
        jobs = [{'kind': 'mytool', 'cls': 'heavy'}]
        g = {x['kind']: x for x in dash.gates(metrics(), jobs, [{'kind': 'go'}], None)}
        self.assertEqual(list(g), ['flutter', 'go', 'mytool'])
        self.assertEqual((g['mytool']['running'], g['mytool']['full'], g['go']['waiting']), (1, True, 1))
        self.assertIsNone(g['go']['blocked'])
        g = dash.gates(metrics(load=999), [], [], None)
        self.assertTrue(all(x['blocked'].startswith('load 999') for x in g))
        self.assertEqual(dash.queue_meta()[-1], {'key': 'mytool', 'label': 'My tool', 'color': '#123456'})

    def test_snapshot_shape(self):
        s = dash.snapshot()
        for k in ('queues', 'gates', 'culprit', 'jobs', 'waiters', 'limits', 'load', 'cpu', 'swap', 'memory', 'events', 'top_cpu'):
            self.assertIn(k, s)
        self.assertEqual([q['key'] for q in s['queues']], ['flutter', 'go', 'mytool'])
        self.assertEqual(s['limits']['load'], 30)
        if s['top_cpu']:
            self.assertIn('pid', s['top_cpu'][0])
        json.dumps(s)

    def test_owners_cache_persists(self):
        dash.remember_owner(('/tmp/demo-wt', 'demo-wt'), 'Demo Thread')
        self.assertTrue(os.path.exists(dash.OWNERS_FILE))
        dash.CWD_OWNER.clear()
        dash.load_owners()
        self.assertEqual(dash.CWD_OWNER.get('/tmp/demo-wt'), 'Demo Thread')


class AutoQueueDashboardTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(shutil.rmtree, config.dynamic_dir(dash.CFG), True)
        self.now = time.time()

    def register(self, name, age_s=0):
        with mock.patch.dict(os.environ, {'HEAVY_GATE_DIR': dash.GATE_DIR}):
            config.resolve_queue(dash.CFG, name, self.now - age_s)

    def test_active_dynamic_queues_show_with_auto(self):
        self.register('ffmpeg')
        self.register('cargo')
        self.register('blender', age_s=2 * 3600)    # past dashboard_window_s, within ttl_s: hidden when idle
        self.register('oldtool', age_s=2 * 86400)   # past ttl_s: pruned
        meta = {q['key']: q for q in dash.queue_meta()}
        self.assertEqual(list(meta), ['flutter', 'go', 'rust', 'mytool', 'ffmpeg'])
        self.assertEqual((meta['ffmpeg']['auto'], meta['rust']['auto']), (True, True))
        self.assertNotIn('auto', meta['go'])
        self.assertFalse(os.path.exists(os.path.join(config.dynamic_dir(dash.CFG), 'oldtool.json')))
        g = {x['kind']: x for x in dash.gates(metrics(), [], [{'kind': 'blender'}], None)}
        self.assertEqual(g['blender']['waiting'], 1)  # a waiter brings it back
        self.assertIn('load 999', dash.gates(metrics(load=999), [], [], None)[-1]['blocked'])
        jobs, waiters = dash.classify([{'pid': 1, 'ppid': 0, 'cpu': 0, 'rss_mb': 1, 'age_s': 1,
                                        'args': '/usr/bin/python3 /h/bin/heavy-gate blender 60'}],
                                      {}, config.with_dynamic(dash.CFG))
        self.assertEqual(waiters[0]['kind'], 'blender')
        s = dash.snapshot()
        self.assertIn('ffmpeg', [q['key'] for q in s['queues']])
        self.assertNotIn('oldtool', [g['kind'] for g in s['gates']])


class ActivityTest(unittest.TestCase):
    def setUp(self):
        dash.track['open'].clear()
        dash.track['done'].clear()
        dash.ACTIVITY = os.path.join(tempfile.mkdtemp(), 'a.jsonl')

    def test_wait_then_job_is_queued_lone_job_is_bypass(self):
        w = {'pid': 10, 'kind': 'flutter', 'owner': 'A', 'where': 'x/desktop', 'age_s': 30}
        dash.update_activity({'jobs': [], 'waiters': [w], 'docker': [], 'events': []}, 1000)
        j = {'pid': 11, 'kind': 'flutter', 'owner': 'A', 'where': 'x/desktop', 'what': 'flutter test', 'age_s': 1}
        k = {'pid': 12, 'kind': 'flutter', 'owner': 'B', 'where': 'y/desktop', 'what': 'flutter test', 'age_s': 1}
        s = {'jobs': [j, k], 'waiters': [], 'docker': [], 'events': []}
        dash.update_activity(s, 1003)
        self.assertEqual((j['via'], j['waited'], k['via']), ('queue', 30, 'bypass'))
        self.assertEqual([iv['type'] for iv in s['activity'] if not iv['open']], ['wait'])
        with open(dash.ACTIVITY) as f:
            self.assertEqual(json.loads(f.readline())['type'], 'wait')

    def test_thinned_keeps_peaks(self):
        hist = [{'t': t, 'load': 1 + (t == 4998), 'swap': 0} for t in range(0, 7200, 3)]
        th = dash.thinned(hist, 7200)
        self.assertEqual(th[-1]['t'], 7197)
        self.assertLess(len(th), 400)
        self.assertEqual(max(h['load'] for h in th), 2)
        self.assertEqual([h['t'] for h in th], sorted(h['t'] for h in th))
        self.assertEqual(dash.thinned([{'t': 7000, 'load': 1}, {'t': 7001, 'load': 2, 'blocked': 1}], 7200)[0]['blocked'], 1)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(('127.0.0.1', 0), dash.Handler)
        cls.base = f'http://127.0.0.1:{cls.srv.server_address[1]}'
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_sse_frame(self):
        payload = json.dumps({'a': 'line\nbreak'})
        frame = dash.sse_frame(payload)
        self.assertTrue(frame.startswith(b'data: {') and frame.endswith(b'\n\n'))
        self.assertEqual(frame.count(b'\n'), 2)  # one data line, escaped newlines stay escaped

    def test_state_stream_and_page(self):
        snap = {'t': time.time(), 'queues': dash.queue_meta(), 'gates': []}
        dash.publish(snap)
        d = json.load(urllib.request.urlopen(self.base + '/api/state', timeout=5))
        self.assertEqual([q['key'] for q in d['queues']], ['flutter', 'go', 'mytool'])
        self.assertIn('history', d)
        with urllib.request.urlopen(self.base + '/api/stream', timeout=5) as r:
            self.assertIn('text/event-stream', r.headers['Content-Type'])
            line = r.readline()
            self.assertTrue(line.startswith(b'data: '))
            self.assertEqual(json.loads(line[6:])['t'], snap['t'])
            r.readline()  # blank SSE separator
            snap2 = {**snap, 't': snap['t'] + 2, 'activity': [], 'events': []}
            dash.publish(snap2, {'t': int(snap2['t']), 'load': 1.0, 'swap': 0})
            line2 = r.readline()
            d2 = json.loads(line2[6:])
            self.assertEqual(d2['t'], snap2['t'])
            self.assertNotIn('history', d2)
            self.assertEqual(len(d2['history_delta']), 1)
        page = urllib.request.urlopen(self.base + '/', timeout=5).read().decode()
        self.assertIn('<canvas id="room"', page)
        self.assertIn('id="sheet-bg"', page)
        proc = json.load(urllib.request.urlopen(f'{self.base}/api/proc?pid={os.getpid()}', timeout=5))
        self.assertTrue(proc['alive'])
        self.assertEqual(proc['pid'], os.getpid())
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.base + '/nope', timeout=5)
        e.exception.close()


class PageTest(unittest.TestCase):
    html = open(os.path.join(BIN, 'lb-dashboard.html')).read()

    def test_scripts_parse(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not installed')
        for i, src in enumerate(re.findall(r'<script>(.*?)</script>', self.html, re.S)):
            path = os.path.join(_dir, f'page{i}.js')
            with open(path, 'w') as f:
                f.write(src)
            r = subprocess.run([node, '--check', path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_hardcoded_toolchains(self):
        script = self.html.split('<script>', 2)[2]
        for word in ('flutter', 'Flutter', "'go'", 'browser', '--k-'):
            self.assertNotIn(word, script, word)
        self.assertIn('d.queues', script)
        self.assertIn('prefers-reduced-motion', self.html)
        self.assertIn('data-theme=light', self.html)


if __name__ == '__main__':
    unittest.main()
