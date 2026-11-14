"""Unit tests for automatic sequential Film Roll ID tracking and roll_registry."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml

from photoflow.core.config import ProfilesConfig, load_profiles, save_profiles
from photoflow.core.roll_registry import (
    commit_roll_id,
    extract_roll_number,
    format_roll_id,
    get_next_suggested_roll_id,
    query_digikam_baseline_roll_ids,
    scan_archive_roll_ids,
)


# ---------------------------------------------------------------------------
# 1. Number Parsing Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_str", "expected"),
    [
        ("R001", 1),
        ("R045", 45),
        ("r099", 99),
        ("R1000", 1000),
        ("r42", 42),
        ("Custom_Roll", None),
        ("China-R01", None),
        ("R", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_roll_number(input_str: str | None, expected: int | None) -> None:
    assert extract_roll_number(input_str) == expected


# ---------------------------------------------------------------------------
# 2. Sequence Generation & Formatting Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("num", "width", "expected"),
    [
        (1, 3, "R001"),
        (41, 3, "R041"),
        (99, 3, "R099"),
        (100, 3, "R100"),
        (999, 3, "R999"),
        (1000, 3, "R1000"),
        (5, 4, "R0005"),
    ],
)
def test_format_roll_id(num: int, width: int, expected: str) -> None:
    assert format_roll_id(num, width=width) == expected


def test_suggested_sequence_generation(tmp_path: Path) -> None:
    empty_archive = str(tmp_path / "EmptyArchive")
    empty_db = str(tmp_path / "missing_digikam4.db")

    # 1. Empty state -> R001
    cfg_empty = ProfilesConfig(archive_root=empty_archive, digikam_db=empty_db)
    assert get_next_suggested_roll_id(cfg_empty) == "R001"

    # 2. R040 -> R041
    cfg_40 = ProfilesConfig(
        archive_root=empty_archive, digikam_db=empty_db, last_roll_id="R040"
    )
    assert get_next_suggested_roll_id(cfg_40) == "R041"

    # 3. R099 -> R100
    cfg_99 = ProfilesConfig(
        archive_root=empty_archive, digikam_db=empty_db, last_roll_id="R099"
    )
    assert get_next_suggested_roll_id(cfg_99) == "R100"

    # 4. R999 -> R1000
    cfg_999 = ProfilesConfig(
        archive_root=empty_archive, digikam_db=empty_db, last_roll_id="R999"
    )
    assert get_next_suggested_roll_id(cfg_999) == "R1000"


# ---------------------------------------------------------------------------
# 3. Archive Scanner (album.yaml without traversing media subfolders)
# ---------------------------------------------------------------------------


def test_scan_archive_roll_ids(tmp_path: Path) -> None:
    archive_dir = tmp_path / "Archive"

    # Album 1: flat album with R010 and R011
    alb1 = archive_dir / "2026" / "2026-05-14_Hike"
    alb1.mkdir(parents=True)
    (alb1 / "album.yaml").write_text(
        yaml.safe_dump(
            {
                "album_id": "alb1",
                "gear": {
                    "film": [
                        {"roll_id": "R010", "camera_make": "Olympus", "camera_model": "OM-1"},
                        {"roll_id": "R011", "camera_make": "Minolta", "camera_model": "X-700"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # Media subfolders that must NOT cause errors or deep traversals
    scans_dir = alb1 / "Scans"
    scans_dir.mkdir()
    (scans_dir / "01.jpg").write_bytes(b"dummy")

    # Album 2: sub-album with R025
    alb2 = archive_dir / "2026" / "2026-07--09_Asia_Trip" / "01_China"
    alb2.mkdir(parents=True)
    (alb2 / "album.yaml").write_text(
        yaml.safe_dump(
            {
                "album_id": "alb2",
                "gear": {
                    "film": [
                        {"roll_id": "R025", "camera_make": "Olympus", "camera_model": "OM-1"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    scanned = scan_archive_roll_ids(archive_dir)
    assert scanned == {"R010", "R011", "R025"}

    # Scanning non-existent directory returns empty set
    assert scan_archive_roll_ids(tmp_path / "nonexistent") == set()


# ---------------------------------------------------------------------------
# 4. digiKam Baseline Roll Queries
# ---------------------------------------------------------------------------


def test_query_digikam_baseline_roll_ids(tmp_path: Path) -> None:
    # 1. Non-existent DB returns empty set gracefully
    missing_db = tmp_path / "missing.db"
    assert query_digikam_baseline_roll_ids(missing_db) == set()

    # 2. SQLite DB with Tags table
    db_file = tmp_path / "digikam4.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE Tags (id INTEGER PRIMARY KEY, pid INTEGER, name TEXT);")
        conn.execute("INSERT INTO Tags VALUES (1, 0, 'Film');")
        conn.execute("INSERT INTO Tags VALUES (2, 1, 'Roll');")
        conn.execute("INSERT INTO Tags VALUES (3, 2, 'R030');")
        conn.execute("INSERT INTO Tags VALUES (4, 2, 'r031');")
        conn.execute("INSERT INTO Tags VALUES (5, 0, 'RandomTag');")
        conn.commit()

    tags = query_digikam_baseline_roll_ids(db_file)
    assert "R030" in tags
    assert "r031" in tags
    assert "RandomTag" not in tags


# ---------------------------------------------------------------------------
# 5. Config Persistence & commit_roll_id
# ---------------------------------------------------------------------------


def test_commit_roll_id_persistence(tmp_path: Path) -> None:
    profiles_path = tmp_path / "profiles.yaml"
    cfg = ProfilesConfig(archive_root=str(tmp_path / "Archive"), last_roll_id="R005")
    save_profiles(cfg, path=profiles_path)

    loaded = load_profiles(profiles_path)
    assert loaded.last_roll_id == "R005"

    # 1. Commit smaller or equal roll -> no update
    commit_roll_id("R003", loaded, config_path=profiles_path)
    assert load_profiles(profiles_path).last_roll_id == "R005"

    # 2. Commit non-standard roll -> ignored
    commit_roll_id("Custom-Roll-1", loaded, config_path=profiles_path)
    assert load_profiles(profiles_path).last_roll_id == "R005"

    # 3. Commit greater standard roll -> updated and saved immediately
    commit_roll_id("R042", loaded, config_path=profiles_path)
    reloaded = load_profiles(profiles_path)
    assert reloaded.last_roll_id == "R042"
