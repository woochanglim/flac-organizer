"""Vorbis Comment (FLAC tag) parsing and normalization."""

from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from .config import TagConfig


_DATE_YMD_RE = re.compile(
    r"^\s*(\d{4})\s*[-./년年]\s*(\d{1,2})\s*[-./월月]\s*(\d{1,2})(?:\s*[일日]|\b|T.*)"
)
_DATE_YM_RE = re.compile(r"^\s*(\d{4})\s*[-./년年]\s*(\d{1,2})(?:\s*[월月]|\b)")
_DATE_COMPACT_YMD_RE = re.compile(r"^\s*(\d{4})(\d{2})(\d{2})\s*$")
_DATE_COMPACT_YM_RE = re.compile(r"^\s*(\d{4})(\d{2})\s*$")
_DATE_Y_RE = re.compile(r"^\s*(\d{4})\b")
_FRACTION_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")
_INT_RE = re.compile(r"^\s*(\d+)\s*$")


@dataclass(frozen=True)
class ParsedDate:
    """Normalized calendar date with optional month and day precision."""

    year: int
    month: int | None = None
    day: int | None = None

    def format(self, sep: str = "-") -> str:
        if self.month is not None and self.day is not None:
            return f"{self.year:04d}{sep}{self.month:02d}{sep}{self.day:02d}"
        if self.month is not None:
            return f"{self.year:04d}{sep}{self.month:02d}"
        return f"{self.year:04d}"


@dataclass(frozen=True)
class TagDiff:
    """Single tag change entry for dry-run and reporting."""

    key: str
    before: list[str]
    after: list[str]


def parse_date(raw: str | None) -> ParsedDate | None:
    """Parse common FLAC DATE/YEAR formats into a ParsedDate."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None

    m = _DATE_YMD_RE.match(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return ParsedDate(y, mo, d)

    m = _DATE_COMPACT_YMD_RE.match(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return ParsedDate(y, mo, d)

    m = _DATE_YM_RE.match(text)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return ParsedDate(y, mo)

    m = _DATE_COMPACT_YM_RE.match(text)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return ParsedDate(y, mo)

    m = _DATE_Y_RE.match(text)
    if m:
        return ParsedDate(int(m.group(1)))

    return None


def parse_index_and_total(raw: str | None) -> tuple[int | None, int | None]:
    """Parse '01/12' -> (1, 12) or '03' -> (3, None)."""
    if not raw:
        return None, None
    m = _FRACTION_RE.match(raw)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _INT_RE.match(raw)
    if m:
        return int(m.group(1)), None
    return None, None


def clean_string(value: str, cfg: TagConfig) -> str:
    """Apply Unicode NFC normalization and whitespace cleanup to a tag value."""
    out = value
    if cfg.normalize_unicode_nfc:
        out = unicodedata.normalize("NFC", out)
    if cfg.strip_whitespace:
        # Preserve multi-line lyrics while trimming trailing spaces on single-line values
        if "\n" not in out and "\r" not in out:
            out = " ".join(out.split())
        else:
            out = out.strip()
    return out


def format_number(value: int, pad_width: int) -> str:
    if pad_width > 0:
        return str(value).zfill(pad_width)
    return str(value)


def extract_first(tags: dict[str, list[str]], *keys: str) -> str | None:
    """Return the first non-empty string value among candidate tag keys."""
    for key in keys:
        vals = tags.get(key)
        if vals:
            for v in vals:
                if v and v.strip():
                    return v.strip()
    return None


def normalize_tags(
    raw_tags: dict[str, list[str]],
    cfg: TagConfig,
    inferred_albumartist: str | None = None,
) -> tuple[dict[str, list[str]], list[TagDiff]]:
    """Return normalized upper-cased Vorbis Comment dict and list of changes."""
    # Canonicalize input keys to UPPERCASE while preserving value order
    before: dict[str, list[str]] = {}
    for k, vals in raw_tags.items():
        uk = k.upper()
        before.setdefault(uk, []).extend(list(vals))

    after: dict[str, list[str]] = {}
    for uk, vals in before.items():
        cleaned = [clean_string(v, cfg) for v in vals]
        if cfg.remove_empty_tags:
            cleaned = [v for v in cleaned if v != ""]
        if cleaned:
            after[uk] = cleaned

    # Migrate legacy YEAR -> DATE if DATE is absent
    if "DATE" not in after and "YEAR" in after:
        after["DATE"] = list(after["YEAR"])
    if cfg.normalize_date and "YEAR" in after and "DATE" in after:
        # Avoid conflicting duplicate YEAR tag when DATE is populated
        del after["YEAR"]

    # Normalize DATE / ORIGINALDATE
    if cfg.normalize_date:
        date_sep = "-" if cfg.date_tag_style == "iso" else "."
        for dkey in ("DATE", "ORIGINALDATE"):
            if dkey in after:
                parsed = parse_date(after[dkey][0])
                if parsed is not None:
                    after[dkey] = [parsed.format(date_sep)]

    # Normalize TRACKNUMBER & TRACKTOTAL (and legacy TOTALTRACKS)
    track_val, track_total_from_num = parse_index_and_total(
        extract_first(after, "TRACKNUMBER")
    )
    track_total_existing, _ = parse_index_and_total(
        extract_first(after, "TRACKTOTAL", "TOTALTRACKS")
    )
    track_total = track_total_existing or track_total_from_num

    if track_val is not None:
        after["TRACKNUMBER"] = [format_number(track_val, cfg.tracknumber_pad_width)]
    if track_total is not None:
        after["TRACKTOTAL"] = [format_number(track_total, cfg.tracknumber_pad_width)]
    if cfg.migrate_legacy_totals and "TOTALTRACKS" in after:
        del after["TOTALTRACKS"]

    # Normalize DISCNUMBER & DISCTOTAL (and legacy TOTALDISCS)
    disc_val, disc_total_from_num = parse_index_and_total(
        extract_first(after, "DISCNUMBER")
    )
    disc_total_existing, _ = parse_index_and_total(
        extract_first(after, "DISCTOTAL", "TOTALDISCS")
    )
    disc_total = disc_total_existing or disc_total_from_num

    if disc_val is not None:
        after["DISCNUMBER"] = [format_number(disc_val, cfg.discnumber_pad_width)]
    if disc_total is not None:
        after["DISCTOTAL"] = [format_number(disc_total, cfg.discnumber_pad_width)]
    if cfg.migrate_legacy_totals and "TOTALDISCS" in after:
        del after["TOTALDISCS"]

    # Fill missing ALBUMARTIST if requested
    if cfg.fill_missing_albumartist and "ALBUMARTIST" not in after:
        candidate = inferred_albumartist or extract_first(after, "ARTIST")
        if candidate:
            after["ALBUMARTIST"] = [clean_string(candidate, cfg)]

    # Optional whitelist pruning
    if cfg.prune_unknown_tags:
        allowed = {t.upper() for t in cfg.allowed_tags}
        after = {k: v for k, v in after.items() if k in allowed}

    diffs: list[TagDiff] = []
    all_keys = sorted(set(before.keys()) | set(after.keys()))
    for k in all_keys:
        b_vals = before.get(k, [])
        a_vals = after.get(k, [])
        if b_vals != a_vals:
            diffs.append(TagDiff(key=k, before=b_vals, after=a_vals))

    return after, diffs
