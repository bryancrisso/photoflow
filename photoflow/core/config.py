"""Configuration loader for ~/.config/photoflow/profiles.yaml."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator


DEFAULT_PROFILES_PATH = Path("~/.config/photoflow/profiles.yaml")


class DigitalCameraProfile(BaseModel):
    """Digital camera body profile."""

    make: str
    model: str
    mount: str | None = None


class FilmCameraProfile(BaseModel):
    """Film camera body profile."""

    make: str
    model: str
    format: str = "35mm"
    mount: str | None = None


class CamerasInventory(BaseModel):
    """Decoupled camera body inventory split into digital and film."""

    digital: dict[str, DigitalCameraProfile] = Field(default_factory=dict)
    film: dict[str, FilmCameraProfile] = Field(default_factory=dict)


class FilmStockProfile(BaseModel):
    """Film stock definition."""

    brand: str
    name: str
    type: str = "Color Negative"
    iso: int = 200


class ProfilesConfig(BaseModel):
    """Root configuration model for ~/.config/photoflow/profiles.yaml."""

    archive_root: str = "~/PhotoWorkspace/Archive"
    digikam_db: str = "~/PhotoWorkspace/digikam_db/digikam4.db"
    rclone_cache_dir: str = "~/PhotoWorkspace/.rclone_cache/vfs/gdrive/PhotoArchive"
    rclone_rc_url: str = "http://127.0.0.1:5572"
    last_roll_id: str | None = None

    cameras: CamerasInventory = Field(default_factory=CamerasInventory)
    lenses: dict[str, str] = Field(default_factory=dict)
    film_stocks: dict[str, FilmStockProfile] = Field(default_factory=dict)
    labs: dict[str, str] = Field(default_factory=dict)

    _config_source: Path | None = PrivateAttr(default=None)

    @field_validator("lenses", mode="before")
    @classmethod
    def _normalize_lenses(cls, v: Any) -> dict[str, str]:
        if not v:
            return {}
        if isinstance(v, dict):
            normalized: dict[str, str] = {}
            for k, val in v.items():
                if isinstance(val, str):
                    normalized[str(k)] = val
                elif isinstance(val, dict):
                    normalized[str(k)] = str(val.get("name") or val.get("model") or k)
                else:
                    normalized[str(k)] = str(val)
            return normalized
        return v

    @property
    def archive_root_path(self) -> Path:
        """Expanded Path to the archive root directory."""
        return Path(self.archive_root).expanduser()

    @property
    def digikam_db_path(self) -> Path:
        """Expanded Path to digikam4.db."""
        return Path(self.digikam_db).expanduser()

    @property
    def rclone_cache_path(self) -> Path:
        """Expanded Path to the rclone VFS cache directory."""
        return Path(self.rclone_cache_dir).expanduser()

    def resolve_lens(self, key_or_name: str) -> str:
        """Resolve a lens key from profiles.yaml or return the literal string."""
        return self.lenses.get(key_or_name, key_or_name)

    def resolve_lab(self, key_or_name: str) -> str:
        """Resolve a processing lab key from profiles.yaml or return the literal string."""
        return self.labs.get(key_or_name, key_or_name)

    def to_yaml_dict(self) -> dict[str, Any]:
        """Convert ProfilesConfig to a clean dictionary matching profiles.yaml layout."""
        data: dict[str, Any] = {
            "archive_root": self.archive_root,
            "digikam_db": self.digikam_db,
            "rclone_cache_dir": self.rclone_cache_dir,
            "rclone_rc_url": self.rclone_rc_url,
        }
        if self.last_roll_id is not None:
            data["last_roll_id"] = self.last_roll_id
        data["cameras"] = {
            "digital": {
                k: {
                    "make": v.make,
                    "model": v.model,
                    **({"mount": v.mount} if v.mount is not None else {}),
                }
                for k, v in self.cameras.digital.items()
            },
            "film": {
                k: {
                    "make": v.make,
                    "model": v.model,
                    "format": v.format,
                    **({"mount": v.mount} if v.mount is not None else {}),
                }
                for k, v in self.cameras.film.items()
            },
        }
        data["lenses"] = dict(self.lenses)
        data["film_stocks"] = {
            k: {
                "brand": v.brand,
                "name": v.name,
                "type": v.type,
                "iso": v.iso,
            }
            for k, v in self.film_stocks.items()
        }
        data["labs"] = dict(self.labs)
        return data


def load_profiles(config_path: Path | str | None = None) -> ProfilesConfig:
    """Load and validate ~/.config/photoflow/profiles.yaml."""
    if config_path is None:
        env_path = os.environ.get("PHOTOFLOW_PROFILES") or os.environ.get("PHOTOFLOW_CONFIG")
        path = Path(env_path).expanduser() if env_path else DEFAULT_PROFILES_PATH.expanduser()
    else:
        path = Path(config_path).expanduser()

    if not path.exists():
        cfg = ProfilesConfig()
        cfg._config_source = path
        return cfg

    with path.open("r", encoding="utf-8") as fh:
        raw_data = yaml.safe_load(fh) or {}

    cfg = ProfilesConfig.model_validate(raw_data)
    cfg._config_source = path
    return cfg


def save_profiles(config: ProfilesConfig, path: Path | str | None = None) -> None:
    """Save ProfilesConfig cleanly and atomically back to path or ~/.config/photoflow/profiles.yaml."""
    if path is None:
        target_path = (
            config._config_source
            or (
                Path(os.environ["PHOTOFLOW_PROFILES"]).expanduser()
                if "PHOTOFLOW_PROFILES" in os.environ
                else (
                    Path(os.environ["PHOTOFLOW_CONFIG"]).expanduser()
                    if "PHOTOFLOW_CONFIG" in os.environ
                    else DEFAULT_PROFILES_PATH.expanduser()
                )
            )
        )
    else:
        target_path = Path(path).expanduser()

    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = config.to_yaml_dict()

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_path.parent,
        delete=False,
        prefix=".profiles_",
        suffix=".tmp",
    ) as tmp:
        yaml.safe_dump(payload, tmp, sort_keys=False, allow_unicode=True)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name

    os.replace(tmp_name, target_path)
    config._config_source = target_path
