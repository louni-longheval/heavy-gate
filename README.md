# heavy-gate

A local load balancer for machines that run several coding agents at once.

Four agents on one laptop each decide to run a test suite, a Docker build and a headless browser at the
same moment. The machine starts swapping, the container VM crashes, and every job takes three times as
long. heavy-gate puts a queue in front of those heavy commands: each agent waits its turn, and jobs only
start when the machine has room for them.

- `heavy-gate <queue>` blocks until there is a slot, then exits 0. Put it in front of a heavy command.
- `heavy-gate-hook` is a Claude Code `PreToolUse` hook that adds the gate for the agent, caps threads,
  renices the job and blocks accidental full test suites.
- `lb-dashboard` is a live web view of queues, jobs, load and history at http://127.0.0.1:8765.

No dependencies: Python 3.8+ standard library, POSIX shell, one self-contained HTML page. macOS (Apple
Silicon and Intel) is the main target; Linux works too, reading `/proc`.

## Table of Contents

- [Why heavy-gate? (Benchmarks & Analysis)](#why-heavy-gate-benchmarks--analysis)
- [Screenshots](#screenshots)
- [Quickstart](#quickstart)
- [How a job gets in](#how-a-job-gets-in)
- [Auto-tuning](#auto-tuning)
- [Configuration](#configuration)
- [Commands](#commands)
- [The Claude Code hook](#the-claude-code-hook)
- [Dashboard](#dashboard)
- [Architecture](#architecture)
- [Tests](#tests)
- [Uninstall](#uninstall)

## Why heavy-gate? (Benchmarks & Analysis)

Measured across **401 real jobs over 5h 15m** on an Apple M1 Pro (10 cores / 16 GB RAM) running 4–6 coding agents simultaneously:

![Measured performance: sequential vs 2-job sweet spot vs 3+ parallel saturation](docs/benchmarks.png)

1. **Agents resume coding faster with FIFO queuing:** Even if 3 parallel jobs took *only* 3× longer each (30 s instead of 10 s), all 3 agents stay blocked until `t = 30 s` (30 s average wait). With a queue, Agent 1 resumes coding at `10 s`, Agent 2 at `20 s`, Agent 3 at `30 s` (**20 s average wait — 33% less agent idle time**).
2. **RAM contention is non-linear (4.6× average slowdown at 3+ jobs):** Once 16 GB RAM spills into SSD swap, average job duration jumps from **20.9 s** (isolated) to **95.2 s** (3+ simultaneous jobs) — even the last job finishes slower than running sequentially.
3. **Zero crashes under load:** Unthrottled parallel runs hit load > 100, OOM-killed test runners, and crashed the container VM. With `heavy-gate`, peak load stays bounded and **0 jobs crash**.
4. **Holds the 2-job sweet spot:** At 2 concurrent light jobs, per-job latency rises only +43% (`7.0 s → 10.0 s` median) while doubling concurrency (**+40% net throughput**).

```mermaid
flowchart LR
  A["Coding Agents<br/>(Claude, Codex, Cursor)"] --> B["PreToolUse Hook /<br/>heavy-gate CLI"]
  B -->|"Full suite guard"| X["Blocked unless<br/>ALLOW_FULL_SUITE=1"]
  B -->|"Queue + nice + caps"| C["heavy-gate<br/>(per-queue lock + load/RAM/swap guard)"]
  C -->|"1–2 slots"| D["Host Machine<br/>(CPU + RAM + Swap)"]
  C -.->|"events.log + kqueue"| E["lb-dashboard<br/>(SSE live UI :8765)"]
```

## Screenshots

**Live dashboard (dark mode)** — real-time SSE stream, soft-log load & swap charts with threshold gradient, connected FIFO node queues, and per-thread activity bars:

![heavy-gate live dashboard in dark mode](docs/dashboard-dark.png)

**Light mode & frozen blocked state** — when load or swap hits the limit, queues freeze with the culprit process named directly on the gate:

![heavy-gate dashboard in light mode with frozen blocked queues](docs/dashboard-light-frozen.png)

**5-tier pixel workshop** — 30 fps isometric scene that escalates from calm coffee break (Level 0) to 6 panicked workers running around a burning workshop (Level 4):

![The dashboard's pixel workshop at its five load levels](docs/workshop-tiers.png)

## Quickstart

```sh
git clone https://github.com/louni-longheval/heavy-gate.git && cd heavy-gate
./install.sh --dry-run   # see what it would do
./install.sh             # install
```

The installer:

1. copies `bin/` and `lib/` to `~/.local/share/heavy-gate` and links `heavy-gate`, `heavy-gate-hook` and
   `lb-dashboard` into `~/.local/bin` (a regular file already there is kept as `<name>.bak.<epoch>`);
2. runs `heavy-gate init` when `~/.config/heavy-gate/config.json` does not exist yet;
3. adds the hook to `~/.claude/settings.json`, after backing it up (`--no-hook` skips this);
4. on macOS, starts the dashboard at login with a LaunchAgent (`--no-service` skips this).

Then paste [`templates/AGENT_RULES.md`](templates/AGENT_RULES.md) into your `CLAUDE.md` or `AGENTS.md`
so agents that do not go through the hook use the gate too.

Use it by hand:

```sh
heavy-gate go && go test ./internal/billing/...
heavy-gate flutter-light && flutter test -j 2 test/cart_test.dart
heavy-gate docker 600 && docker compose up -d   # give up after 10 minutes (exit 1)
```

## How a job gets in

Each queue has a lock directory. Waiters take turns on it, and a job that passes holds it for `lock_ttl`
seconds, long enough to show up in `ps` before the next waiter looks. Then a waiter only goes when all of
these hold:

| Check | Default on a 10-core, 16 GB Mac |
| --- | --- |
| No measurement window (`heavy-gate quiet`) | |
| 1-minute load below `load_max` | 30 |
| Memory pressure below `pressure_crit` | 4 (macOS critical) |
| Swap used below `swap_max_mb` | 5000 MB |
| Under memory warning (`pressure_warn` or `swap_warn_mb`), no other counted job is running anywhere. One job alone always passes, so nothing deadlocks. | 2 / 4000 MB |
| The queue has a free slot: `max_concurrent` when the machine is calm, 1 otherwise | |

"Calm" means load below `load_calm`, swap below `swap_calm_mb`, no memory warning, and no job from
another queue running. Queues with a `-light` lane (`flutter-light`, `node-light`) let light jobs share
the machine: they wait for heavy jobs of their queue, and run `light_max_concurrent` at a time when calm.

Jobs are counted by matching `ps` command lines against each queue's `detect` rules, so trivial
subcommands (`flutter analyze`, `go env`, `xcodebuild -list`) never take a slot. Queues without
`max_concurrent` (Docker, browser by default) only serialize their starts through the lock.

The gate prints why it waits every 2 minutes and writes one line per event to
`~/.cache/heavy-gate/events.log`.

## Auto-tuning

`heavy-gate init` reads the host (cores, RAM, OS) and the toolchains on your `PATH`, then writes a
config with limits scaled to the machine and the matching presets turned on.

| | 8 GB | 16 GB | 32 GB | 64 GB+ |
| --- | --- | --- | --- | --- |
| `swap_max_mb` / `swap_warn_mb` | 3000 / 2000 | 5000 / 4000 | 8000 / 6000 | 12000 / 9000 |

- `load_max`: `max(12, cores × 3)` on macOS (its background work alone keeps the load high),
  `max(8, cores × 2)` on Linux. `load_calm`: `round(cores × 1.5)`.
- Flutter test workers (`-j`): `min(cores ÷ 4, RAM ÷ 8 GB)`, at least 1.
- `GOMAXPROCS`, `CARGO_BUILD_JOBS`, `xcodebuild -jobs`: `round(cores × 0.6)`, at least 2.
- Node heap (`NODE_OPTIONS=--max-old-space-size`): a quarter of RAM, between 1 and 8 GB.

```sh
heavy-gate init --detect        # what it found
heavy-gate init --print         # the config it would write
heavy-gate init --queues go,docker --force   # choose the presets yourself
```

Presets (aliases in brackets): `flutter`, `go`, `docker`, `browser` (`chrome`, `playwright`), `node` (`npm`,
`pnpm`, `bun`, `vite`), `rust` (`cargo`), `python` (`pytest`, `uv`), `xcode` (`xcodebuild`, `swift`). `gradle` is detected and reported, with no preset yet.

## Configuration

`~/.config/heavy-gate/config.json` (or the path in `HEAVY_GATE_CONFIG`). Every preset is in it; turn one
on or off with `"enabled"`. Fields you leave out come from the preset of the same name, or from generic
defaults, so a custom queue can be a few lines.

```json
{
  "domains": ["~/Developer", "~/Projects"],
  "limits": {"load_max": 30, "load_calm": 15, "swap_max_mb": 5000, "swap_warn_mb": 4000,
             "swap_calm_mb": 3000, "pressure_warn": 2, "pressure_crit": 4},
  "owners": {"payments-api": "Payments agent"},
  "t3_discovery": true,
  "queues": {
    "go": {"enabled": true, "max_concurrent": 2},
    "rust": {"enabled": true},
    "mytool": {
      "label": "My tool",
      "color": "#ff6b6b",
      "aliases": ["mt"],
      "max_concurrent": 1,
      "lock_ttl": 15,
      "poll_step": 3,
      "early_release_s": 5,
      "detect": {"heavy": "(^|/)mytool\\s+(build|bench)\\b", "light": "(^|/)mytool\\s+check\\b"},
      "hook": {
        "heavy_pattern": "\\bmytool\\s+(build|bench)\\b",
        "light_pattern": "\\bmytool\\s+check\\b",
        "inject_flags": [{"after": "\\bmytool\\s+build\\b", "flags": "--jobs 4", "unless": "\\s--jobs\\b"}],
        "env": {"MYTOOL_THREADS": "4"},
        "nice": 10
      },
      "full_suite_guard": {
        "pattern": "\\bmytool\\s+bench\\b",
        "exempt": "--only\\b",
        "message": "Run one benchmark with --only <name>, or prefix ALLOW_FULL_SUITE=1."
      }
    }
  }
}
```

Note that `queues` lists every queue you want: a preset you remove from the file is gone, not reset.

Queue fields:

| Field | Meaning |
| --- | --- |
| `label`, `color`, `aliases` | Name and color on the dashboard; other names the gate accepts. |
| `lock_ttl`, `poll_step` | Seconds a passed job holds the lock; seconds between checks while waiting. |
| `early_release_s` | Release the lock this many seconds after a pass if the queue is free again (needs `detect`). |
| `max_concurrent`, `light_max_concurrent` | Slots for heavy and light jobs on a calm machine (1 otherwise). Leave out for lock-only queues. |
| `detect.heavy`, `detect.light`, `detect.exclude`, `detect.what` | Regexes on `ps` command lines. `what`'s first group is the job's short description. Shell wrappers (`sh -c ...`) never count. |
| `hook.heavy_pattern`, `hook.light_pattern` | Regexes on the agent's command (quoted strings and heredocs removed) that route it to this queue. |
| `hook.inject_flags` | `{after, flags, unless, class}`: add `flags` after the `after` match unless `unless` matches; `class` limits it to `heavy` or `light` jobs. |
| `hook.env`, `hook.nice` | Variables exported before the job; `renice +nice` for the job's shell. |
| `full_suite_guard` | `{pattern, exempt, message}`: deny a command matching `pattern` unless `exempt` matches the rest of that command. `ALLOW_FULL_SUITE=1` overrides. |

Top-level fields:

- `domains`: folders where the hook acts (the working directory or a path in the command). `["*"]`
  means everywhere. Worktrees in other folders (for example `~/.t3/worktrees`) need their own entry.
- `owners`: path or container-name fragment → a name shown on the dashboard.
- `t3_discovery`: name jobs after T3 Code threads when `~/.t3/userdata/statev2.sqlite` exists; skipped
  silently otherwise.
- `state_dir` (default `~/.cache/heavy-gate`, or `HEAVY_GATE_DIR`), `dashboard.port` (default 8765).
- `auto_queues` (default `{"enabled": true, "max_dynamic": 3, "ttl_s": 86400, "dashboard_window_s": 3600}`):
  what `heavy-gate <name>` does when `<name>` is not an enabled queue. A disabled preset (or its alias) is
  turned on for this machine. Any other name matching `[a-z][a-z0-9_-]{1,20}` gets its own lock-only queue
  (one job at a time, under the global limits), up to `max_dynamic` of them; later names share one queue,
  `other`. Other names exit 2. Auto-queues live in `<state_dir>/dynamic/`, never in `config.json`, expire
  `ttl_s` after their last call, and show on the dashboard with an `auto` tag while in use (a job, a
  waiter, a held lock, or a call within `dashboard_window_s`). `"enabled": false` restores the strict
  behavior: unknown names exit 2 and disabled queues pass at once.

## Commands

```text
heavy-gate <queue>[-light] [max_wait_s]   wait for a slot (default max 3600 s; exit 1 on give-up)
heavy-gate init [--print|--detect] [--force] [--queues a,b]
heavy-gate status                          load, limits, and each queue's jobs and waiters
heavy-gate quiet <minutes> <reason>        hold every new heavy job, e.g. while you benchmark
heavy-gate unquiet
lb-dashboard [port]
```

During a measurement window, `HEAVY_GATE_QUIET_OK=1 heavy-gate <queue>` lets your own job through.
Add a note to the dashboard's event log with
`echo "$(date +%s) lb 0 note <text>" >> ~/.cache/heavy-gate/events.log`.

## The Claude Code hook

For every Bash command an agent runs inside a domain, the hook:

1. denies it if it is an accidental full suite (`flutter test` with no file, `go test ./...`), with a
   message telling the agent what to run instead, unless the command contains `ALLOW_FULL_SUITE=1`;
2. if it matches a queue, rewrites it to
   `heavy-gate <queue> && { renice +10 $$; export GOMAXPROCS=6; <command>; }`, with the queue's flags
   injected (`flutter test` → `flutter test -j 2`);
3. if the agent already wrote `heavy-gate flutter && flutter test test/a_test.dart`, moves it to the
   light lane and adds the missing flags.

Commit messages and heredocs that mention `go test` are left alone. A broken config or bad input never
blocks the agent: the hook prints a warning and lets the command run unchanged.

## Dashboard

`lb-dashboard` serves one page and two endpoints: `/api/state` (the latest snapshot) and `/api/stream`
(Server-Sent Events, pushed on every sample). On macOS a kqueue watch on the state folder wakes the
sampler the moment a job queues or passes; elsewhere it samples every 2 seconds.

The page shows load and swap history on a log time axis (24 hours kept, peaks preserved) with a soft-log
Y axis and a calm → amber → red gradient, CPU usage split into user and system time (`iostat` on macOS,
`/proc/stat` on Linux), one node graph per queue with the running job and its waiters in order, a card
per agent thread, a timeline, finished jobs, Docker containers, top processes and the event log.
Queues, labels, colors and limits all come from `config.json`. The header's pixel workshop shows the
machine's state at five levels; `?tier=0`–`4` forces one. Light and dark themes follow the system or
the toggle, and `prefers-reduced-motion` stops the animations.

## Architecture

```text
bin/heavy-gate        gate CLI: lock per queue, admission loop, init/status/quiet
bin/heavy-gate-hook   Claude Code PreToolUse hook
bin/lb-dashboard      HTTP + SSE server, process sampler, history and activity logs
bin/lb-dashboard.html the page (no build step, no external assets)
lib/heavy_gate/config.py   host detection, auto-tuning, presets, config loading
lib/heavy_gate/core.py     metrics (sysctl, vm_stat, /proc), job detection, admission rule
install.sh            installer
templates/AGENT_RULES.md   rules snippet for CLAUDE.md / AGENTS.md
tests/                unittest suite
```

State lives in `~/.cache/heavy-gate`: `<queue>.lock` directories, `quiet`, `events.log`,
`history.jsonl` (rewritten to 24 hours at dashboard start) and `activity.jsonl`. The two logs grow by
about 100–200 bytes per job and are not trimmed.

## Tests

```sh
python3 -m unittest discover -s tests
```

They cover auto-tuning for 8–64 GB hosts on macOS and Linux, presets and custom queues, the admission
rule (slots, light lanes, the cross-queue memory guard, measurement windows), the gate end to end, the
hook (domains, routing, flag injection, full-suite guard, already-gated commands), the dashboard's
parsers, snapshots, HTTP and SSE endpoints, the page's JavaScript syntax (`node --check`, skipped
without Node) and the installer in a throwaway `HOME`. The gate tests use limits no machine reaches,
so they pass on a busy box.

## Uninstall

```sh
rm ~/.local/bin/{heavy-gate,heavy-gate-hook,lb-dashboard}
rm -rf ~/.local/share/heavy-gate ~/.cache/heavy-gate ~/.config/heavy-gate
launchctl bootout gui/$(id -u)/dev.heavy-gate.dashboard; rm ~/Library/LaunchAgents/dev.heavy-gate.dashboard.plist
```

Then remove the `heavy-gate-hook` entry from `~/.claude/settings.json`.

## License

MIT
