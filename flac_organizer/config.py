"""Configuration model and TOML loader for flac-organizer."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from typing import Any


DEFAULT_KEEP_TAGS: tuple[str, ...] = (
    "TITLE",
    "ARTIST",
    "ALBUMARTIST",
    "ALBUM",
    "DATE",
    "ORIGINALDATE",
    "TRACKNUMBER",
    "TRACKTOTAL",
    "DISCNUMBER",
    "DISCTOTAL",
    "GENRE",
    "COMPOSER",
    "PERFORMER",
    "CONDUCTOR",
    "LYRICIST",
    "LABEL",
    "ORGANIZATION",
    "CATALOGNUMBER",
    "ISRC",
    "BARCODE",
    "LYRICS",
    "UNSYNCEDLYRICS",
    "COMPILATION",
    "MUSICBRAINZ_TRACKID",
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "MUSICBRAINZ_RELEASEGROUPID",
    "REPLAYGAIN_TRACK_GAIN",
    "REPLAYGAIN_TRACK_PEAK",
    "REPLAYGAIN_ALBUM_GAIN",
    "REPLAYGAIN_ALBUM_PEAK",
    "REPLAYGAIN_REFERENCE_LOUDNESS",
)


@dataclass
class TagConfig:
    """Rules for normalizing FLAC Vorbis Comments."""

    normalize_unicode_nfc: bool = True
    strip_whitespace: bool = True
    normalize_date: bool = True
    # Store DATE as ISO "YYYY-MM-DD" ("iso") or dotted "YYYY.MM.DD" ("dot")
    date_tag_style: str = "iso"
    # Pad TRACKNUMBER in tags (e.g. "01" if 2, or unpadded "1" if 0)
    tracknumber_pad_width: int = 2
    # Pad DISCNUMBER in tags (0 = unpadded "1", 2 = "01")
    discnumber_pad_width: int = 0
    # Populate ALBUMARTIST from ARTIST when missing (if album has a single artist)
    fill_missing_albumartist: bool = True
    # Set ALBUMARTIST to this value when a folder has mixed artists and no ALBUMARTIST
    various_artists_name: str = "Various Artists"
    # Remove empty tag values
    remove_empty_tags: bool = True
    # Convert legacy TOTALTRACKS/TOTALDISCS into TRACKTOTAL/DISCTOTAL
    migrate_legacy_totals: bool = True
    # Only keep whitelisted tags if True (default False = non-destructive)
    prune_unknown_tags: bool = False
    allowed_tags: list[str] = field(default_factory=lambda: list(DEFAULT_KEEP_TAGS))


@dataclass
class NamingConfig:
    """Rules for folder structure and filename formatting."""

    # Target structure: Artist / [YYYY.mm.dd] Album / 01. Title.flac
    # Multi-disc tracks: 101. Title.flac, 201. Title.flac
    date_separator: str = "."
    always_disc_prefix: bool = False
    # If True, fall back to "Unknown Artist" / "Unknown Album" instead of skipping
    allow_unknown_metadata: bool = False
    # Replacement strategy for illegal path chars: "fullwidth" or "underscore"
    sanitize_style: str = "fullwidth"
    max_component_bytes: int = 240


@dataclass
class ReplayGainConfig:
    """Rules for Track & Album ReplayGain calculation."""

    enabled: bool = True
    # "auto" (rsgain -> metaflac), "rsgain", or "metaflac"
    backend: str = "auto"
    # Recalculate even if all ReplayGain tags already exist
    force: bool = False
    # Target loudness in LUFS for rsgain (standard ReplayGain 2.0 = -18.0)
    loudness: float = -18.0
    # Use true-peak calculation with rsgain (recommended for preventing clipping)
    true_peak: bool = True
    # Clipping protection for rsgain: "p" (positive gain only), "a" (always), "n" (none)
    clip_mode: str = "p"
    # Preserve file mtime when writing ReplayGain tags
    preserve_mtime: bool = False


@dataclass
class OrganizerConfig:
    """Top-level configuration for flac-organizer."""

    mode: str = "copy"  # "copy" | "move"
    dry_run: bool = False
    prune_empty_dirs: bool = False
    include_sidecars: bool = True
    tags: TagConfig = field(default_factory=TagConfig)
    naming: NamingConfig = field(default_factory=NamingConfig)
    replaygain: ReplayGainConfig = field(default_factory=ReplayGainConfig)

    @classmethod
    def from_toml(cls, path: Path) -> "OrganizerConfig":
        """Load configuration from a TOML file, merging onto defaults."""
        with path.open("rb") as f:
            raw: dict[str, Any] = tomllib.load(f)

        cfg = cls()
        general = raw.get("general", {})
        if "mode" in general:
            cfg.mode = str(general["mode"])
        if "dry_run" in general:
            cfg.dry_run = bool(general["dry_run"])
        if "prune_empty_dirs" in general:
            cfg.prune_empty_dirs = bool(general["prune_empty_dirs"])
        if "include_sidecars" in general:
            cfg.include_sidecars = bool(general["include_sidecars"])

        _apply_section(cfg.tags, raw.get("tags", {}))
        _apply_section(cfg.naming, raw.get("naming", {}))
        _apply_section(cfg.replaygain, raw.get("replaygain", {}))
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.mode not in ("copy", "move"):
            raise ValueError(f"Invalid mode: {self.mode!r} (expected 'copy' or 'move')")
        if self.tags.date_tag_style not in ("iso", "dot"):
            raise ValueError(
                f"Invalid tags.date_tag_style: {self.tags.date_tag_style!r} (expected 'iso' or 'dot')"
            )
        if self.naming.sanitize_style not in ("fullwidth", "underscore"):
            raise ValueError(
                f"Invalid naming.sanitize_style: {self.naming.sanitize_style!r} "
                "(expected 'fullwidth' or 'underscore')"
            )
        if self.replaygain.backend not in ("auto", "rsgain", "metaflac"):
            raise ValueError(
                f"Invalid replaygain.backend: {self.replaygain.backend!r} "
                "(expected 'auto', 'rsgain', or 'metaflac')"
            )
        if self.replaygain.clip_mode not in ("p", "a", "n"):
            raise ValueError(
                f"Invalid replaygain.clip_mode: {self.replaygain.clip_mode!r} "
                "(expected 'p', 'a', or 'n')"
            )


def _apply_section(target: Any, values: dict[str, Any]) -> None:
    for key, val in values.items():
        if not hasattr(target, key):
            raise ValueError(f"Unknown configuration option: {key!r}")
        setattr(target, key, val)
