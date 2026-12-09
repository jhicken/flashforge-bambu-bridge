#!/bin/bash
# Installs the FlashForge Creator 5 bridge for Bambu Studio (macOS).
#   curl -fsSL https://raw.githubusercontent.com/jhicken/flashforge-bambu-bridge/main/install.sh | bash
#   ./install.sh            install / update (safe to re-run)
#   ./install.sh uninstall  remove the background service and the presets
set -euo pipefail

REPO="${FF_BRIDGE_REPO:-jhicken/flashforge-bambu-bridge}"
DEST="$HOME/FlashForgeBridge"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"

# Piped from curl: fetch the rest of the project first, then run the real copy.
if [ ! -f "$DIR/ff_bridge.py" ]; then
  echo "Downloading the FlashForge bridge ..."
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/main" | tar xz -C "$TMP" --strip-components 1
  mkdir -p "$DEST"
  (cd "$TMP" && tar cf - --exclude .git --exclude docs .) | (cd "$DEST" && tar xf -)
  rm -rf "$TMP"; trap - EXIT
  if (exec < /dev/tty) 2>/dev/null; then exec /bin/bash "$DEST/install.sh" "$@" < /dev/tty; fi
  exec /bin/bash "$DEST/install.sh" "$@"
fi

PY=/usr/bin/python3
LABEL=com.flashforge.bridge
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

# macOS ships a python3 stub that offers to install Apple's command line tools
# (which include Python 3) the first time it's used.
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
  echo "Python 3 is needed. If a window asked to install the command line developer tools," >&2
  echo "click Install, wait for it to finish, then run this again." >&2
  exit 1
fi

# Background services aren't allowed to read Downloads/Desktop/Documents, so
# run from ~/FlashForgeBridge instead (keeps an existing config.json there).
case "$DIR" in
  "$HOME/Downloads"*|"$HOME/Desktop"*|"$HOME/Documents"*)
    echo "Copying the bridge to $DEST ..."
    mkdir -p "$DEST"
    (cd "$DIR" && tar cf - --exclude config.json --exclude 'config.json.*' --exclude .git --exclude docs \
       --exclude bridge.log --exclude __pycache__ .) | (cd "$DEST" && tar xf -)
    rm -f "$DIR/printer.json"
    exec /bin/bash "$DEST/install.sh" "$@"
    ;;
esac

# Bambu Studio rewrites its preset files when it quits, so it must be closed.
if pgrep -x BambuStudio >/dev/null; then
  answer=y
  if [ -t 0 ]; then read -r -p "Bambu Studio is open. Quit it now so the printer can be added? [Y/n] " answer || true; fi
  case "${answer:-y}" in [nN]*) echo "Quit Bambu Studio, then run this again." >&2; exit 1;; esac
  osascript -e 'quit app "BambuStudio"' >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do pgrep -x BambuStudio >/dev/null || break; sleep 1; done
  if pgrep -x BambuStudio >/dev/null; then
    echo "Bambu Studio is still open (unsaved project?). Quit it, then run this again." >&2
    exit 1
  fi
  REOPEN_STUDIO=1
fi

if [ "${1:-}" = "uninstall" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  "$PY" "$DIR/make_presets.py" --remove
  echo "Removed the bridge service and the FlashForge Creator 5 presets."
  exit 0
fi

# 1. Config + API key (created on first run, kept afterwards; a setup zip from
#    another computer brings the printer details along in printer.json).
API_KEY=$("$PY" "$DIR/ff_bridge.py" --print-api-key)
PORT=$("$PY" "$DIR/ff_bridge.py" --print-port)

# 2. Bambu Studio presets.
"$PY" "$DIR/make_presets.py" --auto --api-key "$API_KEY" --port "$PORT"
echo "Presets installed in: $("$PY" "$DIR/make_presets.py" --print-dir)"

# 3. Background service (starts at login, restarts if it stops).
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>$DIR/ff_bridge.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/flashforge-bridge.log</string>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/flashforge-bridge.log</string>
</dict></plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fs -H "X-Api-Key: $API_KEY" "http://127.0.0.1:$PORT/api/version" >/dev/null; then
    echo "Bridge is running: http://127.0.0.1:$PORT/"
    if ! "$PY" -c 'import json,sys; c=json.load(open(sys.argv[1])); sys.exit(0 if c["printer_ip"] and c["serial"] and c["check_code"] else 1)' "$DIR/config.json"; then
      echo
      echo "Last step: type the printer's check code in the page that just opened"
      echo "(printer screen: Settings > Network > LAN-only mode)."
      open "http://127.0.0.1:$PORT/settings"
    fi
    echo
    echo "Done! In Bambu Studio pick the printer \"FlashForge Creator 5\" (under User presets)."
    if [ "${REOPEN_STUDIO:-0}" = 1 ]; then open -a BambuStudio || true; fi
    exit 0
  fi
  sleep 1
done
echo "The bridge didn't start; see ~/Library/Logs/flashforge-bridge.log" >&2
exit 1
