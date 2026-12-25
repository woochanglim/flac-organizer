"""Path sanitization and folder/filename formatting for multi-format audio libraries.

Target format:
    Artist / [YYYY.mm.dd] Album [Quality] / 01. Title.<ext>
    (Multi-disc: 101. Title.<ext>, 201. Title.<ext>)
    (SACD ISO: Artist / [YYYY.mm.dd] Album [DSD64] / Album.iso)
"""

from __future__ import annotations

from pathlib import Path
import re
import unicodedata

from .config import NamingConfig
from .tags import ParsedDate, extract_first, parse_date, parse_index_and_total


# Characters forbidden on Windows/SMB/exFAT/NTFS or POSIX filesystems
_FULLWIDTH_MAP = str.maketrans(
    {
        "/": "／",
        "\\": "＼",
        ":": "：",
        "*": "＊",
        "?": "？",
        '"': "＂",
        "<": "＜",
        ">": "＞",
        "|": "｜",
    }
)
_UNDERSCORE_MAP = str.maketrans(
    {
        "/": "_",
        "\\": "_",
        ":": "_",
        "*": "_",
        "?": "_",
        '"': "_",
        "<": "_",
        ">": "_",
        "|": "_",
    }
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_component(name: str, cfg: NamingConfig, suffix: str = "") -> str:
    """Sanitize a single path component for Linux + NAS/SMB/Windows safety."""
    text = unicodedata.normalize("NFC", name)
    text = _CONTROL_RE.sub("", text)
    if cfg.sanitize_style == "fullwidth":
        text = text.translate(_FULLWIDTH_MAP)
    else:
        text = text.translate(_UNDERSCORE_MAP)

    # Collapse whitespace and strip leading/trailing spaces & trailing dots (SMB safety)
    text = " ".join(text.split()).strip(" ")
    if not suffix:
        text = text.rstrip(". ")
    else:
        text = text.rstrip(" ")

    if not text or text in (".", ".."):
        text = "_"

    if text.upper() in _WINDOWS_RESERVED:
        text = f"{text}_"

    # Enforce UTF-8 byte length limit so ext4/btrfs/SMB never reject long titles
    max_bytes = cfg.max_component_bytes - len(suffix.encode("utf-8"))
    if max_bytes < 16:
        max_bytes = 16
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        trimmed = text
        while len(trimmed.encode("utf-8")) > max_bytes:
            trimmed = trimmed[:-1]
        text = trimmed.rstrip(". ") or "_"

    return f"{text}{suffix}"


def format_album_folder(
    album: str,
    date: ParsedDate | None,
    cfg: NamingConfig,
    quality_suffix: str = "",
) -> str:
    """Format `[YYYY.mm.dd] Album [Quality]` (or `[YYYY.mm]`, `[YYYY]`, `Album [Quality]`)."""
    if date is not None:
        date_str = date.format(cfg.date_separator)
        raw = f"[{date_str}] {album}"
    else:
        raw = album

    if cfg.append_quality_suffix and quality_suffix:
        q = quality_suffix.strip()
        if q and not raw.lower().endswith(q.lower()):
            raw = f"{raw} {q}"

    return sanitize_component(raw, cfg)


def format_track_prefix(
    track_num: int,
    disc_num: int | None,
    is_multi_disc: bool,
    max_track_num: int = 99,
) -> str:
    """Format track number prefix: '01.' for single-disc, '101.' / '201.' for multi-disc."""
    track_width = 3 if max_track_num >= 100 else 2
    track_str = str(track_num).zfill(track_width)
    if is_multi_disc:
        effective_disc = disc_num if (disc_num is not None and disc_num > 0) else 1
        return f"{effective_disc}{track_str}."
    return f"{track_str}."


def format_track_filename(
    track_num: int,
    title: str,
    disc_num: int | None,
    is_multi_disc: bool,
    cfg: NamingConfig,
    max_track_num: int = 99,
    ext: str = ".flac",
) -> str:
    """Format `01. Title.<ext>` or `101. Title.<ext>`."""
    prefix = format_track_prefix(track_num, disc_num, is_multi_disc, max_track_num)
    base = f"{prefix} {title}"
    return sanitize_component(base, cfg, suffix=ext)


def format_disc_image_filename(
    album: str,
    disc_num: int | None,
    is_multi_disc: bool,
    cfg: NamingConfig,
    ext: str = ".iso",
    in_disc_subdir: bool = False,
) -> str:
    """Format SACD ISO filename: `Album.iso` (or `Album (Disc 1).iso` when flat multi-disc)."""
    if is_multi_disc and not in_disc_subdir and disc_num is not None and disc_num > 0:
        base = f"{album} (Disc {disc_num})"
    else:
        base = album
    return sanitize_component(base, cfg, suffix=ext)


def extract_naming_fields(
    tags: dict[str, list[str]],
    cfg: NamingConfig,
) -> tuple[str | None, str | None, ParsedDate | None, int | None, int | None, int | None, str | None]:
    """Extract (artist, album, date, track_num, disc_num, disc_total, title) from normalized tags."""
    artist = extract_first(tags, "ALBUMARTIST", "ARTIST")
    album = extract_first(tags, "ALBUM")
    title = extract_first(tags, "TITLE")
    date = parse_date(extract_first(tags, "DATE", "ORIGINALDATE", "YEAR"))
    track_num, _ = parse_index_and_total(extract_first(tags, "TRACKNUMBER"))
    disc_num, disc_total_inline = parse_index_and_total(extract_first(tags, "DISCNUMBER"))
    disc_total_tag, _ = parse_index_and_total(extract_first(tags, "DISCTOTAL", "TOTALDISCS"))
    disc_total = disc_total_tag or disc_total_inline

    if cfg.allow_unknown_metadata:
        artist = artist or "Unknown Artist"
        album = album or "Unknown Album"
        title = title or "Unknown Title"

    return artist, album, date, track_num, disc_num, disc_total, title


def build_relative_target(
    artist: str,
    album: str,
    date: ParsedDate | None,
    track_num: int | None,
    title: str | None,
    disc_num: int | None,
    is_multi_disc: bool,
    cfg: NamingConfig,
    max_track_num: int = 99,
    ext: str = ".flac",
    quality_suffix: str = "",
    is_disc_image: bool = False,
    use_disc_prefix: bool | None = None,
    use_disc_subdir: bool = False,
    folder_disc_num: int | None = None,
) -> Path:
    """Build relative target path:
    - Single-disc or flattened multi-disc (%disc%%track%. %title%):
      Artist/[YYYY.mm.dd] Album [Quality]/01. Title.<ext> (or 101. Title.<ext>)
    - Multi-disc without disc info in filename (or multi-disc .iso):
      Artist/[YYYY.mm.dd] Album [Quality]/DISC1/01. Title.<ext> (quality only on parent album folder)
    """
    artist_dir = sanitize_component(artist, cfg)
    album_dir = format_album_folder(album, date, cfg, quality_suffix=quality_suffix)
    prefix_flag = is_multi_disc if use_disc_prefix is None else use_disc_prefix
    effective_disc = (
        disc_num
        if (disc_num is not None and disc_num > 0)
        else (folder_disc_num if (folder_disc_num is not None and folder_disc_num > 0) else 1)
    )

    if is_disc_image:
        filename = format_disc_image_filename(
            album=album,
            disc_num=effective_disc,
            is_multi_disc=is_multi_disc,
            cfg=cfg,
            ext=ext,
            in_disc_subdir=use_disc_subdir,
        )
    else:
        assert track_num is not None and title is not None
        filename = format_track_filename(
            track_num=track_num,
            title=title,
            disc_num=effective_disc,
            is_multi_disc=prefix_flag,
            cfg=cfg,
            max_track_num=max_track_num,
            ext=ext,
        )

    if use_disc_subdir:
        return Path(artist_dir) / album_dir / f"DISC{effective_disc}" / filename

    return Path(artist_dir) / album_dir / filename
