#!/bin/sh
# install.sh [--dry-run] [--no-hook] [--no-service]: install heavy-gate for the current user.
#   - copies bin/ and lib/ to ~/.local/share/heavy-gate and links heavy-gate, heavy-gate-hook, lb-dashboard
#     into ~/.local/bin (an existing regular file there is kept as <name>.bak.<epoch>);
#   - writes ~/.config/heavy-gate/config.json with `heavy-gate init` when there is none;
#   - adds the Claude Code PreToolUse hook to ~/.claude/settings.json, after a backup (--no-hook skips);
#   - on macOS, starts the dashboard as a LaunchAgent at login (--no-service skips).
# Override paths with HEAVY_GATE_SHARE, HEAVY_GATE_BIN, HEAVY_GATE_CONFIG, CLAUDE_SETTINGS.
set -eu

DRY=0 HOOK=1 SERVICE=1
for a in "$@"; do
  case $a in
    --dry-run) DRY=1 ;;
    --no-hook) HOOK=0 ;;
    --no-service) SERVICE=0 ;;
    -h|--help) sed -n '2,9p' "$0" | cut -c3-; exit 0 ;;
    *) echo "install.sh: unknown option $a" >&2; exit 2 ;;
  esac
done

SRC=$(cd "$(dirname "$0")" && pwd)
SHARE=${HEAVY_GATE_SHARE:-$HOME/.local/share/heavy-gate}
BIN=${HEAVY_GATE_BIN:-$HOME/.local/bin}
export HEAVY_GATE_CONFIG="${HEAVY_GATE_CONFIG:-$HOME/.config/heavy-gate/config.json}"
SETTINGS=${CLAUDE_SETTINGS:-$HOME/.claude/settings.json}
LABEL=dev.heavy-gate.dashboard

run() { if [ "$DRY" = 1 ]; then echo "would run: $*"; else "$@"; fi; }

command -v python3 >/dev/null || { echo "install.sh: heavy-gate needs python3 (3.8+)" >&2; exit 1; }

run mkdir -p "$SHARE" "$BIN"
run rm -rf "$SHARE/bin" "$SHARE/lib"
run cp -R "$SRC/bin" "$SRC/lib" "$SHARE/"
for f in heavy-gate heavy-gate-hook lb-dashboard; do
  if [ -e "$BIN/$f" ] && [ ! -L "$BIN/$f" ]; then run mv "$BIN/$f" "$BIN/$f.bak.$(date +%s)"; fi
  run ln -sfn "$SHARE/bin/$f" "$BIN/$f"
done

if [ -f "$HEAVY_GATE_CONFIG" ]; then
  echo "keeping $HEAVY_GATE_CONFIG"
else
  run "$SHARE/bin/heavy-gate" init
fi

if [ "$HOOK" = 1 ]; then
  if [ "$DRY" = 1 ]; then
    echo "would add the PreToolUse Bash hook $BIN/heavy-gate-hook to $SETTINGS (after a backup)"
  else
    python3 - "$SETTINGS" "$BIN/heavy-gate-hook" <<'EOF'
import json, os, shutil, sys, time
path, hook = sys.argv[1], sys.argv[2]
try:
    with open(path) as f:
        s = json.load(f)
except FileNotFoundError:
    s = {}
pre = s.setdefault('hooks', {}).setdefault('PreToolUse', [])
if any('heavy-gate-hook' in h.get('command', '') for e in pre for h in e.get('hooks', [])):
    print(f'hook already in {path}')
    sys.exit()
if os.path.exists(path):
    shutil.copy2(path, f'{path}.bak.{int(time.time())}')
pre.append({'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': hook, 'timeout': 10}]})
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path + '.tmp', 'w') as f:
    json.dump(s, f, indent=2)
    f.write('\n')
os.replace(path + '.tmp', path)
print(f'added the heavy-gate hook to {path}')
EOF
  fi
fi

if [ "$SERVICE" = 1 ] && [ "$(uname)" = Darwin ]; then
  PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
  if [ "$DRY" = 1 ]; then
    echo "would write $PLIST and load it with launchctl"
  else
    mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$(command -v python3)</string><string>$SHARE/bin/lb-dashboard</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$PATH</string>
    <key>HEAVY_GATE_CONFIG</key><string>$HEAVY_GATE_CONFIG</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/heavy-gate-dashboard.log</string>
</dict></plist>
EOF
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "dashboard running at login: $PLIST"
  fi
elif [ "$SERVICE" = 1 ]; then
  echo "start the dashboard with: lb-dashboard &"
fi

case ":$PATH:" in *":$BIN:"*) ;; *) echo "note: add $BIN to your PATH" ;; esac
echo "done. Tune queues in $HEAVY_GATE_CONFIG; paste templates/AGENT_RULES.md into your CLAUDE.md or AGENTS.md."
