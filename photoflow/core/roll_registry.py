"""Automatic sequential Film Roll ID registry and tracking engine."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

import yaml

from photoflow.core.config import ProfilesConfig, save_profiles
from photoflow.core.yaml_loader import normalize_input_path


ROLL_ID_PATTERN = re.compile(r"^R(\d+)$", re.IGNORECASE)
MEDIA_SUBFOLDERS = frozenset(
    {"RAW", "Scans", "Edits", "Exports", "Video", "raw", "scans", "edits", "exports", "video"}
)


def extract_roll_number(roll_id: str | None) -> int | None:
    r"""Extract integer number from standard roll ID (^R(\d+)$), or None if non-standard."""
    if not roll_id:
        return None
    match = ROLL_ID_PATTERN.match(roll_id.strip())
    if match:
        return int(match.group(1))
    return None


def format_roll_id(num: int, width: int = 3) -> str:
    """Format an integer into a zero-padded roll ID string (e.g., 42 -> 'R042')."""
    pad = max(width, 3)
    return f"R{num:0{pad}d}"


def scan_archive_roll_ids(archive_root: Path | str) -> set[str]:
    """Perform a fast traversal across archive_root looking for album.yaml files without scanning media folders."""
    root_path = normalize_input_path(archive_root)
    if not root_path.is_dir():
        return set()

    roll_ids: set[str] = set()
    for root, dirs, files in os.walk(root_path):
        # Prune media subfolders in-place so os.walk does not descend into them
        dirs[:] = [d for d in dirs if d not in MEDIA_SUBFOLDERS]
        if "album.yaml" in files:
            yaml_path = Path(root) / "album.yaml"
            try:
                with yaml_path.open("r", encoding="utf-8") as fh:
                    data = yaml.safe_load(fh)
                if isinstance(data, dict):
                    gear = data.get("gear")
                    if isinstance(gear, dict):
                        film = gear.get("film")
                        if isinstance(film, list):
                            for item in film:
                                if isinstance(item, dict) and "roll_id" in item:
                                    rid = str(item["roll_id"]).strip()
                                    if rid:
                                        roll_ids.add(rid)
            except Exception:
                continue

    return roll_ids


def query_digikam_baseline_roll_ids(db_path: Path | str) -> set[str]:
    """Query digikam4.db in read-only mode for historical roll IDs without raising exceptions on lock/absence."""
    path = normalize_input_path(db_path)
    if not path.is_file():
        return set()

    roll_ids: set[str] = set()
    try:
        # Open in read-only mode to prevent write locks
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
            cursor = conn.cursor()
            # 1. Query Tags table directly for roll-like tag names
            try:
                cursor.execute(
                    "SELECT name FROM Tags WHERE name LIKE 'R%' OR name LIKE 'r%';"
                )
                for (name,) in cursor.fetchall():
                    if name:
                        cleaned = str(name).strip()
                        if extract_roll_number(cleaned) is not None:
                            roll_ids.add(cleaned)
            except sqlite3.Error:
                pass

            # 2. Query Tags under parent 'Roll' if hierarchical tags exist
            try:
                cursor.execute(
                    """
                    SELECT t.name FROM Tags t
                    JOIN Tags p ON t.pid = p.id
                    WHERE p.name = 'Roll' OR p.name = 'roll';
                    """
                )
                for (name,) in cursor.fetchall():
                    if name:
                        roll_ids.add(str(name).strip())
            except sqlite3.Error:
                pass
    except (sqlite3.Error, OSError):
        return set()

    return roll_ids


def get_next_suggested_roll_id(
    config: ProfilesConfig,
    session_allocated: set[str] | None = None,
) -> str:
    """Gather candidate roll IDs across last_roll_id, in-session rolls, archive albums, and digiKam tags.

    Returns the next sequential zero-padded roll ID (e.g. 'R042'), starting at 'R001' if none exist.
    """
    candidates: set[str] = set()

    # 1. config.last_roll_id from profiles.yaml
    if config.last_roll_id:
        candidates.add(config.last_roll_id)

    # 2. Rolls already allocated in the current execution session
    if session_allocated:
        candidates.update(session_allocated)

    # 3. Discovered album.yaml rolls across archive_root
    archive_root = config.archive_root_path
    if archive_root and archive_root.is_dir():
        candidates.update(scan_archive_roll_ids(archive_root))

    # 4. Historical digiKam baseline tags if digikam_db exists
    db_path = config.digikam_db_path
    if db_path and db_path.is_file():
        candidates.update(query_digikam_baseline_roll_ids(db_path))

    max_num: int = 0
    for cand in candidates:
        num = extract_roll_number(cand)
        if num is not None and num > max_num:
            max_num = num

    if max_num == 0:
        return "R001"
    return format_roll_id(max_num + 1)


def commit_roll_id(
    roll_id: str,
    config: ProfilesConfig,
    config_path: Path | str | None = None,
) -> None:
    """If roll_id is a standard sequential ID greater than last_roll_id, update and persist immediately."""
    num = extract_roll_number(roll_id)
    if num is None:
        return

    current_num = extract_roll_number(config.last_roll_id) or 0
    if num > current_num:
        config.last_roll_id = roll_id
        save_profiles(config, path=config_path)
