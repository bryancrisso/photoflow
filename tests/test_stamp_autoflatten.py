"""Unit and integration tests for staged scan roll auto-detection, auto-flattening, and linter whitelist."""

from __future__ import annotations

import base64
from pathlib import Path
import pytest
from typer.testing import CliRunner

from photoflow.cli import app
from photoflow.commands.maintain import lint_archive
from photoflow.commands.stamp import cleanup_staging_dir, stamp_command
from photoflow.core.xmp_sidecar import (
    extract_existing_tags,
    get_sidecar_path,
    read_metadata_batch,
)
from photoflow.core.yaml_loader import (
    AlbumConfig,
    FilmRollConfig,
    GearConfig,
    load_effective_album_yaml,
    save_album_yaml,
    validate_album_nesting,
)


runner = CliRunner()

MINIMAL_JPEG_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)


def _create_dummy_jpeg(path: Path, extra_comment: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if extra_comment:
        # Insert a valid JPEG COM segment (0xFFFE) after SOI (first 2 bytes)
        length = len(extra_comment) + 2
        com_segment = b"\xff\xfe" + length.to_bytes(2, "big") + extra_comment
        payload = MINIMAL_JPEG_BYTES[:2] + com_segment + MINIMAL_JPEG_BYTES[2:]
    else:
        payload = MINIMAL_JPEG_BYTES
    path.write_bytes(payload)
    return path


def _build_multi_roll_album(tmp_path: Path) -> tuple[Path, Path]:
    """Create a 2-level sub-album fixture with rolls R042 and R043."""
    archive_root = tmp_path / "Archive"
    parent_dir = archive_root / "2026" / "2026-07--09_Asia_Trip"
    leg_dir = parent_dir / "01_China"
    for sub in ("RAW", "Scans", "Edits", "Exports"):
        (leg_dir / sub).mkdir(parents=True, exist_ok=True)

    parent_cfg = AlbumConfig(
        album_id="2026-07-asia-trip",
        title="Asia Trip",
        category="Trip",
        date_start="2026-07-01",
        date_end="2026-09-01",
        locations=["Asia"],
    )
    save_album_yaml(parent_cfg, parent_dir / "album.yaml")

    leg_cfg = AlbumConfig(
        album_id="2026-07-asia-trip-china",
        parent_album="../album.yaml",
        title="China Leg",
        category="Trip",
        date_start="2026-07-04",
        date_end="2026-07-18",
        locations=["Asia/China"],
        gear=GearConfig(
            film=[
                FilmRollConfig(
                    roll_id="R042",
                    camera_make="Olympus",
                    camera_model="Olympus OM-1",
                    lenses=["Zuiko Auto-S 50mm f/1.8"],
                    stock_brand="Kodak",
                    stock_name="Gold 200",
                    iso_shot=200,
                    process="Standard",
                    lab="Darkroom8",
                    date_shot="2026-07-05",
                ),
                FilmRollConfig(
                    roll_id="R043",
                    camera_make="Minolta",
                    camera_model="Minolta X-700",
                    lenses=["MD 50mm f/1.7"],
                    stock_brand="Ilford",
                    stock_name="HP5 Plus",
                    film_type="B&W",
                    iso_shot=400,
                    process="Pushed +1",
                    lab="Darkroom8",
                    date_shot="2026-07-06",
                ),
            ]
        ),
    )
    save_album_yaml(leg_cfg, leg_dir / "album.yaml")
    return archive_root, leg_dir


def test_upward_yaml_resolution_from_staged_scans_subfolder(tmp_path: Path) -> None:
    """Verify load_effective_album_yaml and validate_album_nesting resolve past Scans/R042/."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    staged_dir = leg_dir / "Scans" / "R042"
    staged_file = _create_dummy_jpeg(staged_dir / "01.jpg")

    # Neither folder nor file inside Scans/R042 should raise a nesting depth error
    assert validate_album_nesting(staged_dir, archive_root=archive_root) == 2
    assert validate_album_nesting(staged_file, archive_root=archive_root) == 2

    eff_from_dir = load_effective_album_yaml(staged_dir, archive_root=archive_root)
    assert eff_from_dir.album_id == "2026-07-asia-trip-china"
    assert eff_from_dir.album_dir == leg_dir.resolve()

    eff_from_file = load_effective_album_yaml(staged_file, archive_root=archive_root)
    assert eff_from_file.album_id == "2026-07-asia-trip-china"
    assert eff_from_file.album_dir == leg_dir.resolve()


def test_stamp_auto_detects_flattens_and_cleans_up_staged_roll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify staging Scans/R042/01..03.jpg stamps, prefixes, moves to Scans/, and removes R042/."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    staged_r042 = leg_dir / "Scans" / "R042"

    for name in ("01.jpg", "02.jpg", "03.jpg"):
        _create_dummy_jpeg(staged_r042 / name)

    # Ensure no interactive prompt is invoked even though the album defines 2 rolls (R042, R043)
    def _forbid_prompt(*args: object, **kwargs: object) -> None:
        raise AssertionError("Interactive Prompt.ask should not be called for staged roll folder")

    monkeypatch.setattr("photoflow.commands.stamp.Prompt.ask", _forbid_prompt)

    stamp_command(
        paths=[leg_dir],
        roll=None,
        lens=None,
        pick_lens=False,
        archive_root=archive_root,
        profiles_path=None,
    )

    scans_dir = leg_dir / "Scans"
    # Staging directory Scans/R042/ must be removed
    assert not staged_r042.exists()

    expected_imgs = [scans_dir / f"R042_0{i}.jpg" for i in (1, 2, 3)]
    expected_xmps = [get_sidecar_path(p) for p in expected_imgs]
    for img, xmp in zip(expected_imgs, expected_xmps, strict=True):
        assert img.is_file(), f"Expected flattened image {img}"
        assert xmp.is_file(), f"Expected flattened sidecar {xmp}"

    meta = read_metadata_batch([*expected_imgs, *expected_xmps])

    expected_timestamps = [
        "2026:07:05 12:00:00",
        "2026:07:05 12:01:00",
        "2026:07:05 12:02:00",
    ]
    for idx, (img, xmp, exp_dt) in enumerate(
        zip(expected_imgs, expected_xmps, expected_timestamps, strict=True), start=1
    ):
        img_m = meta[img.resolve()]
        xmp_m = meta[xmp.resolve()]

        assert img_m.get("EXIF:Make") == "Olympus"
        assert img_m.get("EXIF:Model") == "Olympus OM-1"
        assert img_m.get("EXIF:LensModel") == "Zuiko Auto-S 50mm f/1.8"
        assert int(img_m.get("EXIF:ISO")) == 200
        assert img_m.get("EXIF:DateTimeOriginal") == exp_dt

        assert str(xmp_m.get("XMP-photoflow:RollID")) == "R042"
        assert str(xmp_m.get("XMP-photoflow:FrameNumber")) == str(idx)
        assert int(xmp_m.get("XMP-digiKam:ColorLabel")) == 5

        tags = extract_existing_tags(xmp_m)
        assert "Stage/Scan" in tags
        assert "Film/Roll/R042" in tags
        assert "Film/Lens/Zuiko Auto-S 50mm f/1.8" in tags


def test_stamp_collision_safety_does_not_overwrite_existing_scan(tmp_path: Path) -> None:
    """Ensure an existing Scans/R042_01.jpg is never silently overwritten when flattening."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    scans_dir = leg_dir / "Scans"

    # Pre-seed an existing Scans/R042_01.jpg with sentinel bytes
    existing_scan = _create_dummy_jpeg(scans_dir / "R042_01.jpg", extra_comment=b"ORIGINAL_SCAN_SENTINEL")
    original_bytes = existing_scan.read_bytes()

    # Stage a conflicting 01.jpg inside Scans/R042/
    staged_r042 = scans_dir / "R042"
    _create_dummy_jpeg(staged_r042 / "01.jpg", extra_comment=b"NEW_STAGED_SCAN")
    _create_dummy_jpeg(staged_r042 / "02.jpg")

    stamp_command(
        paths=[staged_r042],
        roll=None,
        lens=None,
        pick_lens=False,
        archive_root=archive_root,
        profiles_path=None,
    )

    # Original Scans/R042_01.jpg must be completely untouched
    assert existing_scan.read_bytes() == original_bytes

    # Conflicting staged file must be safely relocated with a disambiguating suffix
    disambiguated_img = scans_dir / "R042_01_1.jpg"
    disambiguated_xmp = get_sidecar_path(disambiguated_img)
    assert disambiguated_img.is_file()
    assert disambiguated_xmp.is_file()
    assert (scans_dir / "R042_02.jpg").is_file()
    assert not staged_r042.exists()


def test_stamp_multi_roll_staging_simultaneously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify staging Scans/R042/ and Scans/R043/ simultaneously processes both rolls cleanly."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    scans_dir = leg_dir / "Scans"
    staged_r042 = scans_dir / "R042"
    staged_r043 = scans_dir / "R043"

    for name in ("01.jpg", "02.jpg", "03.jpg"):
        _create_dummy_jpeg(staged_r042 / name)
        _create_dummy_jpeg(staged_r043 / name)

    def _forbid_prompt(*args: object, **kwargs: object) -> None:
        raise AssertionError("Interactive Prompt.ask should not be called for multi-roll staging")

    monkeypatch.setattr("photoflow.commands.stamp.Prompt.ask", _forbid_prompt)

    stamp_command(
        paths=[leg_dir],
        roll=None,
        lens=None,
        pick_lens=False,
        archive_root=archive_root,
        profiles_path=None,
    )

    assert not staged_r042.exists()
    assert not staged_r043.exists()

    r042_imgs = [scans_dir / f"R042_0{i}.jpg" for i in (1, 2, 3)]
    r043_imgs = [scans_dir / f"R043_0{i}.jpg" for i in (1, 2, 3)]
    all_xmps = [get_sidecar_path(p) for p in [*r042_imgs, *r043_imgs]]

    for p in [*r042_imgs, *r043_imgs, *all_xmps]:
        assert p.is_file(), f"Missing expected output file {p}"

    meta = read_metadata_batch([*r042_imgs, *r043_imgs, *all_xmps])

    # Verify R042 batch (Olympus OM-1, frame 1..3)
    for idx, img in enumerate(r042_imgs, start=1):
        img_m = meta[img.resolve()]
        xmp_m = meta[get_sidecar_path(img).resolve()]
        assert img_m.get("EXIF:Model") == "Olympus OM-1"
        assert str(xmp_m.get("XMP-photoflow:RollID")) == "R042"
        assert str(xmp_m.get("XMP-photoflow:FrameNumber")) == str(idx)
        assert "Film/Roll/R042" in extract_existing_tags(xmp_m)

    # Verify R043 batch (Minolta X-700, frame 1..3)
    for idx, img in enumerate(r043_imgs, start=1):
        img_m = meta[img.resolve()]
        xmp_m = meta[get_sidecar_path(img).resolve()]
        assert img_m.get("EXIF:Model") == "Minolta X-700"
        assert str(xmp_m.get("XMP-photoflow:RollID")) == "R043"
        assert str(xmp_m.get("XMP-photoflow:FrameNumber")) == str(idx)
        assert "Film/Roll/R043" in extract_existing_tags(xmp_m)


def test_selective_file_invocation_and_non_empty_cleanup_warning(tmp_path: Path) -> None:
    """Verify %F individual file selection inside Scans/R042/ and non-media cleanup safeguard."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    staged_r042 = leg_dir / "Scans" / "R042"
    f1 = _create_dummy_jpeg(staged_r042 / "01.jpg")
    f2 = _create_dummy_jpeg(staged_r042 / "02.jpg")
    notes_txt = staged_r042 / "lab_receipt.txt"
    notes_txt.write_text("Order #12345", encoding="utf-8")

    stamp_command(
        paths=[f1, f2],
        roll=None,
        lens=None,
        pick_lens=False,
        archive_root=archive_root,
        profiles_path=None,
    )

    scans_dir = leg_dir / "Scans"
    assert (scans_dir / "R042_01.jpg").is_file()
    assert (scans_dir / "R042_01.jpg.xmp").is_file()
    assert (scans_dir / "R042_02.jpg").is_file()
    assert (scans_dir / "R042_02.jpg.xmp").is_file()

    # Non-media file remains so staging folder is preserved
    assert staged_r042.is_dir()
    assert notes_txt.is_file()


def test_maintain_lint_whitelists_staged_roll_subfolders(tmp_path: Path) -> None:
    """Verify `photoflow maintain lint` reports staged roll folders as Staged / Unflattened Scans."""
    archive_root, leg_dir = _build_multi_roll_album(tmp_path)
    staged_r042 = leg_dir / "Scans" / "R042"
    _create_dummy_jpeg(staged_r042 / "01.jpg")

    issues = lint_archive(archive_root, archive_root=archive_root)
    assert len(issues) == 1
    assert issues[0].category == "Staged / Unflattened Scans"
    assert issues[0].severity in ("info", "warning")
    assert issues[0].path == staged_r042.resolve()

    res = runner.invoke(
        app,
        ["maintain", "lint", str(archive_root), "--archive-root", str(archive_root)],
    )
    assert res.exit_code == 0, res.output
    assert "Staged / Unflattened Scans" in res.output
    assert "Missing album.yaml" not in res.output


def test_cleanup_staging_dir_handles_fuse_eio_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify cleanup_staging_dir catches OSError [Errno 5] on rclone FUSE mounts without crashing."""
    staging_dir = tmp_path / "Scans" / "R001"
    staging_dir.mkdir(parents=True)

    def _raise_eio(self: Path) -> None:
        raise OSError(5, "Input/output error", str(self))

    monkeypatch.setattr(Path, "rmdir", _raise_eio)

    assert cleanup_staging_dir(staging_dir) is False

