"""Machine metrics, heavy-job detection and the admission rule shared by heavy-gate and lb-dashboard.
macOS first (sysctl, vm_stat); Linux reads /proc."""
import os
import re
import subprocess
import sys
import time

IS_MAC = sys.platform == 'darwin'
# A shell running a command (`zsh -c ...`) or a #!/bin/sh PATH wrapper (`/bin/sh ~/.local/bin/go ...`) is not the job itself.
SHELL_WRAPPER = re.compile(r'^(\S*/)?(ba|z|da|k)?sh\s+(-\S+\s+)*-\w*c\b')
SHELL_PROC = re.compile(r'^(\S*/)?(ba|z|da|k)?sh\b')
GATE_PROC = re.compile(r'(^|/)heavy-gate\s+(\S+)')


def run(cmd, timeout=6):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def parse_swapusage(s):
    """sysctl vm.swapusage -> (used, total) MB"""
    nums = re.findall(r'=\s*([\d.]+)M', s)
    return (float(nums[1]), float(nums[0])) if len(nums) >= 2 else (0.0, 0.0)


def parse_meminfo(text):
    """/proc/meminfo -> {field: kB}"""
    return {k: int(v) for k, v in re.findall(r'^(\w+):\s+(\d+)', text, re.M)}


def meminfo():
    try:
        with open('/proc/meminfo') as f:
            return parse_meminfo(f.read())
    except OSError:
        return {}


def linux_pressure(m):
    """macOS-style pressure level (1 normal, 2 warning, 4 critical) from the share of memory still available."""
    avail = m.get('MemAvailable', 0) / max(1, m.get('MemTotal', 1))
    return 4 if avail < .05 else 2 if avail < .15 else 1


def swap_mb():
    if IS_MAC:
        return parse_swapusage(run(['sysctl', '-n', 'vm.swapusage']))
    m = meminfo()
    return (m.get('SwapTotal', 0) - m.get('SwapFree', 0)) / 1024, m.get('SwapTotal', 0) / 1024


def pressure():
    if IS_MAC:
        try:
            return int(run(['sysctl', '-n', 'kern.memorystatus_vm_pressure_level']))
        except ValueError:
            return 1
    return linux_pressure(meminfo())


def memory():
    """RAM in use, without the file cache the OS gives back on demand."""
    if IS_MAC:
        out = run(['vm_stat'])
        page = int((re.search(r'page size of (\d+)', out) or [0, 16384])[1])
        pages = {k.strip(): int(v) for k, v in re.findall(r'^([^:]+):\s+(\d+)\.?$', out, re.M)}
        total = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        free = pages.get('Pages free', 0) + pages.get('Pages inactive', 0) + pages.get('Pages speculative', 0)
        used = total - free * page
    else:
        m = meminfo()
        total, used = m.get('MemTotal', 0) * 1024, (m.get('MemTotal', 0) - m.get('MemAvailable', 0)) * 1024
    return {'used_gb': round(used / 2**30, 1), 'total_gb': round(total / 2**30)}


def metrics():
    used, total = swap_mb()
    return {'load': list(os.getloadavg()), 'swap_used': used, 'swap_total': total, 'pressure': pressure()}


def etime_s(s):
    """ps etime [[dd-]hh:]mm:ss -> seconds"""
    days, _, rest = s.rpartition('-')
    parts = [int(x) for x in rest.split(':')]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def processes():
    rows = []
    for line in run(['ps', '-Ao', 'pid=,ppid=,pcpu=,rss=,etime=,args=']).splitlines():
        p = line.split(None, 5)
        if len(p) == 6:
            try:
                rows.append({'pid': int(p[0]), 'ppid': int(p[1]), 'cpu': float(p[2]), 'rss_mb': int(p[3]) // 1024,
                             'age_s': etime_s(p[4]), 'args': p[5]})
            except ValueError:
                continue
    return rows


def describe(args, q):
    """Short text for a job: the `what` group of its rule, else the command without its --flags."""
    w = (q.get('detect') or {}).get('what')
    hit = re.search(w, args) if w else None
    words = hit.group(1).split() if hit else args.split()
    if not hit and words:
        words[0] = os.path.basename(words[0])
    text = ' '.join(x for x in words if not x.startswith('--'))
    return (f"{q['label'].lower()} {text}" if hit else text)[:90]


def match_job(args, queues):
    """(queue, 'heavy'|'light') when this command line is a heavy job of an enabled queue."""
    if SHELL_PROC.search(args) or GATE_PROC.search(args):
        return None
    for key, q in queues.items():
        d = q.get('detect') or {}
        if d.get('exclude') and re.search(d['exclude'], args):
            continue
        for cls in ('heavy', 'light'):
            if d.get(cls) and re.search(d[cls], args):
                return key, cls
    return None


def waiter_queue(args):
    """The queue a heavy-gate process waits for, or None (not a waiter, or a subcommand)."""
    m = None if SHELL_WRAPPER.search(args) else GATE_PROC.search(args)
    if m and not m.group(2).startswith('-') and m.group(2) not in ('init', 'status', 'quiet', 'unquiet', 'help'):
        return m.group(2)
    return None


def jobs_of(rows, queues):
    out = []
    for r in rows:
        hit = match_job(r['args'], queues)
        if hit:
            out.append(dict(r, kind=hit[0], cls=hit[1], what=describe(r['args'], queues[hit[0]])))
    if len(out) <= 1:
        return out
    # Drop nested child jobs spawned by an already-tracked parent job (e.g. codegen invoking `go build`).
    by_pid = {r['pid']: r['ppid'] for r in rows}
    job_pids = {j['pid'] for j in out}

    def has_job_ancestor(pid):
        cur = by_pid.get(pid, 0)
        for _ in range(8):
            if cur <= 1:
                return False
            if cur in job_pids:
                return True
            cur = by_pid.get(cur, 0)
        return False

    return [j for j in out if not has_job_ancestor(j['pid'])]


def read_quiet(state, now=None):
    """Measurement window: <state>/quiet holds '<until epoch>' then '<who, why>'."""
    try:
        with open(os.path.join(state, 'quiet')) as f:
            until, who = (f.read().split('\n') + [''])[:2]
        return {'until': int(until), 'who': who} if int(until) > (now or time.time()) else None
    except (OSError, ValueError):
        return None


def cpu_idle_pct():
    """Instantaneous CPU idle % (0-100), or None if unavailable. Only called when load is decaying."""
    if IS_MAC:
        out = run(['iostat', '-c', '2', '-w', '1', '-n', '0'], timeout=4)
        rows = [line.split() for line in out.splitlines() if len(line.split()) >= 3 and all(x.isdigit() for x in line.split()[:3])]
        return int(rows[-1][2]) if rows else None
    try:
        with open('/proc/stat') as f:
            a = [int(x) for x in f.readline().split()[1:9]]
        time.sleep(0.5)
        with open('/proc/stat') as f:
            b = [int(x) for x in f.readline().split()[1:9]]
        dt = max(1, sum(b) - sum(a))
        return round(100 * ((b[3] + b[4]) - (a[3] + a[4])) / dt)
    except OSError:
        return None


def global_block(limits, m, quiet, active_jobs=None):
    """Why no queue may start a job right now, or None."""
    if quiet:
        return f"measurement window until {time.strftime('%H:%M', time.localtime(quiet['until']))}: {quiet['who']}"
    if m['pressure'] >= limits['pressure_crit']:
        return 'memory pressure critical'
    swap_hard = limits.get('swap_hard_mb') or limits['swap_max_mb']
    if m['swap_used'] >= swap_hard:
        return f"swap {int(m['swap_used'])} MB >= {swap_hard}"
    if m['swap_used'] >= limits['swap_max_mb'] and m['pressure'] >= limits['pressure_warn']:
        return f"swap {int(m['swap_used'])} MB >= {limits['swap_max_mb']} (pressure {m['pressure']})"
    if m['load'][0] >= limits['load_max']:
        # Idle-CPU decay bypass: after a spike, 1-min load decays slowly even when the CPU is already idle.
        idle = m.get('cpu_idle')
        if (idle is not None and idle >= 50 and m['pressure'] < limits['pressure_warn']
                and active_jobs is not None and len(active_jobs) == 0):
            return None
        return f"load {int(m['load'][0])} >= {limits['load_max']}"
    return None


def busy(cfg, key, cls, m, jobs, quiet=None):
    """Why a new `cls` job of queue `key` must wait, or None when it may start."""
    limits, queues = cfg['limits'], cfg['queues']
    counted = [j for j in jobs if queues.get(j['kind'], {}).get('max_concurrent')]
    why = global_block(limits, m, None if os.environ.get('HEAVY_GATE_QUIET_OK') else quiet, counted)
    if why:
        return why
    q, swap, press = queues[key], m['swap_used'], m['pressure']
    # Under memory warning never stack two heavy jobs, across queues; one alone always passes so nothing deadlocks.
    if (press >= limits['pressure_warn'] or swap >= limits['swap_warn_mb']) and counted:
        return f'memory warning (pressure {press}, swap {int(swap)} MB) with {len(counted)} active job(s)'
    calm = (m['load'][0] < limits['load_calm'] and swap < limits['swap_calm_mb'] and press < limits['pressure_warn']
            and not any(j['kind'] != key for j in counted))
    mine = [j for j in jobs if j['kind'] == key]
    heavy = sum(j['cls'] == 'heavy' for j in mine)
    label = q.get('label', key)
    if cls == 'light':
        if heavy:
            return f'{heavy} heavy {label} job(s) running'
        cap, n, what = q.get('light_max_concurrent') or q.get('max_concurrent'), len(mine), f'light {label}'
    else:
        cap, n, what = q.get('max_concurrent'), len(mine), label
    if cap:
        cap = cap if calm else min(cap, 1)
        if n >= cap:
            return f'{n}/{cap} {what} job(s) running'
    return None


def log_event(state, kind, event, pid=None, where=None):
    """One line per event for lb-dashboard: epoch kind pid event cwd. shortcut: never trimmed, ~100 bytes a job."""
    with open(os.path.join(state, 'events.log'), 'a') as f:
        f.write(f'{int(time.time())} {kind} {pid or os.getpid()} {event} {where or os.getcwd()}\n')
