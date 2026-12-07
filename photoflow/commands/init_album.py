"""Implementation of `photoflow init` for interactive/CLI album and sub-album creation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt

from photoflow.core.config import ProfilesConfig, load_profiles
from photoflow.core.digikam_db import update_digikam_album
from photoflow.core.roll_registry import commit_roll_id, get_next_suggested_roll_id
from photoflow.core.yaml_loader import (
    MEDIA_SUBFOLDERS,
    SUB_ALBUM_PATTERN,
    AlbumConfig,
    DigitalGearConfig,
    FilmRollConfig,
    GearConfig,
    LensOverride,
    load_effective_album_yaml,
    merge_album_configs,
    normalize_input_path,
    save_album_yaml,
    validate_album_folder_name,
    validate_album_nesting,
)


console = Console()


def _sanitize_roll_dir_name(roll_id: str) -> str:
    """Ensure a roll_id is a safe single directory name with no path separators."""
    cleaned = re.sub(r"[/\\]+", "_", roll_id.strip()).lstrip(".")
    return cleaned


def _resolve_roll_staging_dirs(
    album_dir: Path, mode: str, effective_cfg: AlbumConfig
) -> list[Path]:
    """Return `Scans/<roll_id>` staging directories for leaf albums (`flat` or `subalbum`)."""
    if mode == "parent":
        return []
    staging_dirs: list[Path] = []
    seen: set[str] = set()
    for roll in effective_cfg.gear.film:
        safe_id = _sanitize_roll_dir_name(roll.roll_id)
        if safe_id and safe_id not in seen:
            seen.add(safe_id)
            staging_dirs.append(album_dir / "Scans" / safe_id)
    return staging_dirs


def _sanitize_slug(name: str) -> str:
    """Convert spaces and invalid characters in an event name to underscores."""
    cleaned = re.sub(r"\s+", "_", name.strip())
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", cleaned)
    return cleaned


def parse_lens_overrides_input(
    raw_input: str, profiles: ProfilesConfig
) -> list[LensOverride]:
    """Parse an override string like `zuiko_28: 14-18, 22; zuiko_50: 1-5` into LensOverride objects."""
    text = raw_input.strip()
    if not text or text.lower() == "none":
        return []

    overrides: list[LensOverride] = []
    for entry in text.split(";"):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        lens_part, frames_part = entry.split(":", 1)
        resolved_lens = profiles.resolve_lens(lens_part.strip())
        frames: list[int | str] = []
        for token in frames_part.split(","):
            tok = token.strip()
            if not tok:
                continue
            if tok.isdigit():
                frames.append(int(tok))
            else:
                frames.append(tok)
        if frames:
            overrides.append(LensOverride(lens=resolved_lens, frames=frames))
    return overrides


def build_folder_name(
    mode: str,
    date_start: str,
    event_name: str,
    date_end: str | None = None,
) -> tuple[str, str]:
    """Compute `(year_str, folder_name)` from mode, dates, and event_name."""
    slug = _sanitize_slug(event_name)
    if not slug:
        raise ValueError("Event/album name cannot be empty.")

    # Check if the caller already passed a complete valid folder name
    try:
        validate_album_folder_name(slug, allow_subalbum=(mode == "subalbum"))
        if mode == "subalbum":
            year_str = date_start[:4] if len(date_start) >= 4 and date_start[:4].isdigit() else "2026"
            return year_str, slug
        return slug[:4], slug
    except ValueError:
        pass

    if mode == "subalbum":
        year_str = date_start[:4] if len(date_start) >= 4 and date_start[:4].isdigit() else "2026"
        validate_album_folder_name(slug, allow_subalbum=True)
        return year_str, slug

    if mode == "parent":
        year_str = date_start[:4]
        start_month = date_start[5:7] if len(date_start) >= 7 else "01"
        end_month = (
            date_end[5:7]
            if date_end and len(date_end) >= 7
            else (date_end[:2] if date_end and len(date_end) == 2 else start_month)
        )
        folder_name = f"{year_str}-{start_month}--{end_month}_{slug}"
        validate_album_folder_name(folder_name, allow_subalbum=False)
        return year_str, folder_name

    # mode == "flat"
    year_str = date_start[:4]
    if date_start.endswith("-00"):
        folder_name = f"{year_str}-00_{slug}"
    elif "--" in date_start:
        folder_name = f"{date_start}_{slug}"
    else:
        start_month = date_start[5:7] if len(date_start) >= 7 else None
        end_month = (
            date_end[5:7]
            if date_end and len(date_end) >= 7
            else (date_end[:2] if date_end and len(date_end) == 2 else start_month)
        )
        if start_month and end_month and (start_month != end_month or len(date_start) == 7):
            folder_name = f"{year_str}-{start_month}--{end_month}_{slug}"
        else:
            folder_name = f"{date_start}_{slug}"
    validate_album_folder_name(folder_name, allow_subalbum=False)
    return year_str, folder_name


def init_command(
    target_dir: Annotated[
        Path | None,
        typer.Argument(
            help="Target album directory (or parent directory for subalbum). Defaults to current working directory if inside an album.",
        ),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", "-m", help="Album mode: flat, parent, or subalbum."),
    ] = None,
    date_start: Annotated[
        str | None,
        typer.Option("--date", "--date-start", "-d", help="Start date (YYYY-MM-DD or YYYY-00)."),
    ] = None,
    date_end: Annotated[
        str | None,
        typer.Option("--date-end", help="End date (YYYY-MM-DD or YYYY-MM)."),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", "-n", help="Event or sub-album leg name."),
    ] = None,
    title: Annotated[
        str | None,
        typer.Option("--title", "-t", help="Human-readable album title."),
    ] = None,
    category: Annotated[
        str | None,
        typer.Option(
            "--category",
            "-c",
            help="Album category: Trip, Day_Outing, Event, Film_Roll, Shoot, Misc.",
        ),
    ] = None,
    locations: Annotated[
        str | None,
        typer.Option("--locations", "-l", help="Comma-separated hierarchical locations."),
    ] = None,
    parent_path: Annotated[
        Path | None,
        typer.Option("--parent", "-p", help="Parent album directory (for subalbum mode)."),
    ] = None,
    digital_cameras: Annotated[
        str | None,
        typer.Option("--digital", help="Comma-separated digital camera keys (or 'none')."),
    ] = None,
    digital_lenses: Annotated[
        str | None,
        typer.Option("--digital-lenses", help="Comma-separated lens keys/names for digital camera."),
    ] = None,
    notes: Annotated[
        str | None,
        typer.Option("--notes", help="Optional album notes."),
    ] = None,
    auto_roll_id: Annotated[
        bool,
        typer.Option(
            "--auto-roll-id",
            help="Automatically accept sequential suggested Roll ID (e.g. R001, R042).",
        ),
    ] = False,
    rolls: Annotated[
        int | None,
        typer.Option("--rolls", help="Number of film rolls to initialize (e.g. 1 or 3)."),
    ] = None,
    film_camera: Annotated[
        str | None,
        typer.Option("--film-camera", help="Default film camera key for auto rolls."),
    ] = None,
    film_lenses: Annotated[
        str | None,
        typer.Option("--film-lens", "--film-lenses", help="Default film lens key(s) for auto rolls."),
    ] = None,
    film_stock: Annotated[
        str | None,
        typer.Option("--film-stock", help="Default film stock key for auto rolls."),
    ] = None,
    film_process: Annotated[
        str | None,
        typer.Option("--process", help="Default film process for auto rolls."),
    ] = None,
    film_lab: Annotated[
        str | None,
        typer.Option("--lab", help="Default processing lab for auto rolls."),
    ] = None,
    archive_root: Annotated[
        Path | None,
        typer.Option("--archive-root", help="Override archive_root directory from profiles.yaml."),
    ] = None,
    profiles_path: Annotated[
        Path | None,
        typer.Option("--config", help="Override path to profiles.yaml."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview directory structure and album.yaml without writing."),
    ] = False,
) -> None:
    """Initialize a new flat album, multi-month parent album, or sub-album."""
    profiles = load_profiles(profiles_path)
    root_dir = normalize_input_path(archive_root or profiles.archive_root_path)

    # 1. Mode selection
    cwd = Path.cwd().resolve()
    is_in_album = (cwd / "album.yaml").is_file()

    resolved_mode = (mode or "").strip().lower()
    if not resolved_mode:
        default_mode = "subalbum" if is_in_album else "flat"
        resolved_mode = Prompt.ask(
            "Album Mode",
            choices=["flat", "parent", "subalbum"],
            default=default_mode,
        ).lower()
    if resolved_mode not in {"flat", "parent", "subalbum"}:
        console.print(f"[red]Invalid mode '{resolved_mode}'. Must be flat, parent, or subalbum.[/red]")
        raise typer.Exit(code=1)

    resolved_parent_dir: Path | None = None
    parent_yaml_cfg: AlbumConfig | None = None
    if resolved_mode == "subalbum":
        if parent_path is not None:
            resolved_parent_dir = normalize_input_path(parent_path).resolve()
        elif target_dir is not None:
            resolved_parent_dir = normalize_input_path(target_dir).resolve()
        elif is_in_album:
            resolved_parent_dir = cwd
        else:
            raw_parent = Prompt.ask("Parent album folder path", default=str(cwd))
            p_text = raw_parent.strip()
            if not p_text or p_text == ".":
                p_cand = cwd
            else:
                p_cand = normalize_input_path(p_text)
                if not p_cand.is_absolute() and not p_cand.exists():
                    p_cand = root_dir / p_cand
            resolved_parent_dir = p_cand.resolve()

        if resolved_parent_dir is not None and (resolved_parent_dir / "album.yaml").is_file():
            try:
                parent_yaml_cfg = load_effective_album_yaml(resolved_parent_dir)
            except Exception:
                parent_yaml_cfg = None

    # 2. Dates, Name, Category, Locations
    default_date = (
        (parent_yaml_cfg.date_start if parent_yaml_cfg and parent_yaml_cfg.date_start else None)
        or "2026-05-14"
    )
    resolved_date_start = (date_start or "").strip()
    if not resolved_date_start:
        prompt_label = (
            "Start Date (YYYY-MM-DD or YYYY-MM)"
            if resolved_mode in {"parent", "subalbum"}
            else "Start Date (YYYY-MM-DD, YYYY-MM, or YYYY-00)"
        )
        try:
            resolved_date_start = Prompt.ask(prompt_label, default=default_date).strip()
        except (EOFError, KeyboardInterrupt):
            resolved_date_start = default_date

    resolved_date_end = date_end.strip() if date_end is not None else None
    if not resolved_date_end:
        default_end = (
            (parent_yaml_cfg.date_end if parent_yaml_cfg and parent_yaml_cfg.date_end else None)
            or resolved_date_start
        )
        try:
            resolved_date_end = Prompt.ask(
                "End Date (YYYY-MM-DD or YYYY-MM)",
                default=default_end,
            ).strip()
        except (EOFError, KeyboardInterrupt):
            resolved_date_end = default_end

    resolved_name = (name or "").strip()
    if not resolved_name:
        name_prompt = (
            "Sub-album Leg Name (e.g. China or 01_China)"
            if resolved_mode == "subalbum"
            else "Event Name (e.g. LakeDistrict_Hike)"
        )
        resolved_name = Prompt.ask(name_prompt).strip()

    default_category = (
        (parent_yaml_cfg.category if parent_yaml_cfg and parent_yaml_cfg.category else None)
        or ("Trip" if resolved_mode in {"parent", "subalbum"} else "Event")
    )
    resolved_category = (category or "").strip()
    if not resolved_category:
        try:
            resolved_category = Prompt.ask(
                "Category (Trip/Day_Outing/Event/Film_Roll/Shoot/Misc)",
                default=default_category,
            ).strip()
        except (EOFError, KeyboardInterrupt):
            resolved_category = default_category

    if locations is not None:
        raw_locations = locations
    else:
        try:
            raw_locations = Prompt.ask("Locations (comma-separated, e.g. Europe/UK/Lake District)", default="")
        except (EOFError, KeyboardInterrupt):
            raw_locations = ""
    location_list = [loc.strip() for loc in raw_locations.split(",") if loc.strip()]

    # 3. Decoupled Gear & Film Selector
    digital_gear_list: list[DigitalGearConfig] = []
    avail_digital = list(profiles.cameras.digital.keys())
    if digital_cameras is not None:
        raw_dig = digital_cameras
    else:
        dig_hint = f" ({', '.join(avail_digital)})" if avail_digital else ""
        try:
            raw_dig = Prompt.ask(
                f"Digital camera keys{dig_hint} (comma-separated, or 'none')",
                default="",
            )
        except (EOFError, KeyboardInterrupt):
            raw_dig = ""

    if raw_dig.strip() and raw_dig.strip().lower() != "none":
        for cam_key in [k.strip() for k in raw_dig.split(",") if k.strip()]:
            cam_prof = profiles.cameras.digital.get(cam_key)
            body_name = cam_prof.model if cam_prof else cam_key
            make_name = cam_prof.make if cam_prof else None

            if digital_lenses is not None:
                raw_dlenses = digital_lenses
            else:
                raw_dlenses = Prompt.ask(
                    f"Lenses for {body_name} (keys: {', '.join(profiles.lenses.keys())})",
                    default="",
                )
            chosen_lenses = [
                profiles.resolve_lens(lk.strip())
                for lk in raw_dlenses.split(",")
                if lk.strip() and lk.strip().lower() != "none"
            ]
            digital_gear_list.append(
                DigitalGearConfig(body=body_name, lenses=chosen_lenses, make=make_name)
            )

    film_rolls_list: list[FilmRollConfig] = []
    session_allocated: set[str] = set()

    # Determine whether to prompt for film rolls:
    # If rolls is explicitly 0, skip film rolls.
    # If digital_cameras is passed via CLI option (and neither auto_roll_id nor rolls was passed), skip film rolls.
    skip_film = (rolls == 0) or (digital_cameras is not None and rolls is None and not auto_roll_id)

    if not skip_film:
        avail_film_cams = ", ".join(profiles.cameras.film.keys())
        avail_lenses = ", ".join(profiles.lenses.keys())
        avail_stocks = ", ".join(profiles.film_stocks.keys())
        avail_labs = ", ".join(profiles.labs.keys())

        effective_target_rolls = rolls
        if auto_roll_id and effective_target_rolls is None:
            effective_target_rolls = 1

        roll_idx = 0
        while True:
            if effective_target_rolls is not None and roll_idx >= effective_target_rolls:
                break

            suggested_id = get_next_suggested_roll_id(profiles, session_allocated)

            if auto_roll_id:
                roll_id = suggested_id
            else:
                if effective_target_rolls is None:
                    confirm_label = (
                        "Add a film roll?" if roll_idx == 0 else "Add another film roll?"
                    )
                    try:
                        wants_roll = Confirm.ask(confirm_label, default=False)
                    except (EOFError, KeyboardInterrupt):
                        wants_roll = False
                    if not wants_roll:
                        break

                console.print(f"Suggested Roll ID: [{suggested_id}]")
                try:
                    raw_roll = Prompt.ask(
                        "Enter Roll ID (press Enter to accept)",
                        default=suggested_id,
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    raw_roll = suggested_id if effective_target_rolls is not None else "done"

                if not raw_roll or raw_roll.lower() in {"done", "none", "q", "exit", "no"}:
                    break
                roll_id = raw_roll

            session_allocated.add(roll_id)
            roll_idx += 1

            default_cam_key = next(iter(profiles.cameras.film.keys()), "om1")
            if auto_roll_id:
                cam_key = film_camera or default_cam_key
            else:
                try:
                    cam_key = Prompt.ask(
                        f"Film camera key ({avail_film_cams})",
                        default=film_camera or default_cam_key,
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    cam_key = film_camera or default_cam_key

            fcam = profiles.cameras.film.get(cam_key)
            cam_make = fcam.make if fcam else cam_key
            cam_model = fcam.model if fcam else cam_key
            cam_format = fcam.format if fcam else "35mm"

            default_flens = next(iter(profiles.lenses.keys()), "")
            if auto_roll_id:
                raw_flenses = film_lenses or default_flens
            else:
                try:
                    raw_flenses = Prompt.ask(
                        f"Film lens key(s) ({avail_lenses})",
                        default=film_lenses or default_flens,
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    raw_flenses = film_lenses or default_flens

            roll_lens_keys = [k.strip() for k in raw_flenses.split(",") if k.strip()]
            roll_lenses = [profiles.resolve_lens(k) for k in roll_lens_keys]

            default_lens_val: str | None = None
            overrides_list: list[LensOverride] = []
            if len(roll_lenses) == 1:
                default_lens_val = roll_lenses[0]
            elif len(roll_lenses) > 1:
                if auto_roll_id:
                    default_lens_val = roll_lenses[0]
                else:
                    try:
                        raw_def = Prompt.ask(
                            f"Default lens for roll {roll_id} ({', '.join(roll_lens_keys)} or 'none')",
                            default=roll_lens_keys[0],
                        ).strip()
                        if raw_def and raw_def.lower() != "none":
                            default_lens_val = profiles.resolve_lens(raw_def)
                    except (EOFError, KeyboardInterrupt):
                        default_lens_val = roll_lenses[0]

                    try:
                        raw_ov = Prompt.ask(
                            "Frame lens overrides (e.g. 'zuiko_28: 14-18, 22' or blank)",
                            default="",
                        ).strip()
                        if raw_ov:
                            overrides_list = parse_lens_overrides_input(raw_ov, profiles)
                    except (EOFError, KeyboardInterrupt):
                        overrides_list = []

            default_stock_key = next(iter(profiles.film_stocks.keys()), "gold200")
            if auto_roll_id:
                stock_key = film_stock or default_stock_key
            else:
                try:
                    stock_key = Prompt.ask(
                        f"Film stock key ({avail_stocks})",
                        default=film_stock or default_stock_key,
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    stock_key = film_stock or default_stock_key

            stock_prof = profiles.film_stocks.get(stock_key)
            stock_brand = stock_prof.brand if stock_prof else "Kodak"
            stock_name = stock_prof.name if stock_prof else stock_key
            film_type = stock_prof.type if stock_prof else "Color Negative"
            iso_shot = stock_prof.iso if stock_prof else 200

            if auto_roll_id:
                process_val = film_process or "Standard"
            else:
                try:
                    process_val = Prompt.ask(
                        "Process (Standard / Pushed +1 / Pushed +2 / Pulled -1)",
                        default=film_process or "Standard",
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    process_val = film_process or "Standard"

            default_lab_key = next(iter(profiles.labs.keys()), "")
            if auto_roll_id:
                lab_key = film_lab or default_lab_key
            else:
                try:
                    lab_key = Prompt.ask(
                        f"Processing lab key ({avail_labs})",
                        default=film_lab or default_lab_key,
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    lab_key = film_lab or default_lab_key
            lab_val = profiles.resolve_lab(lab_key) if lab_key else ""

            film_rolls_list.append(
                FilmRollConfig(
                    roll_id=roll_id,
                    camera_make=cam_make,
                    camera_model=cam_model,
                    lenses=roll_lenses,
                    default_lens=default_lens_val,
                    lens_overrides=overrides_list,
                    stock_brand=stock_brand,
                    stock_name=stock_name,
                    format=cam_format,
                    film_type=film_type,
                    iso_shot=iso_shot,
                    process=process_val,
                    lab=lab_val,
                    date_shot=resolved_date_start,
                )
            )

    # 4. Build directory path and validate naming + nesting depth
    try:
        year_str, folder_name = build_folder_name(
            resolved_mode,
            resolved_date_start,
            resolved_name,
            resolved_date_end,
        )
    except ValueError as exc:
        console.print(f"[red]Validation error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if resolved_mode == "subalbum":
        assert resolved_parent_dir is not None
        album_dir = resolved_parent_dir / folder_name
        parent_album_ref = "../album.yaml"
        album_id_str = f"{resolved_parent_dir.name}-{folder_name}".lower().replace("_", "-")
    else:
        album_dir = root_dir / year_str / folder_name
        parent_album_ref = None
        album_id_str = folder_name.lower().replace("_", "-")

    try:
        nesting_depth = validate_album_nesting(
            album_dir,
            archive_root=root_dir if album_dir.is_relative_to(root_dir) else None,
            validate_names=True,
        )
    except ValueError as exc:
        console.print(f"[red]Nesting validation error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    resolved_title = title or resolved_name.replace("_", " ").strip()
    album_cfg = AlbumConfig(
        album_id=album_id_str,
        parent_album=parent_album_ref,
        title=resolved_title,
        category=resolved_category,
        date_start=resolved_date_start,
        date_end=resolved_date_end,
        status="staging",
        locations=location_list,
        album_tags=[],
        gear=GearConfig(digital=digital_gear_list, film=film_rolls_list),
        notes=notes or "",
        folder_name=folder_name,
        nesting_depth=nesting_depth,
        album_dir=album_dir,
    )

    subfolders_to_create = [] if resolved_mode == "parent" else sorted(MEDIA_SUBFOLDERS)
    preview_effective_cfg = (
        merge_album_configs(parent_yaml_cfg, album_cfg)
        if resolved_mode == "subalbum" and parent_yaml_cfg is not None
        else album_cfg
    )
    planned_roll_dirs = _resolve_roll_staging_dirs(album_dir, resolved_mode, preview_effective_cfg)

    if dry_run:
        dry_lines = [
            f"[bold green]Dry Run:[/bold green] Would create album at [cyan]{album_dir}[/cyan]",
            f"Subfolders: {', '.join(subfolders_to_create) if subfolders_to_create else '(none - parent album)'}",
        ]
        if planned_roll_dirs:
            rel_rolls = ", ".join(f"Scans/{d.name}/" for d in planned_roll_dirs)
            dry_lines.append(f"Roll Staging Folders: [cyan]{rel_rolls}[/cyan]")
        console.print(
            Panel(
                "\n".join(dry_lines),
                title="photoflow init (dry-run)",
            )
        )
        return

    album_dir.mkdir(parents=True, exist_ok=True)
    for sub in subfolders_to_create:
        (album_dir / sub).mkdir(parents=True, exist_ok=True)

    yaml_file = save_album_yaml(album_cfg, album_dir / "album.yaml")

    # Commit any film rolls added in this album to profiles.yaml
    for roll in album_cfg.gear.film:
        commit_roll_id(roll.roll_id, profiles, profiles_path)

    # Load effective config (merging parent if subalbum) before creating roll staging dirs & updating digikam4.db
    try:
        effective_cfg = load_effective_album_yaml(yaml_file)
    except Exception:
        effective_cfg = preview_effective_cfg

    created_roll_dirs = _resolve_roll_staging_dirs(album_dir, resolved_mode, effective_cfg)
    for staging_dir in created_roll_dirs:
        staging_dir.mkdir(parents=True, exist_ok=True)

    update_digikam_album(
        effective_cfg,
        album_dir,
        root_dir,
        profiles.digikam_db_path,
    )

    summary_lines = [
        f"Created [bold green]{resolved_mode}[/bold green] album at [cyan]{album_dir}[/cyan]",
        f"Metadata saved to [cyan]{yaml_file}[/cyan]",
    ]
    if created_roll_dirs:
        rel_rolls = ", ".join(f"Scans/{d.name}/" for d in created_roll_dirs)
        summary_lines.append(f"Roll Staging Folders: [cyan]{rel_rolls}[/cyan]")

    console.print(
        Panel(
            "\n".join(summary_lines),
            title="photoflow init",
        )
    )
