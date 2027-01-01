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

# Synology DSM / NAS system directories excluded automatically during scanning & pruning
DEFAULT_IGNORE_DIRS: tuple[str, ...] = (
    "#recycle",
    "@eaDir",
    "#snapshot",
    "@tmp",
    "@SynoResource",
    ".Trash-1000",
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
    # Set ALBUMARTIST to this value when a folder has multiple artists
    various_artists_name: str = "Various Artist"
    # Remove empty tag values
    remove_empty_tags: bool = True
    # Convert legacy TOTALTRACKS/TOTALDISCS into TRACKTOTAL/DISCTOTAL
    migrate_legacy_totals: bool = True
    # Strip trailing release-type suffixes from ALBUM (e.g. ' - Single', ' - Album', ' - EP', '(Single)')
    strip_album_release_type: bool = True
    # Only keep whitelisted tags if True (default False = non-destructive)
    prune_unknown_tags: bool = False
    allowed_tags: list[str] = field(default_factory=lambda: list(DEFAULT_KEEP_TAGS))


@dataclass
class NamingConfig:
    """Rules for folder structure and filename formatting."""

    # Target structure: Artist / [YYYY.mm.dd] Album [Quality] / 01. Title.<ext>
    # Multi-disc tracks: 101. Title.<ext>, 201. Title.<ext>
    date_separator: str = "."
    # Put disc prefix in multi-disc track filenames (101. Title.flac) and flatten into album folder.
    # If False, omit disc prefix (01. Title.flac) and place tracks in DISC1/, DISC2/ subfolders.
    disc_prefix_in_filename: bool = True
    always_disc_prefix: bool = False
    # Append format/quality badge to album folder (e.g. [24Bit-96kHz], [16Bit-44.1kHz] [ALAC], [320K], [DSD64], (v))
    append_quality_suffix: bool = True
    # If True, fall back to "Unknown Artist" / "Unknown Album" instead of ReplayGain-only fallback
    allow_unknown_metadata: bool = False
    # Replacement strategy for illegal path chars: "fullwidth" or "underscore"
    sanitize_style: str = "fullwidth"
    max_component_bytes: int = 240


@dataclass
class LookupConfig:
    """Online metadata lookup (iTunes / Discogs / MusicBrainz) and Japanese artist naming rules."""

    # Enable online lookup when core tags are missing (and Japanese artist resolution)
    enabled: bool = True
    # Search iTunes -> Discogs -> MusicBrainz even when tags are already complete (default: True)
    force_update: bool = True
    # Ordered list of metadata providers: "itunes", "discogs", "musicbrainz"
    providers: list[str] = field(default_factory=lambda: ["itunes", "discogs", "musicbrainz"])
    # Storefronts queried for iTunes Search API (JP first for Japanese original script, KR for Korean releases)
    itunes_countries: list[str] = field(default_factory=lambda: ["JP", "KR"])
    # Prefer native Japanese script (Kanji/Kana) over English/romanized titles for JP releases.
    # If an earlier provider returns only non-JP script, continue checking remaining providers
    # through MusicBrainz before committing the final tags.
    prefer_japanese_script: bool = True
    # For Japanese artists: set ALBUMARTIST to Kanji/Japanese native name, ARTIST to English
    normalize_japanese_artist: bool = True
    # Optional Discogs Personal Access Token (falls back to DISCOGS_TOKEN env var)
    discogs_token: str | None = None
    user_agent: str = "flac-organizer/1.14.0 (https://github.com/woochanglim/flac-organizer)"
    timeout_seconds: float = 10.0
    rate_limit_seconds: float = 1.1
    max_retries: int = 2
    min_match_score: float = 0.65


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
    # If True, apply ReplayGain only when metadata cannot be resolved from tags or online lookup
    fallback_on_missing_tags: bool = True


@dataclass
class OrganizerConfig:
    """Top-level configuration for flac-organizer."""

    mode: str = "copy"  # "copy" | "move"
    dry_run: bool = False
    prune_empty_dirs: bool = False
    include_sidecars: bool = True
    ignore_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_DIRS))
    # Subdirectory under output_dir for ReplayGain-only untagged files in copy mode
    untagged_subdir: str = "_untagged"
    log_file: str | None = None
    tags: TagConfig = field(default_factory=TagConfig)
    naming: NamingConfig = field(default_factory=NamingConfig)
    lookup: LookupConfig = field(default_factory=LookupConfig)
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
        if "ignore_dirs" in general:
            cfg.ignore_dirs = [str(x) for x in general["ignore_dirs"]]
        if "untagged_subdir" in general:
            cfg.untagged_subdir = str(general["untagged_subdir"])
        if "log_file" in general:
            cfg.log_file = str(general["log_file"]) if general["log_file"] else None

        _apply_section(cfg.tags, raw.get("tags", {}))
        _apply_section(cfg.naming, raw.get("naming", {}))
        _apply_section(cfg.lookup, raw.get("lookup", {}))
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
        for p in self.lookup.providers:
            if p not in ("itunes", "discogs", "musicbrainz"):
                raise ValueError(
                    f"Invalid lookup.providers entry: {p!r} (expected 'itunes', 'discogs', or 'musicbrainz')"
                )
        if not (0.0 <= self.lookup.min_match_score <= 1.0):
            raise ValueError("lookup.min_match_score must be between 0.0 and 1.0")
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
