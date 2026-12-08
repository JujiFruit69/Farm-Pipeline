#!/bin/bash
# setup_beths_mac.sh
# Installs the farm watcher as a background service for the current Mac user.
#
# Usage:
#   1. Put this script, farm_watcher.py, ingest_farm_db.py and
#      com.evergreenfarm.watcher.plist in one folder.
#   2. In Terminal:  bash setup_beths_mac.sh
#   No password needed -- it installs for the current user only.
#
# Locations:
#   Scripts:  ~/Library/Application Support/EvergreenFarm   (hidden, out of the way)
#   Data:     ~/FarmExports   (FileMaker exports, farm.db, logs)
#   Service:  ~/Library/LaunchAgents/com.evergreenfarm.watcher.plist
#
# Uninstall:
#   launchctl unload ~/Library/LaunchAgents/com.evergreenfarm.watcher.plist
#   rm ~/Library/LaunchAgents/com.evergreenfarm.watcher.plist
#   rm -rf ~/Library/Application\ Support/EvergreenFarm

set -e

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="$HOME/Library/Application Support/EvergreenFarm"
DATA_DIR="$HOME/FarmExports"
PLIST_NAME="com.evergreenfarm.watcher"
PLIST_SRC="$SRC_DIR/$PLIST_NAME.plist"
PLIST_DST="$HOME/Library/LaunchAgents/$PLIST_NAME.plist"

echo ""
echo "=== Evergreen Farm Watcher — Setup ==="
echo ""

# 1. Check all source files are here
for f in farm_watcher.py ingest_farm_db.py "$PLIST_NAME.plist"; do
    if [ ! -f "$SRC_DIR/$f" ]; then
        echo "ERROR: $f not found next to this script ($SRC_DIR)."
        exit 1
    fi
done

# 2. Find a Python 3 that actually runs (the /usr/bin/python3 stub may just
#    open an installer dialog if Apple's developer tools aren't installed)
PYTHON_PATH="$(command -v python3 || true)"
if [ -z "$PYTHON_PATH" ] || ! "$PYTHON_PATH" -c 'import sqlite3, csv' >/dev/null 2>&1; then
    echo "ERROR: a working python3 was not found."
    echo "  Install Python 3 from https://www.python.org/downloads/ and run this again."
    exit 1
fi
echo "→ Python:  $PYTHON_PATH ($("$PYTHON_PATH" --version 2>&1))"

# 3. Create folders
mkdir -p "$INSTALL_DIR" "$DATA_DIR" "$HOME/Library/LaunchAgents"
echo "→ Data folder:    $DATA_DIR"

# 4. Install scripts
cp "$SRC_DIR/farm_watcher.py" "$SRC_DIR/ingest_farm_db.py" "$INSTALL_DIR/"
echo "→ Scripts folder: $INSTALL_DIR"

# 5. Fill in the plist template
sed \
    -e "s|__PYTHON__|$PYTHON_PATH|g" \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    -e "s|__DATA_DIR__|$DATA_DIR|g" \
    "$PLIST_SRC" > "$PLIST_DST"
plutil -lint "$PLIST_DST" >/dev/null
echo "→ Service file:   $PLIST_DST"

# 6. (Re)load the service
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load "$PLIST_DST"

# 7. Verify it's running (a PID in the first column means it's alive)
sleep 3
STATUS="$(launchctl list | grep "$PLIST_NAME" || true)"
echo ""
if [ -n "$STATUS" ] && [ "$(echo "$STATUS" | awk '{print $1}')" != "-" ]; then
    echo "✓ Watcher is running:  $STATUS"
else
    echo "✗ Watcher did not start. Status: ${STATUS:-not listed}"
    echo "  Check: $DATA_DIR/launchd_err.log"
    exit 1
fi

echo ""
echo "Setup complete. The watcher runs in the background and restarts at login."
echo "  Log:      $DATA_DIR/farm_watcher.log"
echo "  Database: $DATA_DIR/farm.db"
echo ""
