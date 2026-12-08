#!/usr/bin/env python3
"""
farm_watcher.py — Auto-ingestion watcher for Beth's Mac

Watches ~/FarmExports for FileMaker Merge exports (.mer).
Each export can be named with spaces ("Crop Form.mer", FileMaker's table
name) or underscores ("Crop_Form.mer").
When all 7 files are present, have finished writing, AND are newer than the
last ingest, it rebuilds farm.db from scratch, archives the exports as a
safety backup, then deletes them so the folder is clean for the next export.

Trigger logic:
  - ALL 7 .mer files present
  - Newest file is at least SETTLE_SECONDS old (FileMaker has finished writing)
  - At least one file is newer than farm.db (or farm.db doesn't exist yet)
  -> ingest
  This means the script is safe to restart at any time without re-ingesting,
  and catches exports that happened while the computer was off.

FileMaker is the source of truth. farm.db is a read-only mirror.
Every sync is a full rebuild -- no partial updates, no stale rows.
If the ingest fails validation, farm.db is left unchanged and the exports
stay in the folder for inspection.

Run once manually to test:
    python3 farm_watcher.py

Runs automatically via launchd (see com.evergreenfarm.watcher.plist).
"""

import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration -- edit these paths if needed
# ---------------------------------------------------------------------------

# Kept outside ~/Documents: macOS blocks background (launchd) processes from
# reading Documents, and iCloud may sync/evict files there.
WATCH_DIR     = Path.home() / "FarmExports"
DB_PATH       = WATCH_DIR / "farm.db"
ARCHIVE_DIR   = WATCH_DIR / ".previous_export"
LOG_PATH      = WATCH_DIR / "farm_watcher.log"
INGEST_SCRIPT = Path(__file__).parent / "ingest_farm_db.py"

EXPECTED_EXPORTS = [
    "Crop Form",
    "Seed Inventory Table",
    "Seed Shopping",
    "Seed Planning",
    "Main Seeding Table",
    "Harvest Detail",
    "Seeding Records Table",
]

POLL_INTERVAL  = 15 * 60  # seconds between checks (15 minutes)
SETTLE_SECONDS = 60       # newest export must be this old before we ingest

# ---------------------------------------------------------------------------
# Logging (folder must exist before the log file can be opened)
# ---------------------------------------------------------------------------

WATCH_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def export_path(name):
    """The file for one export, spelled with spaces or underscores. None if missing."""
    for candidate in (name, name.replace(" ", "_")):
        path = WATCH_DIR / (candidate + ".mer")
        if path.exists():
            return path
    return None


def present_exports() -> list:
    return [p for p in (export_path(n) for n in EXPECTED_EXPORTS) if p]


def all_exports_present() -> bool:
    """All 7 exports are in the watch folder."""
    return all(export_path(n) for n in EXPECTED_EXPORTS)


def missing_exports() -> list:
    return [n + ".mer" for n in EXPECTED_EXPORTS if not export_path(n)]


def exports_settled() -> bool:
    """
    The newest export hasn't been modified for SETTLE_SECONDS.
    Guards against catching FileMaker while it's still writing the last file.
    """
    newest = max(p.stat().st_mtime for p in present_exports())
    return time.time() - newest >= SETTLE_SECONDS


def exports_are_newer_than_db() -> bool:
    """
    True if any export is newer than farm.db (fresh export not yet ingested),
    or if farm.db doesn't exist yet (first run).
    """
    if not DB_PATH.exists():
        log.info("No DB found -- will ingest on first run")
        return True

    db_mtime = DB_PATH.stat().st_mtime
    return any(p.stat().st_mtime > db_mtime for p in present_exports())


def archive_export():
    """
    Copy current exports to .previous_export/, overwriting the prior batch.
    Keeps exactly one backup -- the most recent export.
    """
    ARCHIVE_DIR.mkdir(exist_ok=True)
    for old in ARCHIVE_DIR.glob("*.mer"):   # keep one backup, whatever its spelling
        old.unlink()
    for src in present_exports():
        shutil.copy2(src, ARCHIVE_DIR / src.name)
    log.info("Archived exports to %s", ARCHIVE_DIR)


def run_ingestion() -> bool:
    """
    Run ingest_farm_db.py, which validates the exports and rebuilds farm.db.
    Returns True on success. On failure farm.db is unchanged.
    """
    result = subprocess.run(
        [sys.executable, str(INGEST_SCRIPT),
         "--export-dir", str(WATCH_DIR),
         "--db",         str(DB_PATH)],
        capture_output=True,
        text=True
    )
    if result.returncode == 0:
        log.info("Ingestion complete:\n%s", result.stdout.strip())
        if "WARNING" in result.stdout:
            log.warning("Ingest finished with warnings -- see the list above")
        return True
    else:
        log.error("Ingestion failed:\n%s", (result.stderr or result.stdout).strip())
        return False


def delete_exports():
    """
    Delete exports from the watch dir after successful ingestion.
    Data is now in farm.db; a copy is kept in .previous_export/.
    """
    for path in present_exports():
        path.unlink()
    log.info("Deleted exports -- folder is clean for next export")


# ---------------------------------------------------------------------------
# Main watch loop
# ---------------------------------------------------------------------------

def watch():
    log.info("=" * 60)
    log.info("Farm watcher started")
    log.info("  Watch dir:  %s", WATCH_DIR)
    log.info("  Database:   %s", DB_PATH)
    log.info("  Polling every %ds", POLL_INTERVAL)
    log.info("  Trigger: all %d .mer files present, settled, and newer than farm.db",
             len(EXPECTED_EXPORTS))

    while True:
        try:
            if not all_exports_present():
                log.debug("Waiting. Missing: %s", missing_exports())
            elif not exports_are_newer_than_db():
                log.debug("Exports present but not newer than DB -- already ingested, skipping")
            elif not exports_settled():
                log.info("Exports still being written -- will check again next poll")
            else:
                log.info("All %d exports detected and newer than DB -- ingesting",
                         len(EXPECTED_EXPORTS))

                archive_export()

                if run_ingestion():
                    delete_exports()
                    log.info("Sync complete. farm.db is up to date.")
                else:
                    log.error("Ingestion failed -- exports left in place, farm.db unchanged.")
                    log.error("Fix the issue, then re-export from FileMaker to retry.")

        except Exception as e:
            log.exception("Unexpected error: %s", e)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    watch()
