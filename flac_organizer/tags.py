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

# Characters in Latin-1 / CP1252 that are punctuation/symbols rather than normal European letters;
# their presence inside words alongside accented Latin chars is a strong mojibake signal.
_MOJIBAKE_LATIN_SYMBOLS = frozenset(
    "¤¦§¨©ª«¬®¯°±²³´µ¶·¸¹º»¼½¾¿×÷ƒ€‚„…†‡ˆ‰‹›•˜™"
)
_KNOWN_MOJIBAKE_SEQS = ("\ufffd", "ï¿½", "占쏙옙", "・ｽ")


def _has_hangul_syllable(text: str) -> bool:
    return any("\uac00" <= ch <= "\ud7a3" for ch in text)


def _has_kana_char(text: str) -> bool:
    return any("\u3040" <= ch <= "\u30ff" or "\u31f0" <= ch <= "\u31ff" for ch in text)


def _has_cjk_char(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _max_consecutive_high_latin(text: str) -> int:
    best = 0
    cur = 0
    for ch in text:
        code = ord(ch)
        if 0x80 <= code <= 0xFF or ch in _MOJIBAKE_LATIN_SYMBOLS:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def is_garbled_text(text: str | None) -> bool:
    """Detect broken tag encodings / mojibake with near-zero false positives on valid text.

    Catches:
    - Unicode replacement characters (U+FFFD), 'ï¿½', '占쏙옙'
    - C0 / C1 control characters (e.g. Shift-JIS / UTF-8 / CP949 decoded as Latin-1)
    - Lossy question-mark corruption ('???', '?? - ???')
    - UTF-8 bytes mis-decoded as Latin-1 / Windows-1252 / CP932 / CP949
    - CP949 (EUC-KR) or CP932 (Shift-JIS) bytes mis-decoded as Latin-1 / Windows-1252
    - Private Use Area / surrogate characters
    """
    if not text:
        return False
    s = text.strip()
    if not s:
        return False

    # 1. Explicit replacement characters / known mojibake markers
    for seq in _KNOWN_MOJIBAKE_SEQS:
        if seq in s:
            return True

    # 2. Control characters (C0 excluding \t\n\r, and C1 0x7F..0x9F) or surrogates / PUA
    for ch in s:
        code = ord(ch)
        if code in (0x09, 0x0A, 0x0D):
            continue
        if code < 0x20 or (0x7F <= code <= 0x9F) or (0xD800 <= code <= 0xDFFF) or (0xE000 <= code <= 0xF8FF):
            return True

    # 3. Lossy question-mark corruption (e.g. '???', '01 ???', '?? - ????')
    non_space = [ch for ch in s if not ch.isspace()]
    if "??" in s and non_space:
        q_count = sum(1 for ch in non_space if ch == "?")
        non_q_letters = sum(1 for ch in non_space if ch.isalnum())
        if q_count >= 2 and (q_count / len(non_space) >= 0.5 or non_q_letters == 0):
            return True

    # 4. Latin-1 / CP1252 mojibake of UTF-8, CP949 (Korean), or CP932 (Japanese)
    has_non_ascii = any(ord(ch) >= 0x80 for ch in s)
    if has_non_ascii and not _has_hangul_syllable(s) and not _has_kana_char(s) and not _has_cjk_char(s):
        has_symbol_marker = any(ch in _MOJIBAKE_LATIN_SYMBOLS for ch in s)
        consec_high = _max_consecutive_high_latin(s)

        for src_enc in ("latin-1", "cp1252"):
            try:
                raw = s.encode(src_enc)
            except UnicodeEncodeError:
                continue

            high_bytes = sum(1 for b in raw if b >= 0x80)
            if high_bytes < 2:
                continue

            # 4a. Strict UTF-8 round-trip (very high precision: valid European Latin-1 fails UTF-8 decode)
            try:
                decoded_utf8 = raw.decode("utf-8")
                if decoded_utf8 != s and any(ord(c) >= 0x80 for c in decoded_utf8):
                    return True
            except UnicodeDecodeError:
                pass

            # 4b. CP949 / CP932 round-trip when suspicious mojibake indicators are present
            if has_symbol_marker or consec_high >= 2:
                try:
                    decoded_kr = raw.decode("cp949")
                    if _has_hangul_syllable(decoded_kr) and (
                        has_symbol_marker or high_bytes / len(raw) >= 0.45 or consec_high >= 3
                    ):
                        # Confirm decoded Hangul syllables are normal modern Hangul without weird symbols
                        hangul_chars = sum(1 for c in decoded_kr if "\uac00" <= c <= "\ud7a3")
                        if hangul_chars >= 2 or (has_symbol_marker and hangul_chars >= 1):
                            return True
                except UnicodeDecodeError:
                    pass

                try:
                    decoded_jp = raw.decode("cp932")
                    if (_has_kana_char(decoded_jp) or _has_cjk_char(decoded_jp)) and (
                        has_symbol_marker or consec_high >= 3
                    ):
                        jp_chars = sum(
                            1 for c in decoded_jp if _has_kana_char(c) or _has_cjk_char(c)
                        )
                        if jp_chars >= 2 or (has_symbol_marker and jp_chars >= 1):
                            return True
                except UnicodeDecodeError:
                    pass

    # 5. Cross-CJK mojibake: UTF-8 bytes mis-decoded as CP932 (Shift-JIS) or CP949 (EUC-KR)
    if _has_hangul_syllable(s) or _has_kana_char(s) or _has_cjk_char(s):
        for wrong_enc in ("cp932", "cp949"):
            try:
                raw = s.encode(wrong_enc)
            except UnicodeEncodeError:
                continue
            if not any(b >= 0x80 for b in raw):
                continue
            try:
                decoded_utf8 = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if decoded_utf8 != s and len(decoded_utf8) < len(s) and any(
                ord(c) >= 0x80 for c in decoded_utf8
            ):
                return True

    return False


def find_garbled_tags(
    tags: dict[str, list[str]],
    keys: tuple[str, ...] = ("TITLE", "ALBUM", "ARTIST", "ALBUMARTIST"),
) -> list[str]:
    """Return sorted list of tag keys whose values contain broken encoding / mojibake."""
    upper = {k.upper(): v for k, v in tags.items()}
    garbled: list[str] = []
    for key in keys:
        vals = upper.get(key)
        if vals and any(is_garbled_text(str(v)) for v in vals):
            garbled.append(key)
    return garbled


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


_RELEASE_TYPE_WORDS = (
    r"(?:"
    r"(?:\d+(?:st|nd|rd|th)\s+)?"
    r"(?:(?:digital|maxi|cd|promo|double|lead|pre-?release)\s+)?single|"
    r"(?:\d+(?:st|nd|rd|th)\s+)?(?:mini\s*album|ep)|"
    r"(?:\d+(?:st|nd|rd|th)\s+)?"
    r"(?:(?:full|studio|regular|repackage|special|best|live|compilation|debut|digital)\s+)?album|"
    r"compilation|"
    r"(?:디지털\s*)?싱글|"
    r"미니\s*앨범|"
    r"(?:정규|스페셜|리패키지|베스트|라이브|컴필레이션)\s*앨범|"
    r"앨범"
    r")"
)
_ALBUM_DASH_RELEASE_TYPE_RE = re.compile(
    rf"\s*[-–—]\s*{_RELEASE_TYPE_WORDS}\s*$",
    re.IGNORECASE,
)
_ALBUM_BRACKET_RELEASE_TYPE_RE = re.compile(
    rf"\s*[\[(]\s*{_RELEASE_TYPE_WORDS}\s*[\])]\s*$",
    re.IGNORECASE,
)


def strip_album_release_type(album: str) -> str:
    """Remove trailing release-type suffixes such as ' - Single', ' - Album', ' - EP', '(Single)', ' - 싱글'.

    Only strips suffixes preceded by a dash separator (' - ', ' – ', ' — ') or enclosed in
    trailing parentheses/brackets ('(...)', '[...]'), and never empties an album title.
    """
    text = album.strip()
    if not text:
        return text

    for _ in range(3):
        updated = _ALBUM_DASH_RELEASE_TYPE_RE.sub("", text).strip()
        updated = _ALBUM_BRACKET_RELEASE_TYPE_RE.sub("", updated).strip()
        if not updated or updated == text:
            break
        text = updated
    return text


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

    # Strip trailing release-type labels from ALBUM (e.g. ' - Single', ' - Album', ' - EP', '(Single)')
    if cfg.strip_album_release_type and "ALBUM" in after:
        stripped = [strip_album_release_type(v) for v in after["ALBUM"]]
        stripped = [v for v in stripped if v]
        if stripped:
            after["ALBUM"] = stripped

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
