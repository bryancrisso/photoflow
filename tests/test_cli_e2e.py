"""End-to-end CLI tests using typer.testing.CliRunner."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from photoflow.cli import app
from photoflow.core.config import load_profiles
from photoflow.core.xmp_sidecar import extract_existing_tags, get_sidecar_path, read_metadata_batch
from photoflow.core.yaml_loader import load_effective_album_yaml


runner = CliRunner()

MINIMAL_JPEG_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)


def _write_test_profiles(tmp_path: Path) -> Path:
    profiles_file = tmp_path / "profiles.yaml"
    archive_dir = tmp_path / "Archive"
    cache_dir = tmp_path / "rclone_cache"
    db_file = tmp_path / "digikam4.db"

    profiles_file.write_text(
        f"""
archive_root: "{archive_dir}"
digikam_db: "{db_file}"
rclone_cache_dir: "{cache_dir}"
rclone_rc_url: "http://127.0.0.1:5572"
cameras:
  digital:
    r10:
      make: "Canon"
      model: "Canon EOS R10"
      mount: "RF"
  film:
    om1:
      make: "Olympus"
      model: "Olympus OM-1"
      format: "35mm"
      mount: "OM"
lenses:
  canon_18_150: "RF-S 18-150mm F3.5-6.3 IS STM"
  zuiko_50: "Zuiko Auto-S 50mm f/1.8"
  zuiko_28: "Zuiko Auto-W 28mm f/2.8"
film_stocks:
  gold200:
    brand: "Kodak"
    name: "Gold 200"
    type: "Color Negative"
    iso: 200
labs:
  malaysia: "Darkroom8"
""".strip(),
        encoding="utf-8",
    )
    return profiles_file


def test_cli_init_and_stamp_e2e_lifecycle(tmp_path: Path) -> None:
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 1. Interactive `photoflow init` creating a flat album with 1 digital body + 1 film roll
    interactive_inputs = "\n".join(
        [
            "flat",  # Album Mode
            "2026-05-14",  # Start Date
            "",  # End Date (default = Start Date)
            "LakeDistrict_Hike",  # Event Name
            "Day_Outing",  # Category
            "Europe/UK/Lake District",  # Locations
            "r10",  # Digital camera key
            "canon_18_150",  # Digital lens key
            "y",  # Add a film roll?
            "R045",  # Film Roll ID
            "om1",  # Film camera key
            "zuiko_50, zuiko_28",  # Film lenses
            "zuiko_50",  # Default lens
            "zuiko_28: 3-3",  # Lens overrides (frame 3 uses 28mm)
            "gold200",  # Film stock key
            "Standard",  # Process
            "malaysia",  # Lab key
            "",  # Add another film roll? -> Enter (default n) finishes!
        ]
    ) + "\n"

    res_init = runner.invoke(
        app,
        ["init", "--config", str(profiles_file)],
        input=interactive_inputs,
    )
    assert res_init.exit_code == 0, res_init.output

    album_dir = archive_dir / "2026" / "2026-05-14_LakeDistrict_Hike"
    assert album_dir.is_dir()
    for sub in ("RAW", "Scans", "Edits", "Exports", "Video"):
        assert (album_dir / sub).is_dir()
    assert (album_dir / "album.yaml").is_file()

    cfg = load_effective_album_yaml(album_dir)
    assert cfg.category == "Day_Outing"
    assert len(cfg.gear.film) == 1
    assert cfg.gear.film[0].roll_id == "R045"
    assert cfg.gear.film[0].default_lens == "Zuiko Auto-S 50mm f/1.8"

    # 2. Populate Scans/ with files needing natural sort: 1.jpg, 2.jpg, 10.jpg
    scans_dir = album_dir / "Scans"
    f1 = scans_dir / "1.jpg"
    f2 = scans_dir / "2.jpg"
    f10 = scans_dir / "10.jpg"
    for f in (f10, f1, f2):
        f.write_bytes(MINIMAL_JPEG_BYTES)

    # 3. Initial `photoflow stamp` on the album directory
    res_stamp = runner.invoke(
        app,
        ["stamp", str(album_dir), "--config", str(profiles_file)],
    )
    assert res_stamp.exit_code == 0, res_stamp.output

    meta1 = read_metadata_batch(
        [f1, get_sidecar_path(f1), f2, get_sidecar_path(f2), f10, get_sidecar_path(f10)]
    )
    # Verify natural sort order: 1.jpg -> frame 1 (12:00:00), 2.jpg -> frame 2 (12:01:00), 10.jpg -> frame 3 (12:02:00)
    assert str(meta1[get_sidecar_path(f1).resolve()]["XMP-photoflow:FrameNumber"]) == "1"
    assert meta1[f1.resolve()]["EXIF:DateTimeOriginal"] == "2026:05:14 12:00:00"
    assert meta1[f1.resolve()]["EXIF:LensModel"] == "Zuiko Auto-S 50mm f/1.8"

    assert str(meta1[get_sidecar_path(f2).resolve()]["XMP-photoflow:FrameNumber"]) == "2"
    assert meta1[f2.resolve()]["EXIF:DateTimeOriginal"] == "2026:05:14 12:01:00"
    assert meta1[f2.resolve()]["EXIF:LensModel"] == "Zuiko Auto-S 50mm f/1.8"

    assert str(meta1[get_sidecar_path(f10).resolve()]["XMP-photoflow:FrameNumber"]) == "3"
    assert meta1[f10.resolve()]["EXIF:DateTimeOriginal"] == "2026:05:14 12:02:00"
    # Frame 3 had override zuiko_28!
    assert meta1[f10.resolve()]["EXIF:LensModel"] == "Zuiko Auto-W 28mm f/2.8"

    # 4. Partial selection re-stamp on ONLY `2.jpg` with `--lens zuiko_28`:
    # Must preserve FrameNumber=2 and DateTimeOriginal="2026:05:14 12:01:00" while updating lens to 28mm!
    res_restamp = runner.invoke(
        app,
        [
            "stamp",
            str(f2),
            "--lens",
            "zuiko_28",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_restamp.exit_code == 0, res_restamp.output

    meta2 = read_metadata_batch([f2, get_sidecar_path(f2)])
    f2_img = meta2[f2.resolve()]
    f2_xmp = meta2[get_sidecar_path(f2).resolve()]
    assert str(f2_xmp["XMP-photoflow:FrameNumber"]) == "2"
    assert f2_img["EXIF:DateTimeOriginal"] == "2026:05:14 12:01:00"
    assert f2_img["EXIF:LensModel"] == "Zuiko Auto-W 28mm f/2.8"
    f2_tags = extract_existing_tags(f2_xmp)
    assert "Film/Lens/Zuiko Auto-W 28mm f/2.8" in f2_tags
    assert "Film/Lens/Zuiko Auto-S 50mm f/1.8" not in f2_tags


def test_cli_cache_status_warm_and_evict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"
    cache_dir = tmp_path / "rclone_cache"

    album_dir = archive_dir / "2026" / "2026-05-14_LakeDistrict_Hike"
    (album_dir / "Scans").mkdir(parents=True)
    (album_dir / "Video").mkdir(parents=True)
    (album_dir / "Scans" / "01.jpg").write_bytes(b"scan-bytes")
    (album_dir / "Video" / "clip.mp4").write_bytes(b"heavy-video-bytes")

    # Populate simulated rclone VFS cache directory
    cached_album = cache_dir / "2026" / "2026-05-14_LakeDistrict_Hike"
    (cached_album / "Scans").mkdir(parents=True)
    (cached_album / "Scans" / "01.jpg").write_bytes(b"cached-scan-bytes")

    calls: list[tuple[str, Any]] = []
    mock_stats_payload: dict[str, Any] = {
        "diskCache": {
            "uploadsInProgress": 0,
            "uploadsQueued": 0,
            "bytesUsed": 1048576,
            "files": 12,
        }
    }

    def fake_post(url: str, json: Any = None, timeout: float = 5.0) -> httpx.Response:
        calls.append((url, json))
        request = httpx.Request("POST", url)
        if url.endswith("/vfs/stats"):
            return httpx.Response(200, json=mock_stats_payload, request=request)
        if url.endswith("/vfs/refresh"):
            return httpx.Response(200, json={"result": {"": "OK"}}, request=request)
        return httpx.Response(404, request=request)

    monkeypatch.setattr(httpx, "post", fake_post)

    # 1. Test `photoflow cache status`
    res_status = runner.invoke(
        app,
        ["cache", "status", "--config", str(profiles_file)],
    )
    assert res_status.exit_code == 0, res_status.output
    assert "uploadsInProgress" in res_status.output
    assert "uploadsQueued" in res_status.output
    assert "1.00 MB" in res_status.output

    # 2. Test `photoflow cache warm` (verifying Video/ is pruned by default)
    res_warm = runner.invoke(
        app,
        ["cache", "warm", str(album_dir), "--config", str(profiles_file)],
    )
    assert res_warm.exit_code == 0, res_warm.output
    assert "Warmed 1 file(s)" in res_warm.output
    assert any(u.endswith("/vfs/refresh") for u, _ in calls)

    # 3. Test `photoflow cache evict` blocked when uploads are queued
    mock_stats_payload["diskCache"]["uploadsQueued"] = 2
    res_evict_blocked = runner.invoke(
        app,
        ["cache", "evict", str(album_dir), "--config", str(profiles_file)],
    )
    assert res_evict_blocked.exit_code == 1
    assert "Aborting eviction" in res_evict_blocked.output
    assert cached_album.exists()

    # 4. Test `photoflow cache evict` succeeds when uploadsInProgress == 0 and uploadsQueued == 0
    mock_stats_payload["diskCache"]["uploadsQueued"] = 0
    res_evict_ok = runner.invoke(
        app,
        ["cache", "evict", str(album_dir), "--config", str(profiles_file)],
    )
    assert res_evict_ok.exit_code == 0, res_evict_ok.output
    assert not cached_album.exists()


def test_cli_init_parent_and_subalbum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 1. Create parent multi-month album
    res_parent = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "parent",
            "--date-start",
            "2026-07-01",
            "--date-end",
            "2026-09-15",
            "--name",
            "Asia_Trip",
            "--category",
            "Trip",
            "--locations",
            "Asia",
            "--digital",
            "r10",
            "--digital-lenses",
            "canon_18_150",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_parent.exit_code == 0, res_parent.output
    parent_dir = archive_dir / "2026" / "2026-07--09_Asia_Trip"
    assert parent_dir.is_dir()
    assert (parent_dir / "album.yaml").is_file()
    # Parent album should NOT have media subfolders directly inside it
    assert not (parent_dir / "RAW").exists()

    # 2. Create subalbum inside parent_dir
    res_sub = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(parent_dir),
            "--date-start",
            "2026-07-01",
            "--date-end",
            "2026-07-14",
            "--name",
            "01_China",
            "--category",
            "Trip",
            "--locations",
            "Asia/China/Beijing",
            "--digital",
            "none",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_sub.exit_code == 0, res_sub.output
    sub_dir = parent_dir / "01_China"
    assert sub_dir.is_dir()
    assert (sub_dir / "RAW").is_dir()
    assert (sub_dir / "Scans").is_dir()
    assert (sub_dir / "album.yaml").is_file()

    # Verify upward inheritance from sub_dir
    eff = load_effective_album_yaml(sub_dir)
    assert eff.parent_album == "../album.yaml"
    assert eff.locations == ["Asia/China/Beijing"]
    assert len(eff.gear.digital) == 1
    assert eff.gear.digital[0].body == "Canon EOS R10"

    # 3. Create subalbum directly from inside parent_dir (simulating context menu "Create here" in cwd)
    monkeypatch.chdir(parent_dir)
    res_context_menu = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--name",
            "02_Japan",
            "--locations",
            "Asia/Japan/Tokyo",
            "--digital",
            "none",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_context_menu.exit_code == 0, res_context_menu.output
    japan_dir = parent_dir / "02_Japan"
    assert japan_dir.is_dir()
    assert (japan_dir / "RAW").is_dir()
    assert (japan_dir / "album.yaml").is_file()

    # 4. Create subalbum with arbitrary name "China" (verifying no "01_" prefix is forced)
    res_china = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--name",
            "China",
            "--digital",
            "none",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_china.exit_code == 0, res_china.output
    plain_china_dir = parent_dir / "China"
    assert plain_china_dir.is_dir()
    assert (plain_china_dir / "album.yaml").is_file()
    assert not (parent_dir / "01_China_China").exists()


def test_cli_auto_roll_id_sequential_tracking(tmp_path: Path) -> None:
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 1. Initialize parent trip album
    res_parent = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "parent",
            "--date-start",
            "2026-07-01",
            "--date-end",
            "2026-09-15",
            "--name",
            "Asia_Trip",
            "--category",
            "Trip",
            "--digital",
            "none",
            "--rolls",
            "0",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_parent.exit_code == 0, res_parent.output
    parent_dir = archive_dir / "2026" / "2026-07--09_Asia_Trip"

    # 2. 01_China with 1 roll using --auto-roll-id
    res_china = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(parent_dir),
            "--name",
            "01_China",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_china.exit_code == 0, res_china.output
    china_cfg = load_effective_album_yaml(parent_dir / "01_China")
    assert [r.roll_id for r in china_cfg.gear.film] == ["R001"]

    # 3. 02_Japan with 3 rolls using --auto-roll-id
    res_japan = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(parent_dir),
            "--name",
            "02_Japan",
            "--auto-roll-id",
            "--rolls",
            "3",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_japan.exit_code == 0, res_japan.output
    japan_cfg = load_effective_album_yaml(parent_dir / "02_Japan")
    assert [r.roll_id for r in japan_cfg.gear.film] == ["R002", "R003", "R004"]

    # 4. 03_Malaysia with 1 roll using --auto-roll-id
    res_malaysia = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(parent_dir),
            "--name",
            "03_Malaysia",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_malaysia.exit_code == 0, res_malaysia.output
    malaysia_cfg = load_effective_album_yaml(parent_dir / "03_Malaysia")
    assert [r.roll_id for r in malaysia_cfg.gear.film] == ["R005"]

    # 5. Assert profiles.yaml has last_roll_id: "R005"
    reloaded_profiles = load_profiles(profiles_file)
    assert reloaded_profiles.last_roll_id == "R005"


def test_cli_init_scaffolds_roll_staging_dirs_and_integrates_with_autoflatten(
    tmp_path: Path,
) -> None:
    """Verify photoflow init scaffolds Scans/<roll_id>/ for flat, multi-roll subalbum, inherited parent rolls, and E2E stamp auto-flatten."""
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 0. Verify --dry-run previews Scans/R001/ without creating directories on disk
    res_dry = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "flat",
            "--date-start",
            "2026-05-10",
            "--name",
            "DryRun_Walk",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--dry-run",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "Scans/R001/" in res_dry.output
    assert not (archive_dir / "2026" / "2026-05-10_DryRun_Walk").exists()

    # 1. Single-Roll Flat Album: creates Scans/R001/
    res_flat = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "flat",
            "--date-start",
            "2026-05-14",
            "--name",
            "Single_Roll_Walk",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_flat.exit_code == 0, res_flat.output
    assert "Scans/R001/" in res_flat.output
    flat_dir = archive_dir / "2026" / "2026-05-14_Single_Roll_Walk"
    assert (flat_dir / "Scans" / "R001").is_dir()

    # 2. Multi-Roll Sub-Album: parent has no rolls, subalbum 02_Japan has 3 rolls (R002, R003, R004)
    res_parent_no_roll = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "parent",
            "--date-start",
            "2026-07-01",
            "--date-end",
            "2026-08-31",
            "--name",
            "East_Asia",
            "--rolls",
            "0",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_parent_no_roll.exit_code == 0, res_parent_no_roll.output
    east_asia_dir = archive_dir / "2026" / "2026-07--08_East_Asia"
    assert not (east_asia_dir / "Scans").exists()

    res_japan = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(east_asia_dir),
            "--name",
            "02_Japan",
            "--auto-roll-id",
            "--rolls",
            "3",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_japan.exit_code == 0, res_japan.output
    japan_dir = east_asia_dir / "02_Japan"
    for rid in ("R002", "R003", "R004"):
        assert (japan_dir / "Scans" / rid).is_dir()
        assert f"Scans/{rid}/" in res_japan.output

    # 3. Inherited Cross-Border Roll:
    # Reset last_roll_id to None in a fresh profiles config so parent gets R001 and child gets R002
    fresh_tmp = tmp_path / "cross_border"
    fresh_tmp.mkdir()
    fresh_profiles = _write_test_profiles(fresh_tmp)
    fresh_archive = fresh_tmp / "Archive"

    res_parent_with_roll = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "parent",
            "--date-start",
            "2026-09-01",
            "--date-end",
            "2026-10-15",
            "--name",
            "Europe_Rail",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--config",
            str(fresh_profiles),
        ],
    )
    assert res_parent_with_roll.exit_code == 0, res_parent_with_roll.output
    europe_parent_dir = fresh_archive / "2026" / "2026-09--10_Europe_Rail"
    # Parent container invariant: NO Scans/ or Scans/R001/ inside parent
    assert not (europe_parent_dir / "Scans").exists()

    res_child = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "subalbum",
            "--parent",
            str(europe_parent_dir),
            "--name",
            "01_France",
            "--auto-roll-id",
            "--rolls",
            "1",
            "--config",
            str(fresh_profiles),
        ],
    )
    assert res_child.exit_code == 0, res_child.output
    france_dir = europe_parent_dir / "01_France"
    # Child subalbum must have BOTH Scans/R001/ (inherited from parent) and Scans/R002/ (local)
    assert (france_dir / "Scans" / "R001").is_dir()
    assert (france_dir / "Scans" / "R002").is_dir()
    assert "Scans/R001/" in res_child.output
    assert "Scans/R002/" in res_child.output

    # 4. End-to-End Integration with Auto-Flatten:
    # Populate Scans/R001/ in flat_dir with dummy .jpg files and run `photoflow stamp`
    staged_r001 = flat_dir / "Scans" / "R001"
    for fname in ("01.jpg", "02.jpg"):
        (staged_r001 / fname).write_bytes(MINIMAL_JPEG_BYTES)

    res_stamp = runner.invoke(
        app,
        ["stamp", str(flat_dir), "--config", str(profiles_file)],
    )
    assert res_stamp.exit_code == 0, res_stamp.output

    # Staging folder removed, files prefixed and flattened into Scans/
    assert not staged_r001.exists()
    flat_img_1 = flat_dir / "Scans" / "R001_01.jpg"
    flat_img_2 = flat_dir / "Scans" / "R001_02.jpg"
    assert flat_img_1.is_file()
    assert flat_img_2.is_file()
    assert get_sidecar_path(flat_img_1).is_file()
    assert get_sidecar_path(flat_img_2).is_file()

    stamped_meta = read_metadata_batch(
        [flat_img_1, get_sidecar_path(flat_img_1), flat_img_2, get_sidecar_path(flat_img_2)]
    )
    xmp_1 = stamped_meta[get_sidecar_path(flat_img_1).resolve()]
    assert str(xmp_1["XMP-photoflow:RollID"]) == "R001"
    assert str(xmp_1["XMP-photoflow:FrameNumber"]) == "1"
    assert "Film/Roll/R001" in extract_existing_tags(xmp_1)


def test_cli_gui_caller_file_uri_normalization(tmp_path: Path) -> None:
    """Verify GUI callers passing file:// URIs (e.g. from file managers or digiKam) are normalized."""
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 1. Initialize an album using a file:// URI for --parent
    parent_res = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "flat",
            "--date-start",
            "2026-05-14",
            "--name",
            "URI_Album",
            "--rolls",
            "0",
            "--config",
            str(profiles_file),
        ],
    )
    assert parent_res.exit_code == 0, parent_res.output
    album_dir = archive_dir / "2026" / "2026-05-14_URI_Album"
    assert album_dir.is_dir()

    scan_file = album_dir / "Scans" / "01.jpg"
    scan_file.write_bytes(MINIMAL_JPEG_BYTES)

    # 2. Invoke `photoflow stamp` with a file:// URI (as passed by GUI desktop entries with %U or %F)
    file_uri = f"file://{scan_file.resolve().as_posix()}"
    res_stamp = runner.invoke(
        app,
        ["stamp", file_uri, "--config", str(profiles_file)],
    )
    assert res_stamp.exit_code == 0, res_stamp.output
    assert get_sidecar_path(scan_file).is_file()

    # 3. Invoke `photoflow maintain lint` with a file:// URI
    album_uri = f"file://{album_dir.resolve().as_posix()}"
    res_lint = runner.invoke(
        app,
        ["maintain", "lint", album_uri, "--config", str(profiles_file)],
    )
    assert res_lint.exit_code == 0, res_lint.output
    assert "Archive lint passed" in res_lint.output


def test_cli_init_flat_album_date_range(tmp_path: Path) -> None:
    """Verify flat albums support multi-day and multi-month date ranges."""
    profiles_file = _write_test_profiles(tmp_path)
    archive_dir = tmp_path / "Archive"

    # 1. Interactive multi-month flat album (2026-05-28 to 2026-06-04 -> 2026-05--06_Scotland_Roadtrip)
    interactive_inputs = "\n".join(
        [
            "flat",  # Album Mode
            "2026-05-28",  # Start Date
            "2026-06-04",  # End Date
            "Scotland_Roadtrip",  # Event Name
            "Trip",  # Category
            "Europe/UK/Scotland",  # Locations
            "none",  # Digital cameras
            "",  # Add a film roll? -> n
        ]
    ) + "\n"

    res_multi_month = runner.invoke(
        app,
        ["init", "--config", str(profiles_file)],
        input=interactive_inputs,
    )
    assert res_multi_month.exit_code == 0, res_multi_month.output

    mm_dir = archive_dir / "2026" / "2026-05--06_Scotland_Roadtrip"
    assert mm_dir.is_dir()
    assert (mm_dir / "Scans").is_dir()
    mm_cfg = load_effective_album_yaml(mm_dir)
    assert mm_cfg.date_start == "2026-05-28"
    assert mm_cfg.date_end == "2026-06-04"

    # 2. Same-month multi-day flat album via CLI options (2026-08-10 to 2026-08-14 -> 2026-08-10_Weekend_Camp)
    res_same_month = runner.invoke(
        app,
        [
            "init",
            "--mode",
            "flat",
            "--date-start",
            "2026-08-10",
            "--date-end",
            "2026-08-14",
            "--name",
            "Weekend_Camp",
            "--digital",
            "none",
            "--rolls",
            "0",
            "--config",
            str(profiles_file),
        ],
    )
    assert res_same_month.exit_code == 0, res_same_month.output

    sm_dir = archive_dir / "2026" / "2026-08-10_Weekend_Camp"
    assert sm_dir.is_dir()
    sm_cfg = load_effective_album_yaml(sm_dir)
    assert sm_cfg.date_start == "2026-08-10"
    assert sm_cfg.date_end == "2026-08-14"




