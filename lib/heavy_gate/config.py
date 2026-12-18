"""heavy-gate configuration: host detection, auto-tuned limits, queue presets and config.json.

config.json holds the whole truth once `heavy-gate init` wrote it. On load, missing limits come from the
host's auto-tuned values and missing queue fields from the preset of the same name, so a custom queue
can be a few lines."""
import json
import os
import platform
import re
import shutil
import time

DEFAULT_PATH = '~/.config/heavy-gate/config.json'

# Toolchain binaries on PATH (or app bundles) that turn a preset on at `heavy-gate init`.
TOOLCHAINS = {
    'flutter': ['flutter'],
    'go': ['go'],
    'docker': ['docker'],
    'browser': ['playwright', 'chromium', 'chromium-browser', 'google-chrome', 'google-chrome-stable',
                '/Applications/Google Chrome.app', '/Applications/Chromium.app'],
    'node': ['node', 'pnpm', 'bun'],
    'rust': ['cargo'],
    'python': ['pytest', 'uv'],
    'xcode': ['xcodebuild', 'swift'],
    'gradle': ['gradle'],  # detected and reported, no preset yet: add a custom queue
}

QUEUE_DEFAULTS = {
    'enabled': True,
    'color': '#8b8b93',
    'aliases': [],
    'lock_ttl': 45,          # s a passed job holds the lock, so it shows up before the next waiter checks
    'poll_step': 10,         # s between checks while waiting
    'early_release_s': None, # release the lock early once the gate is idle again (needs `detect`)
    'max_concurrent': None,  # heavy slots on a calm machine (1 otherwise); None: lock only
    'light_max_concurrent': None,
    'detect': {},
    'hook': {},
    'full_suite_guard': None,
}

KEY_RE = re.compile(r'[a-z0-9][a-z0-9_]*')
# Names an agent may invent for an auto-queue: short and plain, so no paths, hashes or ids.
DYNAMIC_RE = re.compile(r'[a-z][a-z0-9_-]{1,20}')
RESERVED = {'init', 'status', 'quiet', 'unquiet', 'help', 'lb', 'other'}
AUTO_DEFAULTS = {'enabled': True, 'max_dynamic': 3, 'ttl_s': 86400, 'dashboard_window_s': 3600}
# Auto-queues are lock-only: one job passes at a time, under the global limits.
DYNAMIC_QUEUE = {'lock_ttl': 30, 'poll_step': 5, 'max_concurrent': None, 'auto': True}


def config_path():
    return os.path.expanduser(os.environ.get('HEAVY_GATE_CONFIG') or DEFAULT_PATH)


def detect_host():
    ram = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
    return {'os': platform.system().lower(), 'arch': platform.machine(),
            'cores': os.cpu_count() or 4, 'ram_gb': round(ram / 2**30)}


def detect_toolchains(which=shutil.which, exists=os.path.exists):
    """preset -> list of the binaries found for it."""
    return {name: [b for b in bins if (exists(b) if b.startswith('/') else which(b))]
            for name, bins in TOOLCHAINS.items()}


def tune(host):
    """Limits scaled to the host. macOS keeps a high background load, so its load ceiling is higher."""
    cores, ram = host['cores'], host['ram_gb']
    swap_max, swap_warn = ((3000, 2000) if ram < 12 else (5000, 4000) if ram < 24 else
                           (8000, 6000) if ram < 48 else (12000, 9000))
    return {
        'load_max': max(12, cores * 3) if host['os'] == 'darwin' else max(8, cores * 2),
        'load_calm': round(cores * 1.5),
        'swap_max_mb': swap_max,
        'swap_hard_mb': max(swap_max + 3000, int(swap_max * 1.6)),
        'swap_warn_mb': swap_warn,
        'swap_calm_mb': swap_warn * 3 // 4,
        'pressure_warn': 2,
        'pressure_crit': 4,
    }


def presets(host):
    cores, ram = host['cores'], host['ram_gb']
    jobs = max(1, min(cores // 4, ram // 8))      # test workers per job
    procs = max(2, round(cores * .6))             # compiler threads per job
    heap = min(8192, max(1024, ram * 1024 // 4))  # MB of V8 heap per Node job
    fast = {'lock_ttl': 15, 'poll_step': 3, 'early_release_s': 5}  # these jobs show up in ps within seconds
    seg = r'[^\n|;&]*'  # rest of one shell command
    return {
        'flutter': {
            **fast, 'label': 'Flutter', 'color': '#338ced', 'max_concurrent': 1, 'light_max_concurrent': 2,
            'detect': {
                'heavy': r'\bdart(vm)?\s.*flutter_tools\.snapshot\s+(build\b|drive\b|test\b.*(integration_test|\s-d\s))',
                'light': r'\bdart(vm)?\s.*flutter_tools\.snapshot\s+test\b',
                'what': r'flutter_tools\.snapshot\s+(.*)'},
            'hook': {
                'heavy_pattern': rf'\bflutter\s+(build|run|drive)\b|\bflutter\s+test\b{seg}(integration_test|\s-d\s)',
                'light_pattern': r'\bflutter\s+test\b',
                'inject_flags': [{'class': 'light', 'after': r'\bflutter\s+test\b', 'flags': f'-j {jobs}',
                                  'unless': r'\s(-j|--concurrency|--help|-h\b)'}],
                'nice': 10},
            'full_suite_guard': {
                'pattern': r'\bflutter\s+test\b',
                'exempt': r'\.dart\b|--(plain-)?name\b|integration_test|test/\S+|--help|(^|\s)-h(\s|$)',
                'message': 'heavy-gate: a full `flutter test` suite is blocked on this shared machine (it can take '
                           '20+ minutes and starve other agents). Run only the test files your change touches, e.g. '
                           f'`flutter test -j {jobs} --no-pub test/foo_test.dart`. If the full suite is really needed, '
                           'prefix the command with `ALLOW_FULL_SUITE=1`.'},
        },
        'docker': {
            'label': 'Docker', 'color': '#00b894',
            'detect': {'heavy': r'(^|/)docker\s+(build|buildx\s+build|run)\b|(^|/)docker[- ]compose\b[^\n]*(up|build)\b'},
            'hook': {
                'heavy_pattern': rf'\bdocker[- ]compose\b{seg}\s(up|build)\b|\bdocker\s+(build|buildx\s+build|run)\b',
                'inject_flags': [{'after': r'\bdocker\s+run\b', 'flags': f'--cpus={max(2, min(4, procs // 2))}',
                                  'unless': r'\s(--cpus|--cpuset-cpus)\b'}],
                'nice': 10},
        },
        'go': {
            **fast, 'label': 'Go', 'color': '#f47230', 'max_concurrent': 2,
            'detect': {'heavy': r'(^|/)go\s+(test|build)\b|(^|/)go\s+run\s+.*(generate|gqlgen|sqlc)\b|(^|/)golangci-lint\s+run\b'},
            'hook': {
                'heavy_pattern': r'\bgo\s+(test|build)\b|\bgo\s+run\s+\S*(generate|gqlgen|sqlc)\b|\bgolangci-lint\s+run\b',
                'inject_flags': [{'after': r'\bgolangci-lint\s+run\b',
                                  'flags': f'--concurrency={max(2, min(4, procs // 2))}',
                                  'unless': r'\s(--concurrency|-j)\b'}],
                'env': {'GOMAXPROCS': str(procs)}, 'nice': 10},
            'full_suite_guard': {
                'pattern': rf'\bgo\s+test\b{seg}\s\./\.\.\.(?=\s|$|[|;&])',
                'message': 'heavy-gate: a full `go test ./...` is blocked on this shared machine. Run only the '
                           'packages your change touches, e.g. `go test ./internal/<pkg>/...`. If the full suite is '
                           'really needed, prefix the command with `ALLOW_FULL_SUITE=1`.'},
        },
        'browser': {
            'label': 'Browser', 'color': '#f2a600', 'aliases': ['chrome', 'playwright'],
            'detect': {'heavy': r'Chrom[^\n]*\s--headless', 'exclude': r'--type='},
            'hook': {'heavy_pattern': r'\bplaywright\s+(test|screenshot|pdf|open)\b', 'nice': 10},
        },
        'node': {
            **fast, 'label': 'Node', 'color': '#84cc16', 'max_concurrent': 1, 'light_max_concurrent': 2,
            'aliases': ['npm', 'pnpm', 'bun', 'vite'],
            # shortcut: matches tools run from node_modules only; add your global binaries if you use them
            'detect': {'heavy': r'node_modules/\S*\b(next|vite|nuxt|astro|webpack|turbo)\b.*\sbuild\b',
                       'light': r'node_modules/\S*\b(vitest|jest)\b'},
            'hook': {'heavy_pattern': r'\b(next|vite|nuxt|astro|webpack|turbo)\s+build\b'
                                      r'|\b(npm|pnpm|yarn|bun)\s+(run\s+)?build\b',
                     'light_pattern': r'\b(vitest|jest)\b|\b(npm|pnpm|yarn|bun)\s+(run\s+)?test\b',
                     'env': {'NODE_OPTIONS': f'--max-old-space-size={heap}'}, 'nice': 10},
        },
        'rust': {
            **fast, 'label': 'Rust', 'color': '#e05d8a', 'max_concurrent': 1, 'aliases': ['cargo'],
            'detect': {'heavy': r'(^|/)cargo\s+(build|test|run|bench|clippy|nextest)\b'},
            'hook': {'heavy_pattern': r'\bcargo\s+(build|test|bench|clippy|nextest)\b',
                     'env': {'CARGO_BUILD_JOBS': str(procs)}, 'nice': 10},
        },
        'python': {
            **fast, 'label': 'Python', 'color': '#a78bfa', 'max_concurrent': 2, 'aliases': ['pytest', 'uv'],
            'detect': {'heavy': r'(^|/|\s)pytest\b'},
            'hook': {'heavy_pattern': r'\bpytest\b', 'nice': 10},
        },
        'xcode': {
            **fast, 'label': 'Xcode', 'color': '#22b8cf', 'max_concurrent': 1, 'aliases': ['xcodebuild', 'swift'],
            'detect': {'heavy': r'(^|/)(xcodebuild\s|swift-build\b)', 'exclude': r'\s-(list|showBuildSettings|version)\b'},
            'hook': {'heavy_pattern': rf'\bxcodebuild\b(?!{seg}\s-(list|showBuildSettings|version)\b)|\bswift\s+(build|test)\b',
                     'inject_flags': [{'after': r'\bxcodebuild\b', 'flags': f'-jobs {procs}', 'unless': r'\s-jobs\b'}],
                     'nice': 10},
        },
    }


def defaults(host=None, toolchains=None, enable=None):
    """The config `heavy-gate init` writes: every preset, the detected ones enabled."""
    host = host or detect_host()
    found = detect_toolchains() if toolchains is None else toolchains
    queues = presets(host)
    on = set(enable) if enable is not None else {k for k in queues if found.get(k)}
    return {
        'version': 1,
        'host': host,
        'state_dir': '~/.cache/heavy-gate',
        'dashboard': {'port': 8765},
        'domains': ['~/Developer', '~/Projects'],
        'limits': tune(host),
        'owners': {},
        't3_discovery': True,
        'auto_queues': dict(AUTO_DEFAULTS),
        'queues': {k: {'enabled': k in on, **q} for k, q in queues.items()},
    }


def resolve(user, host=None, toolchains=None):
    """A user config with every default filled in. Raises ValueError on an unusable queue."""
    host = host or user.get('host') or detect_host()
    base = defaults(host, toolchains if toolchains is not None else ({} if 'queues' in user else None))
    cfg = {**base, **user, 'host': host, 'limits': {**base['limits'], **user.get('limits', {})},
           'auto_queues': {**AUTO_DEFAULTS, **user.get('auto_queues', {})}}
    pre = presets(host)
    cfg['queues'] = {}
    for key, q in (user.get('queues') or base['queues']).items():
        if not KEY_RE.fullmatch(key):
            raise ValueError(f'queue name {key!r}: use lowercase letters, digits and _')
        p = pre.get(key, {})
        cfg['queues'][key] = {**QUEUE_DEFAULTS, 'label': key.title(), **p, **q,
                              'hook': {**p.get('hook', {}), **q.get('hook', {})},
                              'detect': {**p.get('detect', {}), **q.get('detect', {})}, 'key': key}
    return cfg


def load(path=None):
    path = path or config_path()
    try:
        with open(path) as f:
            user = json.load(f)
    except FileNotFoundError:
        user = {}
    return resolve(user)


def save(cfg, path=None):
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)
    return path


def enabled(cfg):
    return {k: q for k, q in cfg['queues'].items() if q.get('enabled', True)}


def find_queue(cfg, name):
    """'flutter-light' -> ('flutter', 'light'); aliases resolve to their queue. None when unknown."""
    cls = 'heavy'
    if name.endswith('-light'):
        name, cls = name[:-6], 'light'
    if name in cfg['queues']:  # a queue's own name beats another queue's alias
        return name, cls
    for key, q in cfg['queues'].items():
        if name == key or name in q.get('aliases', []):
            return key, cls
    return None


def state_dir(cfg):
    return os.path.expanduser(os.environ.get('HEAVY_GATE_DIR') or cfg.get('state_dir') or '~/.cache/heavy-gate')


def preset_queue(cfg, key):
    """A preset's full queue config, with the user's overrides when config.json lists it."""
    q = cfg['queues'].get(key) or {**QUEUE_DEFAULTS, 'label': key.title(), **presets(cfg['host'])[key], 'key': key}
    return {**q, 'enabled': True, 'auto': True}


def dynamic_queue(cfg, rec):
    if rec['source'] == 'preset':
        return preset_queue(cfg, rec['key'])
    return {**QUEUE_DEFAULTS, **DYNAMIC_QUEUE, 'label': rec['label'], 'color': rec['color'],
            'aliases': rec.get('aliases', []), 'key': rec['key']}


def dynamic_dir(cfg):
    return os.path.join(state_dir(cfg), 'dynamic')


def load_dynamic(cfg, now=None):
    """Registered auto-queues, key -> record. Records older than ttl_s are deleted. Never touches config.json."""
    d, now = dynamic_dir(cfg), now or time.time()
    out = {}
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if not n.endswith('.json'):
            continue
        path = os.path.join(d, n)
        try:
            with open(path) as f:
                rec = json.load(f)
            key = rec['key']
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if now - rec.get('last_seen', 0) > cfg['auto_queues']['ttl_s']:
            try:
                os.remove(path)
            except OSError:
                pass
        elif n == f'{key}.json':
            out[key] = rec
    return out


def with_dynamic(cfg, now=None):
    """cfg with every live auto-queue added to its queues, enabled."""
    if not cfg['auto_queues']['enabled']:
        return cfg
    dyn = {k: dynamic_queue(cfg, r) for k, r in load_dynamic(cfg, now).items()}
    return {**cfg, 'queues': {**cfg['queues'], **dyn}} if dyn else cfg


def _save_dynamic(cfg, rec):
    d = dynamic_dir(cfg)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{rec['key']}.json")
    with open(path + '.tmp', 'w') as f:
        json.dump(rec, f)
    os.replace(path + '.tmp', path)


def _touch(cfg, dyn, key, source, label, now, alias=None):
    """Create or refresh one registry record; True when it is new."""
    rec = dyn.get(key)
    new = rec is None
    rec = rec or {'key': key, 'label': label, 'color': QUEUE_DEFAULTS['color'], 'source': source, 'created_at': int(now)}
    rec['last_seen'] = int(now)
    if alias and alias not in rec.setdefault('aliases', []):
        rec['aliases'] = (rec['aliases'] + [alias])[-50:]  # names routed to `other`, so the dashboard can map waiters
    _save_dynamic(cfg, rec)
    dyn[key] = rec
    return new


def resolve_queue(cfg, name, now=None):
    """'go', 'cargo-light', 'mytool'... -> (key, cls, queue config, note or None). Raises ValueError when refused.

    1. an enabled queue or alias; 2. a known preset left disabled, turned on for this machine for ttl_s;
    3. an unknown name, given its own lock-only queue up to max_dynamic, then the shared `other` queue."""
    auto, now = cfg['auto_queues'], now or time.time()
    hit = find_queue(cfg, name)
    if hit and cfg['queues'][hit[0]].get('enabled', True):
        return hit[0], hit[1], cfg['queues'][hit[0]], None
    preset = find_queue({'queues': {k: cfg['queues'].get(k, p) for k, p in presets(cfg['host']).items()}}, name)
    if not auto['enabled'] or (hit and not preset):
        if hit:  # disabled: never blocks
            return hit[0], hit[1], cfg['queues'][hit[0]], None
        raise ValueError(f"unknown queue {name!r}; queues: {', '.join(enabled(cfg))}")
    dyn = load_dynamic(cfg, now)
    if preset:
        key, cls = preset
        q = preset_queue(cfg, key)
        new = _touch(cfg, dyn, key, 'preset', q['label'], now)
        return key, cls, q, f'auto-queue enabled preset: {key}' if new else None
    cls = 'heavy'
    if name.endswith('-light'):
        name, cls = name[:-6], 'light'
    if not DYNAMIC_RE.fullmatch(name) or name in RESERVED:
        raise ValueError(f'invalid queue name {name!r}: use 2-21 lowercase letters, digits, - or _, starting with a letter')
    if name in dyn or name in dyn.get('other', {}).get('aliases', []):
        key = name if name in dyn else 'other'
        _touch(cfg, dyn, key, None, None, now)
        return key, cls, dynamic_queue(cfg, dyn[key]), None
    # shortcut: two first calls at the same instant may both pass the count; fine for a cap of a few queues
    n = sum(r['source'] == 'dynamic' for r in dyn.values())
    if n < auto['max_dynamic']:
        _touch(cfg, dyn, name, 'dynamic', name.title(), now)
        return name, cls, dynamic_queue(cfg, dyn[name]), f"auto-queue created: {name} ({n + 1}/{auto['max_dynamic']})"
    _touch(cfg, dyn, 'other', 'other', 'Other', now, alias=name)
    return 'other', cls, dynamic_queue(cfg, dyn['other']), f'auto-queue cap reached -> other (requested: {name})'
