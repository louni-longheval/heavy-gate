# Shared machine: queue heavy commands through heavy-gate

This machine runs several coding agents at once. heavy-gate queues their heavy work (builds, test
suites, containers, headless browsers) so they stop starving each other. Paste this section into
`CLAUDE.md`, `AGENTS.md` or your agent's rules file, and keep the queue names in step with
`~/.config/heavy-gate/config.json`.

Prefix every heavy command with the gate, in the same shell command:

- `heavy-gate flutter-light && flutter test -j 2 --no-pub test/a_test.dart` (unit and widget tests)
- `heavy-gate flutter && <flutter build | run | drive, integration tests, -d <device>>`
- `heavy-gate go && go test ./internal/<pkg>/...`
- `heavy-gate docker && <docker compose up | build, docker build>`
- `heavy-gate browser && <Playwright, headless Chrome>`
- `heavy-gate node && pnpm build` · `heavy-gate node-light && pnpm vitest run src/foo.test.ts`
- `heavy-gate rust && cargo test -p <crate>` · `heavy-gate python && pytest tests/test_foo.py`
- `heavy-gate xcode && xcodebuild ...`

Rules:

- The gate may wait because of high load, memory pressure, another job in the same queue, or a
  measurement window. Let it wait; never bypass it. It prints the reason every 2 minutes.
  `heavy-gate <queue> 600` caps the wait; exit code 1 means it gave up.
- Never run a full test suite (`flutter test` with no file, `go test ./...`). Run only the test files or
  packages your change touches. The Claude Code hook blocks full suites unless the command starts with
  `ALLOW_FULL_SUITE=1`; use that only when a full run is truly needed.
- Never start two heavy commands in parallel.
- Sub-agents you start follow these rules too: put them in their brief.
- Stop the Docker stacks, dev servers and simulators you started once you no longer need them.
- Live queue and load: http://127.0.0.1:8765
