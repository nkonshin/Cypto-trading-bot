#!/bin/bash
# Агент входящих на Маке (docs/inbox.md): venv с mlx-whisper, копия кода вне ~/Desktop (фоновым процессам macOS
# Рабочий стол без запроса не даёт), launchd com.user.tg-inbox. Повторный запуск — обновление кода и перезапуск.
# Выключить: launchctl bootout gui/$(id -u)/com.user.tg-inbox
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
D="$HOME/.local/share/tg-inbox"
PLIST="$HOME/Library/LaunchAgents/com.user.tg-inbox.plist"
PY="${PY:-$HOME/.pyenv/versions/3.12.4/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3.12 || command -v python3)"

mkdir -p "$D/app/inbox" "$HOME/Inbox" "$HOME/Library/Logs"
[ -x "$D/venv/bin/python" ] || "$PY" -m venv "$D/venv"
"$D/venv/bin/pip" install -q --disable-pip-version-check "mlx-whisper==0.4.3" "websockets==15.0.1"
cp "$REPO"/inbox/__init__.py "$REPO"/inbox/core.py "$REPO"/inbox/store.py "$REPO"/inbox/mac_agent.py "$REPO"/inbox/codex_threads.py "$D/app/inbox/"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.user.tg-inbox</string>
    <key>ProgramArguments</key>
    <array>
        <string>$D/venv/bin/python</string><string>-m</string><string>inbox.mac_agent</string>
    </array>
    <key>WorkingDirectory</key><string>$D/app</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>PYTHONUNBUFFERED</key><string>1</string>
        <key>HOME</key><string>$HOME</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>10</integer>
    <key>ProcessType</key><string>Standard</string>
    <key>StandardOutPath</key><string>$HOME/Library/Logs/tg-inbox.err</string>
    <key>StandardErrorPath</key><string>$HOME/Library/Logs/tg-inbox.err</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$(id -u)/com.user.tg-inbox" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "агент входящих установлен: $D, журнал ~/Library/Logs/tg-inbox.log (сбои — tg-inbox.err), папка ~/Inbox"
