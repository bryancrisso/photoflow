"""Implementation of `photoflow maintain` archive maintenance and linting commands."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.table import Table

from photoflow.core.config import load_profiles
from photoflow.core.yaml_loader import (
    MEDIA_SUBFOLDERS,
    YEAR_DIR_PATTERN,
    AlbumConfig,
    load_effective_album_yaml,
    normalize_input_path,
)


console = Console()
maintain_app = typer.Typer(
    name="maintain",
    help="Archive maintenance and linting commands.",
    no_args_is_help=True,
)

STAGED_ROLL_PATTERN = re.compile(r"^R\d+$", re.IGNORECASE)


@dataclass
class LintIssue:
    """Single archive lint finding."""

    path: Path
    category: str
    severity: Literal["info", "warning", "error"]
    message: str


def is_staged_roll_subfolder(
    folder: Path, album: AlbumConfig | None = None
) -> bool:
    """Return True if `folder` is a temporary roll staging directory directly under `Scans/`."""
    if not folder.is_dir():
        return False
    if folder.parent.name.lower() != "scans":
        return False

    name = folder.name.strip()
    if STAGED_ROLL_PATTERN.match(name):
        return True

    effective_album = album
    if effective_album is None:
        try:
            effective_album = load_effective_album_yaml(folder.parent.parent)
        except (FileNotFoundError, ValueError):
            effective_album = None

    if effective_album is not None:
        for roll in effective_album.gear.film:
            if roll.roll_id.lower() == name.lower():
                return True

    return False


def lint_archive(
    target_path: Path | str,
    *,
    archive_root: Path | str | None = None,
) -> list[LintIssue]:
    """Traverse an archive or album tree and validate album configurations and staging folders."""
    root = normalize_input_path(target_path).resolve()
    eff_archive_root = normalize_input_path(archive_root).resolve() if archive_root else None
    issues: list[LintIssue] = []

    if not root.exists():
        issues.append(
            LintIssue(
                path=root,
                category="Missing Path",
                severity="error",
                message=f"Target path '{root}' does not exist.",
            )
        )
        return issues

    def _inspect_scans_dir(scans_dir: Path, album: AlbumConfig | None) -> None:
        for child in sorted(scans_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if is_staged_roll_subfolder(child, album):
                issues.append(
                    LintIssue(
                        path=child,
                        category="Staged / Unflattened Scans",
                        severity="warning",
                        message=(
                            f"Staged / Unflattened Scans in '{child.name}' "
                            f"(run 'photoflow stamp' to flatten into Scans/)."
                        ),
                    )
                )
            else:
                issues.append(
                    LintIssue(
                        path=child,
                        category="Missing album.yaml",
                        severity="error",
                        message=(
                            f"Unconfigured directory '{child.name}' inside Scans/ "
                            f"does not match a roll ID or ^R\\d+$."
                        ),
                    )
                )

    def _walk_dir(current: Path) -> None:
        if current.name.startswith("."):
            return

        # If current is a media subfolder (RAW, Scans, Edits, Exports, Video)
        if current.name in MEDIA_SUBFOLDERS:
            if current.name == "Scans":
                parent_album: AlbumConfig | None = None
                try:
                    parent_album = load_effective_album_yaml(
                        current.parent, archive_root=eff_archive_root
                    )
                except (FileNotFoundError, ValueError):
                    parent_album = None
                _inspect_scans_dir(current, parent_album)
            return

        # If current is directly inside Scans/ (e.g., lint called directly on Scans/R042)
        if current.parent.name == "Scans":
            parent_album = None
            try:
                parent_album = load_effective_album_yaml(
                    current.parent.parent, archive_root=eff_archive_root
                )
            except (FileNotFoundError, ValueError):
                parent_album = None
            if is_staged_roll_subfolder(current, parent_album):
                issues.append(
                    LintIssue(
                        path=current,
                        category="Staged / Unflattened Scans",
                        severity="warning",
                        message=(
                            f"Staged / Unflattened Scans in '{current.name}' "
                            f"(run 'photoflow stamp' to flatten into Scans/)."
                        ),
                    )
                )
            else:
                issues.append(
                    LintIssue(
                        path=current,
                        category="Missing album.yaml",
                        severity="error",
                        message=f"Unconfigured directory '{current.name}' is missing album.yaml.",
                    )
                )
            return

        children = sorted(
            [c for c in current.iterdir() if c.is_dir() and not c.name.startswith(".")]
        )

        # Check if current is an archive root or a YYYY/ year folder
        is_year_dir = bool(YEAR_DIR_PATTERN.match(current.name))
        has_year_children = any(YEAR_DIR_PATTERN.match(c.name) for c in children)
        has_media_children = any(c.name in MEDIA_SUBFOLDERS for c in children)
        has_album_children = any((c / "album.yaml").is_file() for c in children)
        is_archive_container = (
            (eff_archive_root is not None and current == eff_archive_root)
            or has_year_children
            or (
                current == root
                and not (current / "album.yaml").is_file()
                and not has_media_children
                and has_album_children
            )
        )

        if is_year_dir or is_archive_container:
            for child in children:
                _walk_dir(child)
            return

        # Candidate album or sub-album directory
        yaml_file = current / "album.yaml"
        if yaml_file.is_file():
            try:
                load_effective_album_yaml(current, archive_root=eff_archive_root)
            except (FileNotFoundError, ValueError) as exc:
                issues.append(
                    LintIssue(
                        path=current,
                        category="Invalid album.yaml",
                        severity="error",
                        message=str(exc),
                    )
                )
        else:
            issues.append(
                LintIssue(
                    path=current,
                    category="Missing album.yaml",
                    severity="error",
                    message=f"Unconfigured album directory '{current.name}' is missing album.yaml.",
                )
            )

        for child in children:
            _walk_dir(child)

    _walk_dir(root)
    return issues


@maintain_app.command("lint")
def lint_command(
    target_path: Annotated[
        Path | None,
        typer.Argument(help="Archive root or album directory to lint."),
    ] = None,
    archive_root: Annotated[
        Path | None,
        typer.Option("--archive-root", help="Override archive_root directory from profiles.yaml."),
    ] = None,
    profiles_path: Annotated[
        Path | None,
        typer.Option("--config", help="Override path to profiles.yaml."),
    ] = None,
) -> None:
    """Validate archive folder structure, album.yaml files, and staged scan folders."""
    profiles = load_profiles(profiles_path)
    eff_archive_root = normalize_input_path(archive_root or profiles.archive_root_path)
    path_to_lint = normalize_input_path(target_path or eff_archive_root)

    issues = lint_archive(path_to_lint, archive_root=eff_archive_root)
    if not issues:
        console.print("[bold green]Archive lint passed with no issues.[/bold green]")
        return

    table = Table(title="Photoflow Archive Lint Report")
    table.add_column("Severity", style="bold", no_wrap=True)
    table.add_column("Category", style="cyan", no_wrap=True)
    table.add_column("Path")
    table.add_column("Details")

    error_count = 0
    for issue in issues:
        if issue.severity == "error":
            sev_label = "[red]ERROR[/red]"
            error_count += 1
        elif issue.severity == "warning":
            sev_label = "[yellow]WARN[/yellow]"
        else:
            sev_label = "[blue]INFO[/blue]"

        table.add_row(
            sev_label,
            issue.category,
            str(issue.path),
            issue.message,
        )

    console.print(table)
    if error_count > 0:
        raise typer.Exit(code=1)
