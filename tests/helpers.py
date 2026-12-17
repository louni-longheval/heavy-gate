import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, 'bin')
sys.path.insert(0, os.path.join(ROOT, 'lib'))

from heavy_gate import config  # noqa: E402

MAC16 = {'os': 'darwin', 'arch': 'arm64', 'cores': 10, 'ram_gb': 16}
# Limits no real machine reaches, so CLI tests do not depend on the load of the box running them.
OPEN_LIMITS = {'load_max': 10**6, 'load_calm': 10**6, 'swap_max_mb': 10**9, 'swap_warn_mb': 10**9,
               'swap_calm_mb': 10**9, 'pressure_warn': 99, 'pressure_crit': 99}


def load_bin(name):
    """Import an extension-less script from bin/ as a module."""
    path = os.path.join(BIN, name)
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'), path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def cfg_with(queues=None, enable=('flutter', 'go', 'docker', 'browser'), **over):
    """A resolved config for a 10-core 16 GB Mac, with the given presets on and extra queues."""
    user = config.defaults(MAC16, {}, enable)
    if queues:
        user['queues'].update(queues)
    user.update(over)
    return config.resolve(user)


def temp_env(user_cfg):
    """A temp dir holding config.json + state, and the env pointing heavy-gate at them."""
    d = tempfile.mkdtemp()
    path = os.path.join(d, 'config.json')
    with open(path, 'w') as f:
        json.dump(user_cfg, f)
    env = dict(os.environ, HEAVY_GATE_CONFIG=path, HEAVY_GATE_DIR=os.path.join(d, 'state'))
    env.pop('HEAVY_GATE_QUIET_OK', None)
    return d, env


def metrics(load=1.0, swap=0, pressure=1):
    return {'load': [load, load, load], 'swap_used': swap, 'swap_total': 8192, 'pressure': pressure}


def job(kind, cls='heavy', pid=1):
    return {'pid': pid, 'kind': kind, 'cls': cls, 'what': kind}
