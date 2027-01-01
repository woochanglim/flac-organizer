"""Online metadata lookup (MusicBrainz / Discogs) and Japanese artist naming rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
import json
import logging
import os
from pathlib import Path
import re
import time
import unicodedata
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from .config import LookupConfig
from .tags import (
    extract_first,
    is_garbled_text,
    parse_date,
    parse_index_and_total,
    strip_album_release_type,
)


logger = logging.getLogger("flac_organizer.lookup")

HttpGetJsonFn = Callable[[str, dict[str, str], float], dict[str, Any]]

# Noise tokens & quality/codec badges commonly appended to album folders / filenames
_NOISE_BRACKET_RE = re.compile(
    r"\s*[\[(]\s*(?:FLAC|ALAC|WAV|MP3|AAC|OGG|OPUS|WEB|CD|SACD|Hi-?Res|Lossless|v|"
    r"\d+\s*Bit\s*[-_/]\s*\d+(?:\.\d+)?\s*kHz|"
    r"24\s*bit[^)\]]*|16\s*bit[^)\]]*|"
    r"44\.1\s*kHz|48\s*kHz|88\.2\s*kHz|96\s*kHz|176\.4\s*kHz|192\s*kHz|"
    r"DSD\s*\d+|"
    r"\d{2,3}\s*k(?:bps)?)\s*[\])]",
    re.IGNORECASE,
)
_DISC_DIR_RE = re.compile(r"^(?:cd|disc|disk)\s*0*(\d+)\b", re.IGNORECASE)
_LEADING_DATE_BRACKET_RE = re.compile(
    r"^\s*[\[(]\s*(\d{4}(?:[-./]\d{1,2}(?:[-./]\d{1,2})?)?)\s*[\])]\s*(.+)$"
)
_TRAILING_YEAR_BRACKET_RE = re.compile(
    r"^(.+?)\s*[\[(]\s*(\d{4}(?:[-./]\d{1,2}(?:[-./]\d{1,2})?)?)\s*[\])]\s*$"
)
_LEADING_YEAR_DASH_RE = re.compile(
    r"^\s*(\d{4}(?:[-./]\d{1,2}(?:[-./]\d{1,2})?)?)\s*[-–—]\s*(.+)$"
)

# Filename track prefix patterns
_FN_DISC_DASH_TRACK_RE = re.compile(
    r"^\s*(?:[dD](?:isc|isk)?\s*|[cC][dD]\s*)?(\d{1,2})\s*[-_.]\s*(\d{1,3})\s*(?:[.\-_)\s]+)(.+)$"
)
_FN_3DIGIT_DISC_TRACK_RE = re.compile(r"^\s*([1-9])(\d{2})\s*[.\-_)]\s*(.+)$")
_FN_BRACKET_TRACK_RE = re.compile(r"^\s*[\[(]\s*(\d{1,3})\s*[\])]\s*[-._\s]*(.+)$")
_FN_WORD_TRACK_RE = re.compile(r"^\s*(?:track|트랙|トラック)\s*0*(\d{1,3})\s*(?:[.\-_)\s]+)(.+)$", re.IGNORECASE)
_FN_TRACK_PREFIX_RE = re.compile(r"^\s*(\d{1,3})\s*(?:\.\s*|\s*-\s*|\)\s*|_\s*|\s+)(.+)$")
_FN_ARTIST_TRACK_TITLE_RE = re.compile(r"^(.+?)\s+-\s+(\d{1,3})\s*(?:\.\s*|\s*-\s*|\s+)(.+)$")
_FN_PLACEHOLDER_TITLE_RE = re.compile(
    r"^(?:(?:audio\s*)?track|트랙|トラック)?\s*0*\d{1,3}$",
    re.IGNORECASE,
)
_DISCOGS_POS_RE = re.compile(r"^(?:(?:CD|DISC|DISK)?\s*(\d+)\s*[-.]\s*)?0*(\d+)$", re.IGNORECASE)

# Generic directory names that should NOT be treated as an artist name when parsing parent folders
_GENERIC_BUCKET_DIRS = frozenset(
    {
        "various artist",
        "various artists",
        "va",
        "v.a",
        "v.a.",
        "compilation",
        "compilations",
        "ost",
        "soundtrack",
        "soundtracks",
        "flac",
        "alac",
        "mp3",
        "aac",
        "ogg",
        "dsd",
        "sacd",
        "hi-res",
        "hires",
        "lossless",
        "music",
        "audio",
        "album",
        "albums",
        "inbox",
        "download",
        "downloads",
        "new",
        "temp",
        "tmp",
        "untagged",
        "_untagged",
        "test",
        "test_in",
        "jpop",
        "j-pop",
        "kpop",
        "k-pop",
        "pop",
        "rock",
        "jazz",
        "classical",
        "anime",
        "etc",
        "misc",
        "new folder",
        "새 폴더",
        "가요",
        "국내",
        "국내가요",
        "한국",
        "한국가요",
        "한국음악",
        "한국노래",
        "발라드",
        "힙합",
        "알앤비",
        "인디",
        "트로트",
        "팝",
        "팝송",
        "제이팝",
        "케이팝",
        "일본",
        "일본음악",
        "클래식",
        "재즈",
        "사운드트랙",
        "신곡",
        "최신곡",
        "최신가요",
        "음악",
        "음원",
        "다운로드",
        "정리전",
        "임시",
        "테스트",
    }
)


def has_kana(text: str) -> bool:
    """Return True if text contains Japanese Hiragana or Katakana."""
    return any("\u3040" <= ch <= "\u30ff" or "\u31f0" <= ch <= "\u31ff" for ch in text)


def has_kanji(text: str) -> bool:
    """Return True if text contains CJK Unified Ideographs (Kanji)."""
    return any("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" for ch in text)


def has_hangul(text: str) -> bool:
    """Return True if text contains Korean Hangul."""
    return any(
        "\uac00" <= ch <= "\ud7af" or "\u1100" <= ch <= "\u11ff" or "\u3130" <= ch <= "\u318f"
        for ch in text
    )


def has_japanese_script(text: str) -> bool:
    """Return True if text appears to use Japanese script (Kana, or Kanji without Hangul)."""
    return has_kana(text) or (has_kanji(text) and not has_hangul(text))


def is_latin_only(text: str) -> bool:
    """Return True if text contains ASCII letters and no CJK/Kana/Hangul characters."""
    if not any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in text):
        return False
    return not (has_kana(text) or has_kanji(text) or has_hangul(text))


def has_non_latin_script(text: str) -> bool:
    """Return True if text contains native non-Latin letters (Japanese, Korean, CJK, Cyrillic, etc.)."""
    if has_japanese_script(text) or has_hangul(text):
        return True
    for ch in text:
        if unicodedata.category(ch).startswith("L") and "LATIN" not in unicodedata.name(ch, ""):
            return True
    return False


def _flip_sort_name(sort_name: str) -> str | None:
    """Convert MusicBrainz 'Yonezu, Kenshi' -> 'Kenshi Yonezu' when safe."""
    cleaned = sort_name.strip()
    if not cleaned or not is_latin_only(cleaned):
        return None
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",", 1)]
        if len(parts) == 2 and parts[0] and parts[1]:
            return f"{parts[1]} {parts[0]}"
    return cleaned


def _norm_compare(text: str) -> str:
    s = unicodedata.normalize("NFKC", text).lower()
    s = re.sub(r"[\W_]+", " ", s)
    return " ".join(s.split())


def _similarity(a: str, b: str) -> float:
    na, nb = _norm_compare(a), _norm_compare(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _strip_noise(text: str) -> str:
    cleaned = unicodedata.normalize("NFC", text)
    cleaned = _NOISE_BRACKET_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip(" -_")


@dataclass
class TrackHints:
    """Best-effort metadata clues extracted from path/filename and any partial tags."""

    source: Path
    artist: str | None = None
    albumartist: str | None = None
    album: str | None = None
    title: str | None = None
    date: str | None = None
    track_num: int | None = None
    disc_num: int | None = None
    # Ordered clean text segments split from the filename (artist/album/title in unknown order)
    filename_segments: list[str] = field(default_factory=list)
    # True when core lookup fields (artist/album/title) came from valid existing tags
    from_clean_tags: bool = False
    # Explicitly preserved folder/filename-derived hints and alternate names (e.g. folder KR vs tag EN)
    folder_artist: str | None = None
    folder_album: str | None = None
    folder_date: str | None = None
    fn_title: str | None = None
    alt_artists: list[str] = field(default_factory=list)
    alt_albums: list[str] = field(default_factory=list)
    alt_titles: list[str] = field(default_factory=list)

    def candidate_titles(self) -> list[str]:
        """Return deduplicated title candidates (primary + Hangul filename/alternate titles)."""
        out: list[str] = []
        seen: set[str] = set()
        candidates: list[str | None] = [self.title]
        if self.fn_title and (not self.from_clean_tags or has_hangul(self.fn_title)):
            candidates.append(self.fn_title)
        if not self.from_clean_tags:
            candidates.extend(self.filename_segments)
        else:
            candidates.extend(t for t in self.alt_titles if t != self.fn_title or has_hangul(t))
        for val in candidates:
            if not val:
                continue
            key = _norm_compare(val)
            if key and key not in seen:
                seen.add(key)
                out.append(val)
        return out

    def summary(self) -> str:
        parts = []
        if self.albumartist or self.artist:
            parts.append(f"artist={self.albumartist or self.artist!r}")
        if self.album:
            parts.append(f"album={self.album!r}")
        if self.disc_num is not None:
            parts.append(f"disc={self.disc_num}")
        if self.track_num is not None:
            parts.append(f"track={self.track_num}")
        if self.title:
            parts.append(f"title={self.title!r}")
        if self.date:
            parts.append(f"date={self.date!r}")
        if self.filename_segments and not self.from_clean_tags:
            parts.append(f"fn_parts={self.filename_segments!r}")
        return ", ".join(parts) if parts else "none"


@dataclass
class JapaneseArtistResolution:
    """Result of resolving a Japanese (or Korean) artist from MusicBrainz."""

    is_japanese: bool
    kanji_name: str | None = None
    english_name: str | None = None
    mbid: str | None = None
    status: str = "not_applicable"  # applied | already_compliant | not_applicable | unresolved
    detail: str = ""
    is_korean: bool = False
    korean_name: str | None = None


@dataclass
class TrackLookupResult:
    """Resolved metadata tags for a single track from an online provider."""

    provider: str  # "itunes" | "discogs" | "musicbrainz" | "not_found"
    tags: dict[str, list[str]] = field(default_factory=dict)
    score: float = 0.0
    release_id: str | None = None
    detail: str = ""
    jp_artist_status: str = "not_applicable"
    jp_artist_detail: str = ""
    album_track_count: int = 0


def track_count_proximity_score(album_track_count: int, expected_track_count: int) -> float:
    """Score [0.0..1.0] how closely a candidate album's total track count matches the folder track count.

    Strongly prefers exact track-count matches (1.0), gracefully scores deluxe/bonus editions
    slightly larger than the folder, and heavily penalizes 1-track singles or undersized EPs
    when matching multi-track album folders.
    """
    if expected_track_count <= 0 or album_track_count <= 0:
        return 0.5
    if album_track_count == expected_track_count:
        return 1.0
    if album_track_count > expected_track_count:
        diff = album_track_count - expected_track_count
        if diff <= 3:
            return max(0.15, 0.90 - 0.08 * diff)
        return max(0.05, 0.70 * (expected_track_count / album_track_count))
    # Album has fewer tracks than the folder (cannot contain all folder tracks)
    if album_track_count == 1 and expected_track_count >= 3:
        return 0.02
    ratio = album_track_count / expected_track_count
    return max(0.05, 0.75 * ratio - 0.12)


@dataclass
class FolderLookupState:
    """Whole-folder lookup state tracking the best cohesive album match across providers."""

    folder_script: str | None = None  # "kr" | "jp" | None
    best_provider: str | None = None
    best_matched: dict[Path, TrackLookupResult] = field(default_factory=dict)
    best_album_track_count: int = 0
    best_proximity: float = 0.0
    best_has_jp: bool = False
    best_has_kr: bool = False
    best_has_kr_album_or_artist: bool = False
    best_has_kana: bool = False
    best_has_native: bool = False
    best_avg_score: float = 0.0
    finalized: bool = False


def _clean_tag_hint(upper: dict[str, list[str]], *keys: str) -> str | None:
    """Return first non-empty, non-garbled tag value for lookup hinting."""
    val = extract_first(upper, *keys)
    if val and not is_garbled_text(val):
        return val
    return None


def _is_generic_folder_name(name: str | None) -> bool:
    if not name:
        return True
    cleaned = name.strip().lower()
    return not cleaned or cleaned in _GENERIC_BUCKET_DIRS


_INLINE_DATE_BRACKET_RE = re.compile(
    r"[\[(]\s*(\d{4}(?:[-./]\d{1,2}(?:[-./]\d{1,2})?)?)\s*[\])]"
)
_LEADING_BRACKET_TOKEN_RE = re.compile(r"^\s*[\[(]([^\[\]()]{1,60})[\])]\s*(.+)$")
_PURE_DISC_TRACK_RE = re.compile(
    r"^(?:(?:cd|disc|disk|d)\s*)?0*(\d{1,2})\s*[-_.]\s*0*(\d{1,3})$",
    re.IGNORECASE,
)
_PURE_TRACK_NUM_RE = re.compile(
    r"^(?:(?:track|트랙|トラック)\s*)?[\[(]?0*(\d{1,3})[\])]?\.?$",
    re.IGNORECASE,
)
_INLINE_TRACK_SPLIT_RE = re.compile(r"^(.+?)\s+(\d{1,2})\.\s*(.+)$")
_TRAILING_PAREN_RE = re.compile(r"^(.+?)\s*\(([^()]{1,50})\)\s*$")
_VERSION_PAREN_RE = re.compile(
    r"\b(?:feat\.?|ft\.?|live|remix|inst\.?|instrumental|ver\.?|version|acoustic|remaster(?:ed)?|"
    r"edit|mix|demo|original|single|ep|deluxe|radio|extended|bonus|ost|mr)\b",
    re.IGNORECASE,
)
_STRONG_SEG_SPLIT_RE = re.compile(r"\s+(?:[-–—|/])\s+")


def _strip_track_prefix_from_segment(seg: str) -> tuple[int | None, int | None, str]:
    """Extract optional leading disc/track number from a single filename segment."""
    s = seg.strip()
    if not s:
        return None, None, ""
    if (m := _PURE_DISC_TRACK_RE.match(s)):
        return int(m.group(1)), int(m.group(2)), ""
    if (m := _PURE_TRACK_NUM_RE.match(s)):
        val = int(m.group(1))
        if val <= 99:
            return None, val, ""
    if (m := _FN_DISC_DASH_TRACK_RE.match(s)):
        return int(m.group(1)), int(m.group(2)), m.group(3).strip()
    if (m := _FN_3DIGIT_DISC_TRACK_RE.match(s)):
        return int(m.group(1)), int(m.group(2)), m.group(3).strip()
    if (m := _FN_BRACKET_TRACK_RE.match(s)):
        return None, int(m.group(1)), m.group(2).strip()
    if (m := _FN_WORD_TRACK_RE.match(s)):
        return None, int(m.group(1)), m.group(2).strip()
    if (m := _FN_TRACK_PREFIX_RE.match(s)):
        return None, int(m.group(1)), m.group(2).strip()
    return None, None, s


def _split_tight_hyphen_segment(seg: str) -> list[str]:
    """Split tight hyphen-delimited fields (e.g. 'One More Time-Daft Punk' or '아이유-LILAC-01-라일락')
    while avoiding splits inside normal hyphenated words like 'J-Pop', 'Hi-Res', or 'Self-Control'.
    """
    if "-" not in seg or " - " in seg:
        return [seg]
    # Don't split a pure disc-track like 1-01
    if _PURE_DISC_TRACK_RE.match(seg.strip()):
        return [seg]
    parts = [p.strip() for p in seg.split("-") if p.strip()]
    if len(parts) < 2:
        return [seg]
    # Avoid breaking single-letter prefixes like 'J-Pop', 'K-Pop', '01. J-Pop Song', 'X-Ray'
    if any(
        (len(p) == 1 and p.isascii() and p.isalpha())
        or bool(re.search(r"(?:^|[\s._])[A-Za-z]$", p))
        for p in parts[:-1]
    ):
        return [seg]
    has_numeric_part = any(p.isdigit() for p in parts)
    has_multiword_part = any(" " in p for p in parts)
    has_cjk_boundary = any(has_hangul(p) or has_japanese_script(p) for p in parts)
    if len(parts) >= 3 or has_numeric_part or has_multiword_part or has_cjk_boundary:
        return parts
    return [seg]


def parse_filename_segments(
    raw_stem: str,
) -> tuple[list[str], int | None, int | None, str | None]:
    """Split a mixed filename stem into clean text segments + (disc_num, track_num, date).

    Handles mixed artist/album/track/title patterns such as:
    - 'Kenshi Yonezu - STRAY SHEEP - 01 - Campanella'
    - '[2020.08.05] 米津玄師 - STRAY SHEEP - 01. カムパネルラ [24Bit-96kHz]'
    - '아이유_LILAC_01_라일락' / 'Kenshi Yonezu_STRAY SHEEP_01_Campanella'
    - '[아이유] 01. 라일락'
    - '01.One More Time-Daft Punk'
    - '01. 라일락 - 아이유'
    - '아이유 - LILAC [2021] 01. 라일락'
    """
    work = _strip_noise(raw_stem)
    fn_date: str | None = None
    fn_disc: int | None = None
    fn_track: int | None = None

    # 1. Extract & remove any embedded [YYYY.MM.DD] / (YYYY) date brackets from the filename
    def _consume_date(match: re.Match[str]) -> str:
        nonlocal fn_date
        parsed = parse_date(match.group(1))
        if parsed and 1900 <= parsed.year <= 2100:
            if fn_date is None:
                fn_date = parsed.format("-")
            return " "
        return match.group(0)

    work = _INLINE_DATE_BRACKET_RE.sub(_consume_date, work)
    work = " ".join(work.split()).strip(" -_")

    # 2. Extract leading [Artist] or (Artist) bracket token (unless it is a track number like [01])
    leading_tokens: list[str] = []
    if (bm := _LEADING_BRACKET_TOKEN_RE.match(work)):
        tok = bm.group(1).strip()
        rest = bm.group(2).strip()
        if tok.isdigit():
            fn_track = int(tok)
            work = rest
        elif rest and not _is_generic_folder_name(tok):
            leading_tokens.append(tok)
            work = rest

    # 3. Split on underscores when '_' clearly separates fields (multiple '_' or '_01_' or spaces+underscores)
    if "_" in work:
        if " - " in work:
            # Replace standalone '_' inside hyphen-separated pieces only if no spaces exist
            if " " not in work:
                work = work.replace("_", " ")
        elif work.count("_") >= 2 or re.search(r"_\d{1,3}(?:_|$)", work) or " " in work:
            # Split into field chunks on '_'
            raw_chunks = [c.strip() for c in work.split("_") if c.strip()]
        else:
            # Single '_' with no spaces (e.g. '01_Campanella' or 'Kenshi_Yonezu'): convert to space
            work = work.replace("_", " ")
            raw_chunks = [work]
    else:
        raw_chunks = [work] if work else []

    if "raw_chunks" not in locals():
        raw_chunks = [work] if work else []

    # 4. Split each chunk on strong delimiters (' - ', ' | ', ' / ', etc.), then tight hyphens if needed
    split_chunks: list[str] = list(leading_tokens)
    for chunk in raw_chunks:
        for piece in _STRONG_SEG_SPLIT_RE.split(chunk):
            piece = piece.strip()
            if not piece:
                continue
            # Also split inline '<Album> 01. <Title>' pattern inside a segment
            if (im := _INLINE_TRACK_SPLIT_RE.match(piece)):
                left_s, num_s, right_s = im.group(1).strip(), im.group(2), im.group(3).strip()
                if left_s and right_s and not left_s.isdigit():
                    split_chunks.append(left_s)
                    split_chunks.append(f"{num_s}. {right_s}")
                    continue
            for sub in _split_tight_hyphen_segment(piece):
                if sub.strip():
                    split_chunks.append(sub.strip())

    # 5. Extract disc/track numbers from segments and retain clean text segments
    segments: list[str] = []
    for seg in split_chunks:
        d, t, rem = _strip_track_prefix_from_segment(seg)
        if d is not None and fn_disc is None:
            fn_disc = d
        if t is not None and fn_track is None:
            fn_track = t
        rem = rem.strip(" -_.")
        if not rem:
            continue
        if _FN_PLACEHOLDER_TITLE_RE.match(rem):
            if fn_track is None:
                digits = re.search(r"(\d{1,3})$", rem)
                if digits:
                    fn_track = int(digits.group(1))
            continue
        segments.append(rem)

    # 6. If only 1 segment remains and it has a trailing '(Artist)' parenthetical (not a version tag),
    #    add the stripped title and parenthetical text as extra split segments for fallback search.
    if len(segments) == 1:
        pm = _TRAILING_PAREN_RE.match(segments[0])
        if pm and not _VERSION_PAREN_RE.search(pm.group(2)):
            main_part = pm.group(1).strip()
            paren_part = pm.group(2).strip()
            if main_part and paren_part:
                segments = [main_part, paren_part]

    return segments, fn_disc, fn_track, fn_date


def _refine_folder_hints_from_filename_segments(hints_list: list[TrackHints]) -> None:
    """Use cross-track repetition across a folder to resolve ambiguous mixed-filename segment roles.

    Example: In a folder containing
      - '01. 라일락 - 아이유.flac' -> segments=['라일락', '아이유']
      - '02. Flu - 아이유.flac'   -> segments=['Flu', '아이유']
    Segment index 1 ('아이유') repeats across files while index 0 ('라일락', 'Flu') is unique per track,
    so we automatically identify '아이유' as artist and '라일락'/'Flu' as track titles.
    """
    seg_hints = [
        h for h in hints_list if not h.from_clean_tags and len(h.filename_segments) >= 2
    ]
    if len(seg_hints) < 2:
        return

    # Only apply positional consensus when tracks share the same segment count (e.g. all 2 or all 3)
    lengths = {len(h.filename_segments) for h in seg_hints}
    if len(lengths) != 1:
        return
    seg_len = next(iter(lengths))

    distinct_per_pos = [
        len({_norm_compare(h.filename_segments[pos]) for h in seg_hints})
        for pos in range(seg_len)
    ]

    if seg_len == 2:
        # Reversed 'Title - Artist' or 'Title - Album': pos 0 varies per track, pos 1 is identical across all tracks!
        if distinct_per_pos[0] >= 2 and distinct_per_pos[1] == 1:
            shared = seg_hints[0].filename_segments[1]
            for h in seg_hints:
                h.title = h.filename_segments[0]
                if not h.artist or _norm_compare(h.artist) == _norm_compare(h.filename_segments[0]):
                    h.artist = shared
                if not h.albumartist or _norm_compare(h.albumartist) == _norm_compare(h.filename_segments[0]):
                    h.albumartist = shared
    elif seg_len == 3:
        # Find the unique-per-track position (title) vs shared positions (artist & album)
        unique_positions = [p for p, cnt in enumerate(distinct_per_pos) if cnt >= 2]
        shared_positions = [p for p, cnt in enumerate(distinct_per_pos) if cnt == 1]
        if len(unique_positions) == 1 and len(shared_positions) == 2:
            t_pos = unique_positions[0]
            s0_pos, s1_pos = shared_positions[0], shared_positions[1]
            for h in seg_hints:
                h.title = h.filename_segments[t_pos]
                if not h.albumartist:
                    h.albumartist = h.filename_segments[s0_pos]
                if not h.artist:
                    h.artist = h.filename_segments[s0_pos]
                if not h.album:
                    h.album = h.filename_segments[s1_pos]


def extract_hints_from_path(
    src: Path,
    input_dir: Path,
    existing_tags: dict[str, list[str]],
    *,
    ignore_existing_tags: bool = False,
) -> TrackHints:
    """Extract artist/album/date/disc/track/title hints from clean tags, folder path, and split filename."""
    upper = {} if ignore_existing_tags else {k.upper(): v for k, v in existing_tags.items()}
    hints = TrackHints(source=src)

    # 1. Split filename stem into clean text segments + disc/track/date
    fn_segments, fn_disc, fn_track, fn_date = parse_filename_segments(src.stem)
    fn_artist: str | None = None
    fn_album: str | None = None
    fn_title: str | None = None

    if len(fn_segments) == 1:
        fn_title = fn_segments[0]
    elif len(fn_segments) == 2:
        fn_artist, fn_title = fn_segments[0], fn_segments[1]
    elif len(fn_segments) >= 3:
        fn_artist, fn_album, fn_title = fn_segments[0], fn_segments[1], " - ".join(fn_segments[2:])

    # 2. Parse relative folder hierarchy (excluding input_dir itself)
    try:
        rel_parts = list(src.relative_to(input_dir).parts[:-1])
    except ValueError:
        rel_parts = [src.parent.name] if src.parent.name else []

    folder_disc: int | None = None
    if rel_parts:
        dm = _DISC_DIR_RE.match(rel_parts[-1].strip())
        if dm:
            folder_disc = int(dm.group(1))
            rel_parts = rel_parts[:-1]

    folder_artist: str | None = None
    folder_album: str | None = None
    folder_date: str | None = None

    if rel_parts:
        raw_leaf = rel_parts[-1]
        if "_" in raw_leaf and " " not in raw_leaf:
            raw_leaf = raw_leaf.replace("_", " ")
        album_raw = _strip_noise(raw_leaf)

        # Extract date attached anywhere in album folder name:
        #   [2008.06.12] Artist - Album | Artist - [2008.06.12] Album | Artist - Album (2008)
        #   2008.06.12 - Artist - Album | 2008.06.12 Artist - Album
        dm1 = _LEADING_DATE_BRACKET_RE.match(album_raw)
        dm2 = _TRAILING_YEAR_BRACKET_RE.match(album_raw)
        dm3 = _LEADING_YEAR_DASH_RE.match(album_raw)
        dm4 = re.match(r"^\s*(\d{4}[-.]\d{1,2}(?:[-.]\d{1,2})?)\s+(.+)$", album_raw)
        if dm1 and (pd1 := parse_date(dm1.group(1))):
            folder_date = pd1.format("-")
            album_raw = dm1.group(2).strip()
        elif dm2 and (pd2 := parse_date(dm2.group(2))):
            folder_date = pd2.format("-")
            album_raw = dm2.group(1).strip()
        elif dm3 and (pd3 := parse_date(dm3.group(1))):
            folder_date = pd3.format("-")
            album_raw = dm3.group(2).strip()
        elif dm4 and (pd4 := parse_date(dm4.group(1))):
            folder_date = pd4.format("-")
            album_raw = dm4.group(2).strip()
        else:
            # Handle inline bracketed date such as 'Artist - [2008.06.12] Album'
            def _consume_folder_date(m: re.Match[str]) -> str:
                nonlocal folder_date
                pd = parse_date(m.group(1))
                if pd is not None:
                    if folder_date is None:
                        folder_date = pd.format("-")
                    return " "
                return m.group(0)

            album_raw = _INLINE_DATE_BRACKET_RE.sub(_consume_folder_date, album_raw)
            album_raw = " ".join(album_raw.split()).strip(" -_")

        # Strip trailing release-type labels (' - Single', ' - Album', ' - EP', '(Single)', ' - 싱글')
        # BEFORE splitting 'Artist - Album' so 'Album - Single' is never mis-split as Artist='Album', Album='Single'.
        album_raw = strip_album_release_type(album_raw)

        parent_artist_cand = _strip_noise(rel_parts[-2]) if len(rel_parts) >= 2 else None
        if _is_generic_folder_name(parent_artist_cand):
            parent_artist_cand = None

        if " - " in album_raw:
            left, right = album_raw.split(" - ", 1)
            left_s, right_s = left.strip(), right.strip()
            if (
                parent_artist_cand is None
                or len(rel_parts) == 1
                or _similarity(parent_artist_cand, left_s) >= 0.7
            ):
                folder_artist = left_s or parent_artist_cand
                folder_album = right_s or None
            else:
                folder_artist = parent_artist_cand
                folder_album = album_raw or None
        else:
            folder_artist = parent_artist_cand
            folder_album = album_raw or None

        if folder_album:
            folder_album = strip_album_release_type(folder_album) or None
        if _is_generic_folder_name(folder_artist):
            folder_artist = None
        if _is_generic_folder_name(folder_album):
            folder_album = None

    # If 2-segment filename has first segment matching folder_album, treat it as album instead of artist
    if len(fn_segments) == 2 and folder_album and _similarity(fn_segments[0], folder_album) >= 0.8:
        fn_album = fn_segments[0]
        fn_artist = None

    # 3. Extract existing clean tags and combine with folder/filename hints
    tag_aa = _clean_tag_hint(upper, "ALBUMARTIST")
    tag_ar = _clean_tag_hint(upper, "ARTIST")
    tag_album_raw = _clean_tag_hint(upper, "ALBUM")
    tag_album = strip_album_release_type(tag_album_raw) if tag_album_raw else None
    tag_title = _clean_tag_hint(upper, "TITLE")
    tag_track, _ = parse_index_and_total(_clean_tag_hint(upper, "TRACKNUMBER"))
    tag_disc, _ = parse_index_and_total(_clean_tag_hint(upper, "DISCNUMBER"))
    tag_date_obj = parse_date(_clean_tag_hint(upper, "DATE", "ORIGINALDATE", "YEAR"))
    tag_date_str = tag_date_obj.format("-") if tag_date_obj else None

    hints.from_clean_tags = bool((tag_aa or tag_ar) and tag_album and tag_title)
    hints.filename_segments = list(fn_segments)
    hints.folder_artist = folder_artist
    hints.folder_album = folder_album
    hints.folder_date = folder_date
    hints.fn_title = fn_title

    # Prioritize folder (date, artist, album) when structured or when folder is Korean Hangul vs English tags;
    # keep clean tags first when folder is unstructured/generic or when tags are Korean Hangul vs English folder.
    folder_has_structured = bool(folder_artist and folder_album)
    folder_has_hangul = any(has_hangul(x) for x in (folder_artist, folder_album) if x)
    tag_has_hangul = any(has_hangul(x) for x in (tag_aa, tag_ar, tag_album) if x)

    prefer_folder_hints = False
    if folder_has_hangul and not tag_has_hangul:
        prefer_folder_hints = True
    elif tag_has_hangul and not folder_has_hangul:
        prefer_folder_hints = False
    elif folder_has_structured:
        prefer_folder_hints = True

    if prefer_folder_hints:
        hints.albumartist = folder_artist or tag_aa or tag_ar or fn_artist
        hints.artist = folder_artist or tag_ar or tag_aa or fn_artist
        hints.album = folder_album or tag_album or fn_album
    else:
        hints.albumartist = tag_aa or tag_ar or folder_artist or fn_artist
        hints.artist = tag_ar or tag_aa or fn_artist or folder_artist
        hints.album = tag_album or folder_album or fn_album

    # Prefer Hangul filename title over English tag title for Korean search & matching
    if fn_title and has_hangul(fn_title) and not (tag_title and has_hangul(tag_title)):
        hints.title = fn_title
    else:
        hints.title = tag_title or fn_title

    # Pick the more specific date between folder_date and tag_date, preferring folder_date on tie
    if folder_date and tag_date_str:
        hints.date = folder_date if len(folder_date) >= len(tag_date_str) else tag_date_str
    else:
        hints.date = folder_date or tag_date_str or fn_date

    # Preserve deduplicated alternate artists, albums & titles for cross-script verification
    alt_a: list[str] = []
    seen_a: set[str] = set()
    for cand in (folder_artist, tag_aa, tag_ar):
        if cand:
            k = _norm_compare(cand)
            if k and k not in seen_a:
                seen_a.add(k)
                alt_a.append(cand)
    hints.alt_artists = alt_a

    alt_alb: list[str] = []
    seen_alb: set[str] = set()
    for cand in (folder_album, tag_album):
        if cand:
            k = _norm_compare(cand)
            if k and k not in seen_alb:
                seen_alb.add(k)
                alt_alb.append(cand)
    hints.alt_albums = alt_alb

    alt_t: list[str] = []
    seen_t: set[str] = set()
    for cand in (fn_title, tag_title):
        if cand:
            k = _norm_compare(cand)
            if k and k not in seen_t:
                seen_t.add(k)
                alt_t.append(cand)
    hints.alt_titles = alt_t

    hints.track_num = tag_track if tag_track is not None else fn_track
    hints.disc_num = (
        tag_disc
        if tag_disc is not None
        else (folder_disc if folder_disc is not None else fn_disc)
    )
    return hints


def resolve_japanese_artist_from_mb(artist_obj: dict[str, Any]) -> JapaneseArtistResolution:
    """Determine if a MusicBrainz artist object is Japanese and extract (Kanji/JP, English)."""
    name = str(artist_obj.get("name") or "").strip()
    mbid = artist_obj.get("id")
    country = str(artist_obj.get("country") or "").upper()
    area = artist_obj.get("area") or {}
    area_name = str(area.get("name") or "")
    area_codes = [str(c).upper() for c in (area.get("iso-3166-1-codes") or [])]
    aliases = artist_obj.get("aliases") or []
    sort_name = str(artist_obj.get("sort-name") or "").strip()

    area_lower = area_name.lower()
    ko_aliases = [
        a for a in aliases if str(a.get("locale") or "").lower().startswith("ko") and a.get("name")
    ]
    is_jp_explicit = country == "JP" or "JP" in area_codes or area_lower == "japan"
    is_kr = (
        country == "KR"
        or "KR" in area_codes
        or "korea" in area_lower
        or has_hangul(name)
        or (bool(ko_aliases) and not is_jp_explicit)
    )
    if is_kr:
        ko_name: str | None = name if has_hangul(name) else None
        if not ko_name:
            for a in ko_aliases:
                aname = str(a["name"]).strip()
                if a.get("primary") and has_hangul(aname):
                    ko_name = aname
                    break
        if not ko_name:
            for a in ko_aliases:
                aname = str(a["name"]).strip()
                if has_hangul(aname):
                    ko_name = aname
                    break
        return JapaneseArtistResolution(
            is_japanese=False,
            is_korean=True,
            korean_name=ko_name,
            mbid=mbid,
            status="not_applicable",
            detail=f"Korean artist ({country or area_name or 'Hangul'})",
        )

    # Explicitly exclude Chinese / Taiwanese / Hong Kong non-Japanese artists
    if (
        country in ("CN", "TW", "HK")
        or any(c in area_codes for c in ("CN", "TW", "HK"))
        or any(w in area_lower for w in ("china", "taiwan", "hong kong"))
    ):
        return JapaneseArtistResolution(
            is_japanese=False,
            mbid=mbid,
            status="not_applicable",
            detail=f"non-Japanese artist ({country or area_name})",
        )

    has_ja_alias = any(str(a.get("locale") or "").lower().startswith("ja") for a in aliases)
    is_jp = (
        is_jp_explicit
        or has_kana(name)
        or (has_ja_alias and not country and not area_codes)
    )
    if not is_jp:
        return JapaneseArtistResolution(
            is_japanese=False,
            mbid=mbid,
            status="not_applicable",
            detail=f"country={country or 'unknown'}",
        )

    # 1. Pick Kanji / Japanese native name (for ALBUMARTIST)
    ja_aliases = [
        a for a in aliases if str(a.get("locale") or "").lower().startswith("ja") and a.get("name")
    ]
    kanji_name: str | None = None
    if has_kanji(name):
        kanji_name = name
    else:
        # Prefer primary Japanese alias with Kanji, then any Japanese alias with Kanji
        for a in ja_aliases:
            aname = str(a["name"]).strip()
            if a.get("primary") and has_kanji(aname):
                kanji_name = aname
                break
        if not kanji_name:
            for a in ja_aliases:
                aname = str(a["name"]).strip()
                if has_kanji(aname):
                    kanji_name = aname
                    break
        if not kanji_name:
            if has_kana(name):
                kanji_name = name
            else:
                for a in ja_aliases:
                    aname = str(a["name"]).strip()
                    if a.get("primary") and has_japanese_script(aname):
                        kanji_name = aname
                        break
                if not kanji_name and ja_aliases:
                    kanji_name = str(ja_aliases[0]["name"]).strip()
                if not kanji_name:
                    kanji_name = name or None

    # 2. Pick English / Latin name (for ARTIST)
    en_aliases = [
        a for a in aliases if str(a.get("locale") or "").lower().startswith("en") and a.get("name")
    ]
    english_name: str | None = None
    for a in en_aliases:
        aname = str(a["name"]).strip()
        if a.get("primary") and is_latin_only(aname):
            english_name = aname
            break
    if not english_name:
        for a in en_aliases:
            aname = str(a["name"]).strip()
            if is_latin_only(aname) and a.get("type") != "Search hint":
                english_name = aname
                break
    if not english_name:
        for a in aliases:
            aname = str(a.get("name") or "").strip()
            if is_latin_only(aname) and a.get("type") != "Search hint":
                english_name = aname
                break
    if not english_name and is_latin_only(name):
        english_name = name
    if not english_name and sort_name:
        english_name = _flip_sort_name(sort_name)

    if kanji_name and english_name:
        return JapaneseArtistResolution(
            is_japanese=True,
            kanji_name=kanji_name,
            english_name=english_name,
            mbid=mbid,
            status="applied",
            detail=f"JP artist resolved: ALBUMARTIST={kanji_name!r}, ARTIST={english_name!r}",
        )

    return JapaneseArtistResolution(
        is_japanese=True,
        kanji_name=kanji_name,
        english_name=english_name,
        mbid=mbid,
        status="unresolved",
        detail=(
            f"JP artist partially resolved (kanji={kanji_name!r}, english={english_name!r})"
        ),
    )


def _default_http_get_json(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_ITUNES_LANG_MAP = {
    "JP": "ja_jp",
    "KR": "ko_kr",
    "US": "en_us",
}


def _strip_itunes_suffix(name: str) -> str:
    return strip_album_release_type(name)


def _result_has_jp_original(res: TrackLookupResult) -> bool:
    """Return True if resolved tags contain Japanese script (Kana, or Kanji without Hangul)."""
    for key in ("ALBUM", "TITLE", "ALBUMARTIST"):
        val = extract_first(res.tags, key)
        if val and has_japanese_script(val):
            return True
    return False


def tags_have_jp_contamination(tags: dict[str, list[str]]) -> bool:
    """Return True if tags contain Japanese Kana OR pure-Kanji Japanese artist/album (without Hangul)."""
    upper = {k.upper(): v for k, v in tags.items()}
    vals = {
        key: val
        for key in ("ALBUM", "TITLE", "ALBUMARTIST", "ARTIST")
        if (val := extract_first(upper, key))
    }
    if any(has_kana(v) for v in vals.values()):
        return True
    # Pure Kanji artist (e.g. 福山雅治, 中島美嘉, 米津玄師) without Hangul
    for akey in ("ALBUMARTIST", "ARTIST"):
        av = vals.get(akey)
        if av and has_japanese_script(av):
            return True
    # Pure Kanji album/title when no Hangul exists anywhere in the tags
    if not any(has_hangul(v) for v in vals.values()):
        for tkey in ("ALBUM", "TITLE"):
            tv = vals.get(tkey)
            if tv and has_japanese_script(tv):
                return True
    return False


def _result_has_kana(res: TrackLookupResult) -> bool:
    """Return True if resolved tags contain Japanese Hiragana/Katakana."""
    for key in ("ALBUM", "TITLE", "ALBUMARTIST", "ARTIST"):
        val = extract_first(res.tags, key)
        if val and has_kana(val):
            return True
    return False


def _result_has_jp_contamination(res: TrackLookupResult) -> bool:
    """Return True if resolved tags are contaminated with Japanese script (Kana or pure-Kanji artist/album)."""
    return tags_have_jp_contamination(res.tags)


def _result_has_hangul(res: TrackLookupResult) -> bool:
    """Return True if resolved tags contain Korean Hangul."""
    for key in ("ALBUM", "TITLE", "ALBUMARTIST", "ARTIST"):
        val = extract_first(res.tags, key)
        if val and has_hangul(val):
            return True
    return False


def _result_has_hangul_album_or_artist(res: TrackLookupResult) -> bool:
    """Return True if resolved ALBUM, ALBUMARTIST, or ARTIST contains Korean Hangul."""
    for key in ("ALBUM", "ALBUMARTIST", "ARTIST"):
        val = extract_first(res.tags, key)
        if val and has_hangul(val):
            return True
    return False


def _is_kpop_genre(genre: str | None) -> bool:
    """Return True if a genre label indicates Korean music (e.g. 'K-Pop', 'Korean Pop')."""
    if not genre:
        return False
    g = genre.strip().lower()
    return "k-pop" in g or "kpop" in g or "korean" in g


def _script_family(text: str) -> str:
    if has_hangul(text):
        return "kr"
    if has_japanese_script(text):
        return "jp"
    if is_latin_only(text):
        return "latn"
    return "other"


def _names_match_same_script(a: str, b: str, threshold: float = 0.58) -> bool:
    if not a or not b:
        return False
    if _similarity(a, b) >= threshold:
        return True
    na = _norm_compare(a)
    nb = _norm_compare(b)
    if len(na) >= 2 and len(nb) >= 2 and (na in nb or nb in na):
        return True
    return False


def _extract_year_int(date_str: str | None) -> int | None:
    if not date_str:
        return None
    pd = parse_date(date_str)
    if pd is not None:
        return pd.year
    m = re.match(r"^\s*(\d{4})\b", str(date_str))
    return int(m.group(1)) if m else None


def detect_folder_script_hint(hints_list: list[TrackHints]) -> str | None:
    """Detect the native script of a folder from its clean hints: 'kr', 'jp', or None."""
    texts = [
        x
        for h in hints_list
        for x in (
            h.folder_artist,
            h.folder_album,
            h.albumartist,
            h.artist,
            h.album,
            h.title,
            *h.alt_artists,
            *h.alt_albums,
            *h.filename_segments,
        )
        if x
    ]
    if any(has_hangul(t) for t in texts):
        return "kr"
    if any(has_japanese_script(t) for t in texts):
        return "jp"
    return None


def verify_album_match_against_hints(
    hints_list: list[TrackHints],
    matched: dict[Path, TrackLookupResult],
    folder_script: str | None = None,
) -> tuple[bool, str]:
    """Strictly verify that a candidate album match is consistent with folder/tag (date, artist, album, titles).

    Prevents matching a completely different artist, different era/year, or Japanese-script album
    onto a Korean folder when only an album title or track count happens to coincide.
    """
    if not matched:
        return False, "empty match"

    if folder_script is None:
        folder_script = detect_folder_script_hint(hints_list)

    # 1. Hard block Japanese contamination (Kana OR pure-Kanji artist/album) on Korean folders
    if folder_script == "kr" and any(_result_has_jp_contamination(r) for r in matched.values()):
        return False, "Japanese script result rejected for Korean folder"

    hint_by_path = {h.source: h for h in hints_list}

    # Collect expected artists, albums, and years from folder & tag hints
    va_norms = {"various artist", "various artists", "va", "v a"}
    has_authoritative_source = any(
        h.from_clean_tags or h.folder_artist or h.folder_date for h in hints_list
    )

    expected_artists: list[str] = []
    seen_ea: set[str] = set()
    for h in hints_list:
        art_sources: list[str | None] = [h.folder_artist, h.albumartist, h.artist, *h.alt_artists]
        # For untagged/garbled files with reversed mixed filenames (e.g. '01.One More Time-Daft Punk'),
        # any split filename segment may be the artist name.
        if not h.from_clean_tags and not h.folder_artist and len(h.filename_segments) >= 2:
            art_sources.extend(h.filename_segments)
        for a in art_sources:
            if not a:
                continue
            nk = _norm_compare(a)
            if nk and nk not in va_norms and nk not in seen_ea:
                seen_ea.add(nk)
                expected_artists.append(a)

    expected_albums: list[str] = []
    seen_ealb: set[str] = set()
    for h in hints_list:
        # Only treat an unstructured single folder name (like 'mix_reversed/' or 'single_tight/')
        # as a strict expected album when we actually have clean tags, a folder artist, or a folder date.
        if h.from_clean_tags or h.folder_artist or h.folder_date:
            alb_sources: list[str | None] = [h.folder_album, h.album, *h.alt_albums]
        else:
            alb_sources = []
        for alb in alb_sources:
            if not alb:
                continue
            nk = _norm_compare(alb)
            if nk and nk not in seen_ealb:
                seen_ealb.add(nk)
                expected_albums.append(alb)

    expected_years: set[int] = set()
    for h in hints_list:
        for d in (h.folder_date, h.date):
            yr = _extract_year_int(d)
            if yr is not None:
                expected_years.add(yr)

    cand_artists: list[str] = []
    seen_ca: set[str] = set()
    cand_albums: list[str] = []
    seen_calb: set[str] = set()
    cand_years: set[int] = set()
    any_jp_artist_resolved = False

    for res in matched.values():
        if res.jp_artist_status in ("applied", "already_compliant"):
            any_jp_artist_resolved = True
        for akey in ("ALBUMARTIST", "ARTIST"):
            av = extract_first(res.tags, akey)
            if av:
                nk = _norm_compare(av)
                if nk and nk not in va_norms and nk not in seen_ca:
                    seen_ca.add(nk)
                    cand_artists.append(av)
        alb_v = extract_first(res.tags, "ALBUM")
        if alb_v:
            nk = _norm_compare(alb_v)
            if nk and nk not in seen_calb:
                seen_calb.add(nk)
                cand_albums.append(alb_v)
        yr = _extract_year_int(extract_first(res.tags, "DATE"))
        if yr is not None:
            cand_years.add(yr)

    # 2. Release year consistency: reject different-era albums (year diff > 1)
    if expected_years and cand_years:
        min_year_diff = min(abs(ey - cy) for ey in expected_years for cy in cand_years)
        if min_year_diff > 1:
            return (
                False,
                f"release year mismatch (expected {sorted(expected_years)}, got {sorted(cand_years)})",
            )

    # 3. Genuine track-title consistency check
    genuine_title_hits = 0
    same_script_title_checks = 0
    same_script_title_hits = 0
    for path, res in matched.items():
        h = hint_by_path.get(path)
        res_title = extract_first(res.tags, "TITLE") or ""
        if not h or not res_title:
            continue
        t_cands = h.candidate_titles()
        if not t_cands:
            continue
        best_sim = max(_similarity(tc, res_title) for tc in t_cands)
        if best_sim >= 0.55 or any(_names_match_same_script(tc, res_title, 0.55) for tc in t_cands):
            genuine_title_hits += 1
        # Check same-script title agreement
        res_sf = _script_family(res_title)
        same_sf_cands = [tc for tc in t_cands if _script_family(tc) == res_sf]
        if same_sf_cands:
            same_script_title_checks += 1
            if any(_names_match_same_script(tc, res_title, 0.40) for tc in same_sf_cands):
                same_script_title_hits += 1

    if same_script_title_checks > 0 and same_script_title_hits == 0:
        return False, "track titles do not match candidate album"

    # 4. Album title consistency check
    album_direct_match = False
    if expected_albums and cand_albums:
        album_direct_match = any(
            _names_match_same_script(ea, ca, 0.58) for ea in expected_albums for ca in cand_albums
        )
        if not album_direct_match:
            has_same_script_pair = any(
                _script_family(ea) == _script_family(ca)
                for ea in expected_albums
                for ca in cand_albums
            )
            if has_same_script_pair:
                return (
                    False,
                    f"album mismatch (expected {expected_albums[0]!r}, got {cand_albums[0]!r})",
                )
            # Cross-script album (e.g. KR '여기 내 맘속에' vs EN 'Here in My Heart'):
            # require genuine track title matches so random albums can never slip in
            if genuine_title_hits == 0:
                return (
                    False,
                    f"unverified cross-script album mismatch (expected {expected_albums[0]!r}, got {cand_albums[0]!r})",
                )
    else:
        album_direct_match = not has_authoritative_source or genuine_title_hits > 0

    # 5. Artist consistency check
    if expected_artists and cand_artists:
        # Never allow a Hangul expected artist to match a Japanese-script candidate artist
        if any(_script_family(ea) == "kr" for ea in expected_artists) and all(
            _script_family(ca) == "jp" for ca in cand_artists
        ):
            return (
                False,
                f"Korean artist {expected_artists[0]!r} cannot match Japanese artist {cand_artists[0]!r}",
            )

        artist_direct_match = any(
            _names_match_same_script(ea, ca, 0.58) for ea in expected_artists for ca in cand_artists
        )
        if not artist_direct_match:
            has_same_script_pair = any(
                _script_family(ea) == _script_family(ca)
                for ea in expected_artists
                for ca in cand_artists
            )
            if has_same_script_pair:
                return (
                    False,
                    f"artist mismatch (expected {expected_artists[0]!r}, got {cand_artists[0]!r})",
                )
            # Cross-script artist (e.g. KR '성시경' vs EN 'Sung Si-kyung' or EN 'Kenshi Yonezu' vs JP '米津玄師'):
            # require either resolved JP alias OR genuine track title hits
            if not any_jp_artist_resolved and genuine_title_hits == 0:
                return (
                    False,
                    f"unverified cross-script artist mismatch (expected {expected_artists[0]!r}, got {cand_artists[0]!r})",
                )
            if not album_direct_match and genuine_title_hits == 0:
                return (
                    False,
                    f"unverified cross-script artist+album mismatch (expected {expected_artists[0]!r}, got {cand_artists[0]!r})",
                )

    return True, "ok"


class MetadataLookupClient:
    """Rate-limited, cached iTunes + Discogs + MusicBrainz metadata resolver."""

    ITUNES_BASE = "https://itunes.apple.com"
    MB_BASE = "https://musicbrainz.org/ws/2"
    DISCOGS_BASE = "https://api.discogs.com"

    def __init__(
        self,
        cfg: LookupConfig,
        http_get_json: HttpGetJsonFn | None = None,
    ) -> None:
        self.cfg = cfg
        self._http_get_json: HttpGetJsonFn = http_get_json or _default_http_get_json
        self._last_req_ts: dict[str, float] = {}
        self._artist_mbid_cache: dict[str, JapaneseArtistResolution] = {}
        self._artist_name_cache: dict[str, JapaneseArtistResolution] = {}
        self._mb_release_cache: dict[str, dict[str, Any] | None] = {}
        self._itunes_collection_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._itunes_artist_us_cache: dict[str, str | None] = {}
        self._discogs_auth_warned = False

    def _get_json(self, provider: str, url: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any] | None:
        headers = {
            "User-Agent": self.cfg.user_agent,
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)

        for attempt in range(self.cfg.max_retries + 1):
            last = self._last_req_ts.get(provider, 0.0)
            wait = self.cfg.rate_limit_seconds - (time.monotonic() - last)
            if wait > 0 and self._http_get_json is _default_http_get_json:
                time.sleep(wait)
            self._last_req_ts[provider] = time.monotonic()

            try:
                return self._http_get_json(url, headers, self.cfg.timeout_seconds)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and provider == "discogs":
                    if not self._discogs_auth_warned:
                        logger.warning(
                            "Discogs API returned 401 Unauthorized (set DISCOGS_TOKEN or lookup.discogs_token to enable Discogs search)"
                        )
                        self._discogs_auth_warned = True
                    return None
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.cfg.max_retries:
                    backoff = (attempt + 1) * max(1.0, self.cfg.rate_limit_seconds)
                    logger.debug("%s HTTP %s, retrying in %.1fs...", provider, exc.code, backoff)
                    if self._http_get_json is _default_http_get_json:
                        time.sleep(backoff)
                    continue
                logger.warning("%s HTTP error %s for %s", provider, exc.code, url)
                return None
            except Exception as exc:
                if attempt < self.cfg.max_retries:
                    logger.debug("%s request error (%s), retrying...", provider, exc)
                    continue
                logger.warning("%s request failed for %s: %s", provider, url, exc)
                return None
        return None

    # --- Japanese artist resolution ---

    def resolve_artist_by_mbid(self, mbid: str) -> JapaneseArtistResolution:
        if mbid in self._artist_mbid_cache:
            return self._artist_mbid_cache[mbid]
        url = f"{self.MB_BASE}/artist/{urllib.parse.quote(mbid)}?inc=aliases&fmt=json"
        data = self._get_json("musicbrainz", url)
        if not data:
            res = JapaneseArtistResolution(
                is_japanese=False, mbid=mbid, status="unresolved", detail="MusicBrainz artist lookup failed"
            )
            self._artist_mbid_cache[mbid] = res
            return res
        res = resolve_japanese_artist_from_mb(data)
        self._artist_mbid_cache[mbid] = res
        return res

    def resolve_artist_by_name(self, name: str) -> JapaneseArtistResolution:
        key = _norm_compare(name)
        if not key:
            return JapaneseArtistResolution(is_japanese=False, status="not_applicable")
        if key in self._artist_name_cache:
            return self._artist_name_cache[key]
        if has_hangul(name):
            res = JapaneseArtistResolution(
                is_japanese=False, status="not_applicable", detail="Hangul artist"
            )
            self._artist_name_cache[key] = res
            return res

        q = urllib.parse.quote(f'artist:"{name}" OR alias:"{name}"')
        url = f"{self.MB_BASE}/artist/?query={q}&fmt=json&limit=5"
        data = self._get_json("musicbrainz", url)
        artists = (data or {}).get("artists") or []
        if not artists:
            res = JapaneseArtistResolution(
                is_japanese=has_japanese_script(name),
                status="unresolved" if has_japanese_script(name) else "not_applicable",
                detail=f"no MusicBrainz artist match for {name!r}",
            )
            self._artist_name_cache[key] = res
            return res

        # Prefer exact match or highest score with JP country when tie
        def _rank(a: dict[str, Any]) -> tuple[int, int]:
            score = int(a.get("score") or 0)
            jp_bonus = 15 if str(a.get("country") or "").upper() == "JP" else 0
            exact_bonus = 20 if _norm_compare(str(a.get("name") or "")) == key else 0
            alias_exact = 15 if any(
                _norm_compare(str(al.get("name") or "")) == key for al in (a.get("aliases") or [])
            ) else 0
            return (score + jp_bonus + exact_bonus + alias_exact, score)

        best = max(artists, key=_rank)
        if int(best.get("score") or 0) < 75:
            res = JapaneseArtistResolution(
                is_japanese=has_japanese_script(name),
                status="unresolved" if has_japanese_script(name) else "not_applicable",
                detail=f"low MusicBrainz artist match score ({best.get('score')}) for {name!r}",
            )
            self._artist_name_cache[key] = res
            return res

        # Fetch full aliases if search result didn't include complete aliases
        mbid = best.get("id")
        if mbid and not best.get("aliases"):
            res = self.resolve_artist_by_mbid(str(mbid))
        else:
            res = resolve_japanese_artist_from_mb(best)
            if mbid:
                self._artist_mbid_cache[str(mbid)] = res

        self._artist_name_cache[key] = res
        return res

    def apply_japanese_artist_rule(
        self,
        tags: dict[str, list[str]],
    ) -> tuple[dict[str, list[str]], str, str]:
        """Apply Japanese artist rule: ALBUMARTIST=Kanji/JP native, ARTIST=English.

        Returns (updated_tags, status, detail).
        """
        if not self.cfg.normalize_japanese_artist:
            return tags, "not_applicable", "disabled by config"

        out = {k.upper(): list(v) for k, v in tags.items()}
        aa = extract_first(out, "ALBUMARTIST")
        ar = extract_first(out, "ARTIST")
        mb_aa_id = extract_first(out, "MUSICBRAINZ_ALBUMARTISTID")
        mb_ar_id = extract_first(out, "MUSICBRAINZ_ARTISTID")

        if not aa and not ar:
            return out, "not_applicable", "no artist tags"

        # Skip Various Artist(s) compilations for ALBUMARTIST replacement
        if aa and aa.lower() in ("various artist", "various artists"):
            # Still normalize track ARTIST if Japanese
            if ar and has_japanese_script(ar) and not has_hangul(ar):
                res = self.resolve_artist_by_mbid(mb_ar_id) if mb_ar_id else self.resolve_artist_by_name(ar)
                if res.is_japanese and res.english_name:
                    out["ARTIST"] = [res.english_name]
                    return out, "applied", f"VA track ARTIST={res.english_name!r}"
                if res.is_japanese:
                    return out, "unresolved", res.detail
            return out, "not_applicable", "Various Artist compilation"

        # Fast path: already Kanji/JP ALBUMARTIST + Latin ARTIST -> compliant without network call
        if aa and ar and has_japanese_script(aa) and not has_hangul(aa) and is_latin_only(ar):
            return (
                out,
                "already_compliant",
                f"ALBUMARTIST={aa!r} (JP) / ARTIST={ar!r} (EN)",
            )

        # Skip Korean Hangul artists immediately without network call
        if (aa and has_hangul(aa)) or (ar and has_hangul(ar)):
            return out, "not_applicable", "Korean Hangul artist"

        # Resolve primary artist via MusicBrainz (MBID first, then name)
        lookup_name = aa or ar or ""
        if mb_aa_id:
            res = self.resolve_artist_by_mbid(mb_aa_id)
        elif mb_ar_id:
            res = self.resolve_artist_by_mbid(mb_ar_id)
        else:
            res = self.resolve_artist_by_name(lookup_name)

        if not res.is_japanese:
            return out, "not_applicable", res.detail

        changed = False
        if res.kanji_name:
            if out.get("ALBUMARTIST") != [res.kanji_name]:
                out["ALBUMARTIST"] = [res.kanji_name]
                changed = True
        if res.english_name:
            # If track has a different guest/featured artist in ARTIST, resolve separately if needed
            if not ar or _norm_compare(ar) == _norm_compare(lookup_name) or (
                res.kanji_name and _norm_compare(ar) == _norm_compare(res.kanji_name)
            ):
                if out.get("ARTIST") != [res.english_name]:
                    out["ARTIST"] = [res.english_name]
                    changed = True

        if res.kanji_name and res.english_name:
            status = "applied" if changed else "already_compliant"
            return (
                out,
                status,
                f"ALBUMARTIST={out.get('ALBUMARTIST', [''])[0]!r}, ARTIST={out.get('ARTIST', [''])[0]!r}",
            )

        return out, "unresolved", res.detail

    # --- Album / Track lookup orchestration ---

    @staticmethod
    def _best_title_similarity(hint: TrackHints, candidate_title: str) -> float:
        cands = hint.candidate_titles()
        if not cands or not candidate_title:
            return 0.0
        return max(_similarity(c, candidate_title) for c in cands)

    @staticmethod
    def _build_itunes_song_terms(hint: TrackHints) -> list[str]:
        """Build ordered deduplicated search terms from clean tags or split filename segments."""
        terms: list[str] = []
        seen: set[str] = set()

        def _add(t: str | None) -> None:
            if not t:
                return
            cleaned = " ".join(t.split()).strip()
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                terms.append(cleaned)

        artist_q = hint.artist or hint.albumartist
        if artist_q and hint.title:
            _add(f"{artist_q} {hint.title}")
        if not hint.from_clean_tags and len(hint.filename_segments) >= 2:
            # Combined split tokens find exact matches regardless of artist/album/title order
            _add(" ".join(hint.filename_segments))
        _add(hint.title)
        if not hint.from_clean_tags:
            for seg in hint.filename_segments:
                _add(seg)
        return terms

    @staticmethod
    def refine_folder_hints(folder_hints: list[TrackHints]) -> None:
        """Apply cross-track filename consensus refinement across a folder's hints."""
        _refine_folder_hints_from_filename_segments(folder_hints)

    def lookup_folder_tracks_provider(
        self,
        provider: str,
        candidates: list[TrackHints],
        *,
        on_track_progress: Callable[[Path, str], None] | None = None,
    ) -> dict[Path, TrackLookupResult]:
        """Run a single metadata provider against candidate tracks in one folder."""
        if not candidates:
            return {}
        if provider == "itunes":
            return self._lookup_folder_itunes(candidates, on_track_progress=on_track_progress)
        if provider == "discogs":
            return self._lookup_folder_discogs(candidates)
        if provider == "musicbrainz":
            return self._lookup_folder_musicbrainz(candidates, on_track_progress=on_track_progress)
        return {}

    def lookup_disc_image_provider(
        self,
        provider: str,
        hint: TrackHints,
    ) -> TrackLookupResult | None:
        """Run a single metadata provider against one SACD .iso disc image hint."""
        album_hint = hint.album or hint.title
        artist_hint = hint.albumartist or hint.artist
        if not album_hint:
            return None
        if provider == "itunes":
            return self._lookup_disc_image_itunes(hint, album_hint, artist_hint)
        if provider == "musicbrainz":
            return self._lookup_disc_image_musicbrainz(hint, album_hint, artist_hint)
        if provider == "discogs":
            return self._lookup_disc_image_discogs(hint, album_hint, artist_hint)
        return None

    def _album_match_rank(
        self,
        matched: dict[Path, TrackLookupResult],
        total_tracks: int,
        folder_script: str | None = None,
    ) -> tuple[int, int, float, int, float]:
        """Rank a cohesive album match for a folder.

        Returns (clean_script_flag, matched_count, track_count_proximity, native_flag, avg_score).
        For Korean folders or K-Pop releases, Japanese Kana results are strictly demoted below clean results.
        """
        if not matched:
            return (0, 0, 0.0, -1, 0.0)
        m_cnt = len(matched)
        alb_cnt = max((r.album_track_count for r in matched.values()), default=0)
        prox = track_count_proximity_score(alb_cnt, total_tracks)
        has_jp = any(_result_has_jp_original(r) for r in matched.values())
        has_kana_res = any(_result_has_jp_contamination(r) for r in matched.values())
        has_kr = any(_result_has_hangul(r) for r in matched.values())
        has_kr_aa_alb = any(_result_has_hangul_album_or_artist(r) for r in matched.values())
        has_kpop = any(_is_kpop_genre(extract_first(r.tags, "GENRE")) for r in matched.values())
        avg_score = sum(r.score for r in matched.values()) / m_cnt

        if folder_script == "kr" or has_kpop:
            clean_flag = 0 if has_kana_res else 1
            if has_kana_res:
                native_flag = -1
            elif has_kr_aa_alb:
                native_flag = 2
            elif has_kr:
                native_flag = 1
            else:
                native_flag = 0
            return (clean_flag, m_cnt, round(prox, 4), native_flag, round(avg_score, 4))

        native_flag = 1 if (not self.cfg.prefer_japanese_script or has_jp or has_kr) else 0
        return (1, m_cnt, round(prox, 4), native_flag, round(avg_score, 4))

    def update_folder_lookup_state(
        self,
        state: FolderLookupState,
        provider: str,
        matched: dict[Path, TrackLookupResult],
        total_tracks: int,
    ) -> int:
        """Compare a provider's whole-album match against the folder's best match so far.

        Never splits tracks across providers piecemeal: the entire folder adopts the single
        cohesive album with the best combination of matched track count, closest total album
        track count, native script (Korean Hangul for KR folders, Japanese original for JP folders),
        and track title similarity.
        """
        if not matched:
            return 0

        m_cnt = len(matched)
        alb_cnt = max((r.album_track_count for r in matched.values()), default=0)
        prox = track_count_proximity_score(alb_cnt, total_tracks)
        has_kana_res = any(_result_has_jp_contamination(r) for r in matched.values())
        has_kr = any(_result_has_hangul(r) for r in matched.values())
        has_kr_aa_alb = any(_result_has_hangul_album_or_artist(r) for r in matched.values())
        has_kpop = any(_is_kpop_genre(extract_first(r.tags, "GENRE")) for r in matched.values())
        is_kr_folder = state.folder_script == "kr" or has_kpop
        has_jp = (not is_kr_folder) and any(_result_has_jp_original(r) for r in matched.values())
        if is_kr_folder:
            # For Korean folders, require Hangul in ALBUM/ARTIST/ALBUMARTIST (and no Japanese Kana)
            # to consider native script fully satisfied so English-only iTunes KR results still check MB!
            has_native = has_kr_aa_alb and not has_kana_res
        else:
            has_native = (not self.cfg.prefer_japanese_script) or has_jp or has_kr
        avg_score = sum(r.score for r in matched.values()) / m_cnt

        prev_provider = state.best_provider
        prev_cnt = len(state.best_matched)

        should_replace = False
        upgraded_jp = False
        upgraded_kr = False

        if prev_provider is None:
            should_replace = True
        elif is_kr_folder and has_kana_res and not state.best_has_kana:
            # Never replace a clean Korean/English match with a Japanese-Kana localized release
            should_replace = False
        elif is_kr_folder and state.best_has_kana and not has_kana_res:
            # Always replace a Japanese-Kana contaminated match with a clean non-Kana match
            should_replace = True
            upgraded_kr = prev_provider != provider
        elif m_cnt > prev_cnt:
            # More tracks matched cohesively from one album
            should_replace = True
        elif m_cnt == prev_cnt:
            if is_kr_folder:
                if has_kr_aa_alb and not state.best_has_kr_album_or_artist and not has_kana_res:
                    # Upgrade English/partial-KR match (e.g. iTunes KR) to full Hangul album/artist (e.g. MB KR)
                    should_replace = True
                    upgraded_kr = prev_provider != provider
                elif has_kr and not state.best_has_kr and not has_kana_res:
                    should_replace = True
                    upgraded_kr = prev_provider != provider
                elif prox > state.best_proximity + 0.05 and (has_native or not state.best_has_native):
                    should_replace = True
                elif (
                    abs(prox - state.best_proximity) <= 0.05
                    and avg_score > state.best_avg_score + 0.05
                    and (has_native or not state.best_has_native)
                ):
                    should_replace = True
            else:
                if (
                    self.cfg.prefer_japanese_script
                    and has_jp
                    and not state.best_has_jp
                    and not state.best_has_kr
                ):
                    # Upgrade from non-JP/non-KR match to Japanese original release
                    should_replace = True
                    upgraded_jp = prev_provider != provider
                elif prox > state.best_proximity + 0.05 and (has_native or not state.best_has_native):
                    # Significantly closer total album track count to folder track count
                    should_replace = True
                elif (
                    abs(prox - state.best_proximity) <= 0.05
                    and avg_score > state.best_avg_score + 0.05
                    and (has_native or not state.best_has_native)
                ):
                    should_replace = True

        if should_replace:
            if upgraded_jp and prev_provider:
                for res in matched.values():
                    if "[upgraded from" not in res.detail:
                        res.detail = f"{res.detail} [upgraded from {prev_provider} for JP original]"
            elif upgraded_kr and prev_provider:
                for res in matched.values():
                    if "[upgraded from" not in res.detail:
                        res.detail = f"{res.detail} [upgraded from {prev_provider} for KR Hangul]"
            state.best_provider = provider
            state.best_matched = dict(matched)
            state.best_album_track_count = alb_cnt
            state.best_proximity = prox
            state.best_has_jp = has_jp
            state.best_has_kr = has_kr
            state.best_has_kr_album_or_artist = has_kr_aa_alb
            state.best_has_kana = has_kana_res
            state.best_has_native = has_native
            state.best_avg_score = avg_score

        # Finalize the folder only when ALL tracks matched cohesively, native script is satisfied,
        # and the winning album's total track count is exact or within ±1 of the folder track count.
        best_alb_cnt = state.best_album_track_count
        count_is_close = best_alb_cnt == 0 or abs(best_alb_cnt - total_tracks) <= 1
        if len(state.best_matched) == total_tracks and state.best_has_native and count_is_close:
            state.finalized = True

        return m_cnt

    def finalize_folder_lookup_state(
        self,
        hints: list[TrackHints],
        state: FolderLookupState,
        *,
        is_disc_image: bool = False,
    ) -> dict[Path, TrackLookupResult]:
        """Produce final per-path TrackLookupResult from the winning cohesive album state."""
        results: dict[Path, TrackLookupResult] = {}
        last_provider = self.cfg.providers[-1] if self.cfg.providers else ""
        for h in hints:
            res = state.best_matched.get(h.source)
            if res is not None:
                if (
                    self.cfg.prefer_japanese_script
                    and not state.best_has_native
                    and last_provider
                    and res.provider != last_provider
                    and "[checked through" not in res.detail
                ):
                    note = "no KR Hangul found" if state.folder_script == "kr" else "no JP original found"
                    res.detail = f"{res.detail} [checked through {last_provider}, {note}]"
                results[h.source] = res
            else:
                prefix = "no disc image match" if is_disc_image else "no match"
                results[h.source] = TrackLookupResult(
                    provider="not_found",
                    detail=f"{prefix} across {','.join(self.cfg.providers)} (hints: {h.summary()})",
                )
        return results

    def lookup_folder_tracks(
        self,
        folder_hints: list[TrackHints],
    ) -> dict[Path, TrackLookupResult]:
        """Resolve a whole folder as one cohesive album across providers (iTunes -> Discogs -> MusicBrainz).

        Prioritizes total track-count proximity first, then folder/filename title & album matching.
        Never splits leftover tracks piecemeal across providers; sends the full folder to the next
        provider until a complete, close-track-count, native-script album is confirmed.
        """
        self.refine_folder_hints(folder_hints)
        state = FolderLookupState(folder_script=detect_folder_script_hint(folder_hints))

        for provider in self.cfg.providers:
            if state.finalized:
                break
            matched = self.lookup_folder_tracks_provider(provider, folder_hints)
            self.update_folder_lookup_state(state, provider, matched, len(folder_hints))

        return self.finalize_folder_lookup_state(folder_hints, state)

    def lookup_disc_image(self, hint: TrackHints) -> TrackLookupResult:
        """Resolve album-level metadata (artist, album, date, disc) for an SACD .iso disc image."""
        album_hint = hint.album or hint.title
        if not album_hint:
            return TrackLookupResult(
                provider="not_found",
                detail=f"no album hint for disc image (hints: {hint.summary()})",
            )

        state = FolderLookupState(folder_script=detect_folder_script_hint([hint]))
        for provider in self.cfg.providers:
            if state.finalized:
                break
            res = self.lookup_disc_image_provider(provider, hint)
            if res is not None:
                self.update_folder_lookup_state(state, provider, {hint.source: res}, 1)

        return self.finalize_folder_lookup_state([hint], state, is_disc_image=True)[hint.source]

    def _lookup_disc_image_musicbrainz(
        self, hint: TrackHints, album_hint: str, artist_hint: str | None
    ) -> TrackLookupResult | None:
        release = self._search_best_mb_release(
            album=album_hint,
            artist=artist_hint,
            date_hint=hint.date,
            expected_track_count=0,
        )
        if release is None:
            return None
        rel_id = str(release.get("id") or "")
        rel_title = strip_album_release_type(str(release.get("title") or "").strip())
        rel_date = str(release.get("date") or "").strip()
        rel_ac = release.get("artist-credit") or []
        rel_aa, rel_ar_en, jp_st, jp_dt = self._format_mb_artist_credit(rel_ac)
        tags: dict[str, list[str]] = {}
        if rel_title:
            tags["ALBUM"] = [rel_title]
        if rel_aa:
            tags["ALBUMARTIST"] = [rel_aa]
        if rel_ar_en:
            tags["ARTIST"] = [rel_ar_en]
        if rel_date:
            tags["DATE"] = [rel_date]
        media = release.get("media") or []
        if media:
            tags["DISCTOTAL"] = [str(len(media))]
        if hint.disc_num is not None:
            tags["DISCNUMBER"] = [str(hint.disc_num)]
        if rel_id:
            tags["MUSICBRAINZ_ALBUMID"] = [rel_id]
        if "ALBUM" in tags and ("ALBUMARTIST" in tags or "ARTIST" in tags):
            return TrackLookupResult(
                provider="musicbrainz",
                tags=tags,
                score=0.9,
                release_id=rel_id,
                detail=f"MusicBrainz release {rel_id} (disc image)",
                jp_artist_status=jp_st,
                jp_artist_detail=jp_dt,
            )
        return None

    def _lookup_disc_image_itunes(
        self, hint: TrackHints, album_hint: str, artist_hint: str | None
    ) -> TrackLookupResult | None:
        countries = self._ordered_itunes_countries([hint])
        provisional: TrackLookupResult | None = None
        for country in countries:
            best = self._search_best_itunes_album(
                album=album_hint,
                artist=artist_hint,
                date_hint=hint.date,
                expected_track_count=0,
                country=country,
            )
            if best is None:
                continue
            col_id = str(best.get("collectionId") or "")
            raw_album = _strip_itunes_suffix(str(best.get("collectionName") or "").strip())
            raw_artist = str(best.get("artistName") or "").strip()
            raw_date = str(best.get("releaseDate") or "").strip()[:10]
            artist_id = str(best.get("artistId") or "") or None
            if not raw_album or not raw_artist:
                continue
            aa, ar, jp_st, jp_dt = self._resolve_itunes_artist_names(raw_artist, artist_id, country)
            tags: dict[str, list[str]] = {
                "ALBUM": [raw_album],
                "ALBUMARTIST": [aa],
                "ARTIST": [ar],
            }
            if raw_date:
                tags["DATE"] = [raw_date]
            if hint.disc_num is not None:
                tags["DISCNUMBER"] = [str(hint.disc_num)]
            res = TrackLookupResult(
                provider="itunes",
                tags=tags,
                score=0.9,
                release_id=col_id,
                detail=f"iTunes({country}) album {col_id} (disc image)",
                jp_artist_status=jp_st,
                jp_artist_detail=jp_dt,
            )
            if _result_has_jp_original(res) or _result_has_hangul(res) or not self.cfg.prefer_japanese_script:
                return res
            if provisional is None:
                provisional = res
        return provisional

    def _lookup_disc_image_discogs(
        self, hint: TrackHints, album_hint: str, artist_hint: str | None
    ) -> TrackLookupResult | None:
        params: dict[str, str] = {"type": "release", "release_title": album_hint, "per_page": "5"}
        if artist_hint:
            params["artist"] = artist_hint
        url = f"{self.DISCOGS_BASE}/database/search?{urllib.parse.urlencode(params)}"
        data = self._get_json("discogs", url, extra_headers=self._discogs_headers())
        results = (data or {}).get("results") or []
        if not results:
            return None
        best = max(
            results,
            key=lambda it: (
                (25.0 if self.cfg.prefer_japanese_script and has_japanese_script(str(it.get("title") or "")) else 0.0)
                + (15.0 if self.cfg.prefer_japanese_script and str(it.get("country") or "").lower() == "japan" else 0.0)
                + _similarity(f"{artist_hint or ''} {album_hint}".strip(), str(it.get("title") or "")) * 100.0
            ),
        )
        rel_id = best.get("id")
        if not rel_id:
            return None
        detail = self._get_json(
            "discogs", f"{self.DISCOGS_BASE}/releases/{rel_id}", extra_headers=self._discogs_headers()
        )
        if not detail:
            return None
        rel_title = strip_album_release_type(str(detail.get("title") or "").strip())
        rel_date = str(detail.get("released") or detail.get("year") or "").strip()
        artists_raw = detail.get("artists") or []
        raw_artist = ", ".join(
            re.sub(r"\s*\(\d+\)\s*$", "", str(a.get("name") or "")).strip()
            for a in artists_raw
            if a.get("name")
        ).strip()
        if not rel_title or not raw_artist:
            return None
        aa, ar, jp_st, jp_dt = raw_artist, raw_artist, "not_applicable", ""
        if self.cfg.normalize_japanese_artist:
            upd, jp_st, jp_dt = self.apply_japanese_artist_rule(
                {"ALBUMARTIST": [raw_artist], "ARTIST": [raw_artist]}
            )
            aa = extract_first(upd, "ALBUMARTIST") or raw_artist
            ar = extract_first(upd, "ARTIST") or raw_artist
        tags: dict[str, list[str]] = {"ALBUM": [rel_title], "ALBUMARTIST": [aa], "ARTIST": [ar]}
        if rel_date:
            tags["DATE"] = [rel_date]
        if hint.disc_num is not None:
            tags["DISCNUMBER"] = [str(hint.disc_num)]
        return TrackLookupResult(
            provider="discogs",
            tags=tags,
            score=0.85,
            release_id=str(rel_id),
            detail=f"Discogs release {rel_id} (disc image)",
            jp_artist_status=jp_st,
            jp_artist_detail=jp_dt,
        )

    # --- iTunes (Apple Music) provider ---

    def _ordered_itunes_countries(self, hints_list: list[TrackHints]) -> list[str]:
        countries = [c.upper() for c in self.cfg.itunes_countries if c.strip()] or ["JP", "KR"]
        folder_script = detect_folder_script_hint(hints_list)
        if folder_script == "kr" and "KR" in countries:
            # Never query the JP storefront for Korean Hangul folders (prevents JP katakana localizations)
            return ["KR"]
        if folder_script == "jp" and "JP" in countries:
            return ["JP"]
        return countries

    def _itunes_lookup_us_artist_name(self, artist_id: str) -> str | None:
        if artist_id in self._itunes_artist_us_cache:
            return self._itunes_artist_us_cache[artist_id]
        url = f"{self.ITUNES_BASE}/lookup?id={urllib.parse.quote(artist_id)}&country=US&lang=en_us"
        data = self._get_json("itunes", url)
        results = (data or {}).get("results") or []
        us_name: str | None = None
        if results:
            cand = str(results[0].get("artistName") or "").strip()
            if cand and is_latin_only(cand):
                us_name = cand
        self._itunes_artist_us_cache[artist_id] = us_name
        return us_name

    def _resolve_itunes_artist_names(
        self,
        raw_artist: str,
        artist_id: str | None,
        country: str,
    ) -> tuple[str, str, str, str]:
        """Resolve (ALBUMARTIST, ARTIST, jp_status, jp_detail) for an iTunes result.

        Uses MusicBrainz Japanese artist aliases first, falling back to Apple Music US storefront
        for the same artistId when a Japanese artist isn't resolved via MusicBrainz.
        """
        if not self.cfg.normalize_japanese_artist or not raw_artist:
            return raw_artist, raw_artist, "not_applicable", ""

        if has_hangul(raw_artist):
            return raw_artist, raw_artist, "not_applicable", "Korean Hangul artist"

        base = {"ALBUMARTIST": [raw_artist], "ARTIST": [raw_artist]}
        upd, jp_st, jp_dt = self.apply_japanese_artist_rule(base)
        aa = extract_first(upd, "ALBUMARTIST") or raw_artist
        ar = extract_first(upd, "ARTIST") or raw_artist

        # Fallback: if Japanese script artist wasn't resolved via MusicBrainz, query iTunes US storefront by artistId
        if (
            jp_st == "unresolved"
            and artist_id
            and country == "JP"
            and has_japanese_script(raw_artist)
            and not is_latin_only(ar)
        ):
            us_name = self._itunes_lookup_us_artist_name(artist_id)
            if us_name:
                return (
                    raw_artist,
                    us_name,
                    "applied",
                    f"ALBUMARTIST={raw_artist!r}, ARTIST={us_name!r} (via iTunes US)",
                )

        return aa, ar, jp_st, jp_dt

    def _search_itunes_album_candidates(
        self,
        album: str,
        artist: str | None,
        date_hint: str | None,
        expected_track_count: int,
        country: str,
        max_candidates: int = 3,
    ) -> list[dict[str, Any]]:
        """Search iTunes albums and return top candidates ranked by track-count proximity FIRST, then album/artist fit."""
        lang = _ITUNES_LANG_MAP.get(country, "en_us")
        term = f"{artist} {album}".strip() if artist else album
        params = urllib.parse.urlencode(
            {
                "term": term,
                "media": "music",
                "entity": "album",
                "country": country,
                "lang": lang,
                "limit": "25",
            }
        )
        data = self._get_json("itunes", f"{self.ITUNES_BASE}/search?{params}")
        results = [
            r for r in ((data or {}).get("results") or []) if r.get("wrapperType") == "collection"
        ]
        # Retry with album-only term if artist+album returned nothing
        if not results and artist:
            params2 = urllib.parse.urlencode(
                {
                    "term": album,
                    "media": "music",
                    "entity": "album",
                    "country": country,
                    "lang": lang,
                    "limit": "25",
                }
            )
            data = self._get_json("itunes", f"{self.ITUNES_BASE}/search?{params2}")
            results = [
                r
                for r in ((data or {}).get("results") or [])
                if r.get("wrapperType") == "collection"
            ]
        if not results:
            return []

        exp_year = _extract_year_int(date_hint)
        scored: list[tuple[float, float, dict[str, Any]]] = []
        for item in results:
            col_name = _strip_itunes_suffix(str(item.get("collectionName") or ""))
            art_name = str(item.get("artistName") or "")
            genre = str(item.get("primaryGenreName") or "")
            is_kpop = _is_kpop_genre(genre)
            cand_year = _extract_year_int(str(item.get("releaseDate") or "")[:10])
            if exp_year is not None and cand_year is not None and abs(cand_year - exp_year) > 1:
                # Reject albums from a completely different era/year right away
                continue
            # Never match a Hangul artist to a Japanese-script artist
            if artist and has_hangul(artist) and has_japanese_script(art_name):
                continue

            alb_sim = _similarity(album, col_name)
            art_sim = _similarity(artist, art_name) if artist else 0.7
            # Allow matching Latin/romanized artist against JP/KR native artist (or Hangul artist against EN on KR)
            if artist and (
                (has_japanese_script(art_name) and is_latin_only(artist))
                or (has_hangul(art_name) and is_latin_only(artist))
                or (country == "KR" and has_hangul(artist) and is_latin_only(art_name))
            ):
                base_sim = alb_sim * 0.85 + max(art_sim, 0.5) * 0.15
            else:
                base_sim = alb_sim * 0.7 + art_sim * 0.3

            if base_sim < self.cfg.min_match_score:
                continue

            tc = int(item.get("trackCount") or 0)
            prox = track_count_proximity_score(tc, expected_track_count) if expected_track_count > 0 else 0.5
            # Weight total track-count proximity FIRST alongside album/artist similarity
            total = (prox * 0.55 + base_sim * 0.45) if expected_track_count > 0 else base_sim
            if country == "KR":
                if has_hangul(col_name) or has_hangul(art_name):
                    total += 0.22
                if has_kana(col_name) or has_kana(art_name) or has_japanese_script(art_name):
                    total -= 0.30
            elif country == "JP":
                if is_kpop:
                    # Never prefer Japanese katakana localization for a K-Pop release
                    if has_kana(col_name) or has_kana(art_name):
                        total -= 0.20
                elif self.cfg.prefer_japanese_script and (
                    has_japanese_script(col_name) or has_japanese_script(art_name)
                ):
                    total += 0.18
            if exp_year is not None and cand_year is not None and abs(cand_year - exp_year) <= 1:
                total += 0.12
            scored.append((total, base_sim, item))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [item for _, _, item in scored[:max_candidates]]

    def _search_best_itunes_album(
        self,
        album: str,
        artist: str | None,
        date_hint: str | None,
        expected_track_count: int,
        country: str,
    ) -> dict[str, Any] | None:
        cands = self._search_itunes_album_candidates(
            album=album,
            artist=artist,
            date_hint=date_hint,
            expected_track_count=expected_track_count,
            country=country,
            max_candidates=1,
        )
        return cands[0] if cands else None

    def _fetch_itunes_collection_tracks(self, collection_id: str, country: str) -> list[dict[str, Any]]:
        cache_key = (country, collection_id)
        if cache_key in self._itunes_collection_cache:
            return self._itunes_collection_cache[cache_key]
        lang = _ITUNES_LANG_MAP.get(country, "en_us")
        params = urllib.parse.urlencode(
            {"id": collection_id, "entity": "song", "country": country, "lang": lang, "limit": "200"}
        )
        data = self._get_json("itunes", f"{self.ITUNES_BASE}/lookup?{params}")
        tracks = [
            r
            for r in ((data or {}).get("results") or [])
            if r.get("wrapperType") == "track" and r.get("kind", "song") == "song"
        ]
        self._itunes_collection_cache[cache_key] = tracks
        return tracks

    def _lookup_folder_itunes(
        self,
        hints_list: list[TrackHints],
        *,
        on_track_progress: Callable[[Path, str], None] | None = None,
    ) -> dict[Path, TrackLookupResult]:
        """Match the entire folder against the closest-track-count iTunes album (no piecemeal track splitting)."""
        folder_script = detect_folder_script_hint(hints_list)
        countries = self._ordered_itunes_countries(hints_list)
        album_hint = next((h.album for h in hints_list if h.album), None)
        artist_hint = next(
            (h.albumartist or h.artist for h in hints_list if (h.albumartist or h.artist)), None
        )
        date_hint = next((h.date for h in hints_list if h.date), None)
        total_tracks = len(hints_list)

        best_matched: dict[Path, TrackLookupResult] = {}
        best_rank = (0, 0, 0.0, -1, 0.0)

        def _consider(cand_matched: dict[Path, TrackLookupResult]) -> bool:
            nonlocal best_matched, best_rank
            if not cand_matched:
                return False
            ok, reason = verify_album_match_against_hints(
                hints_list, cand_matched, folder_script=folder_script
            )
            if not ok:
                logger.debug("iTunes candidate rejected (%s)", reason)
                return False
            rank = self._album_match_rank(cand_matched, total_tracks, folder_script=folder_script)
            if rank > best_rank:
                best_matched = cand_matched
                best_rank = rank
            # Stop early when we have a complete, clean, native-script, exact-or-±1 track-count album!
            alb_cnt = max((r.album_track_count for r in best_matched.values()), default=0)
            is_kpop_res = any(
                _is_kpop_genre(extract_first(r.tags, "GENRE")) for r in best_matched.values()
            )
            native_ok = (best_rank[3] >= 2) if (folder_script == "kr" or is_kpop_res) else (best_rank[3] >= 1)
            return (
                best_rank[0] == 1
                and len(best_matched) == total_tracks
                and native_ok
                and (alb_cnt == 0 or abs(alb_cnt - total_tracks) <= 1)
            )

        # 1. Album-level search prioritizing closest total track count first, then album/title match
        if album_hint:
            for country in countries:
                candidates = self._search_itunes_album_candidates(
                    album=album_hint,
                    artist=artist_hint,
                    date_hint=date_hint,
                    expected_track_count=total_tracks,
                    country=country,
                    max_candidates=3,
                )
                done = False
                for alb_obj in candidates:
                    col_id = str(alb_obj.get("collectionId") or "")
                    if not col_id:
                        continue
                    tracks = self._fetch_itunes_collection_tracks(col_id, country)
                    if not tracks:
                        continue
                    matched = self._match_hints_to_itunes_tracks(
                        hints_list, alb_obj, tracks, country, total_folder_tracks=total_tracks
                    )
                    if _consider(matched):
                        done = True
                        break
                if done:
                    break

        # 2. If album hint was missing or didn't match the full folder, discover candidate ALBUMS
        #    from filename titles and pick the candidate album whose total track count is closest.
        if len(best_matched) < total_tracks and total_tracks >= 2:
            discovered = self._discover_itunes_album_from_filenames(
                hints_list, countries, total_folder_tracks=total_tracks
            )
            _consider(discovered)

        # 3. Single-file folder (1 track only): fall back to song search if album search missed
        if not best_matched and total_tracks == 1 and hints_list[0].candidate_titles():
            song_res = self._lookup_single_itunes_song(hints_list[0], countries)
            if song_res is not None:
                _consider({hints_list[0].source: song_res})

        if on_track_progress is not None:
            for h in hints_list:
                on_track_progress(h.source, h.source.name)

        return best_matched

    def _discover_itunes_album_from_filenames(
        self,
        folder_hints: list[TrackHints],
        countries: list[str],
        total_folder_tracks: int,
    ) -> dict[Path, TrackLookupResult]:
        """Discover candidate iTunes albums from filename track titles and rank by closest total track count."""
        folder_script = detect_folder_script_hint(folder_hints)
        titled = [h for h in folder_hints if h.candidate_titles()]
        if not titled:
            return {}
        seed = titled[0]
        terms = self._build_itunes_song_terms(seed)
        if not terms:
            return {}

        best_matched: dict[Path, TrackLookupResult] = {}
        best_rank = (0, 0, 0.0, -1, 0.0)

        for country in countries:
            lang = _ITUNES_LANG_MAP.get(country, "en_us")
            songs: list[dict[str, Any]] = []
            for term in terms:
                params = urllib.parse.urlencode(
                    {
                        "term": term,
                        "media": "music",
                        "entity": "song",
                        "country": country,
                        "lang": lang,
                        "limit": "15",
                    }
                )
                data = self._get_json("itunes", f"{self.ITUNES_BASE}/search?{params}")
                songs = [
                    r
                    for r in ((data or {}).get("results") or [])
                    if r.get("wrapperType") == "track" and r.get("collectionId")
                ]
                if songs:
                    break
            if not songs:
                continue

            # Deduplicate candidate collections and rank by track-count proximity FIRST!
            cand_albums: dict[str, tuple[float, dict[str, Any]]] = {}
            for song in songs:
                sim = self._best_title_similarity(seed, str(song.get("trackName") or ""))
                if sim < self.cfg.min_match_score:
                    continue
                cid = str(song.get("collectionId") or "")
                if not cid:
                    continue
                tc = int(song.get("trackCount") or 0)
                prox = track_count_proximity_score(tc, total_folder_tracks)
                score = prox * 0.65 + sim * 0.35
                if cid not in cand_albums or score > cand_albums[cid][0]:
                    cand_albums[cid] = (score, song)

            ranked_cids = sorted(cand_albums.items(), key=lambda kv: kv[1][0], reverse=True)
            for cid, (_, song) in ranked_cids[:3]:
                col_tracks = self._fetch_itunes_collection_tracks(cid, country)
                if not col_tracks:
                    continue
                album_obj = {
                    "collectionId": cid,
                    "collectionName": song.get("collectionName") or "",
                    "artistName": song.get("collectionArtistName") or song.get("artistName") or "",
                    "artistId": song.get("artistId") or "",
                    "releaseDate": song.get("releaseDate") or "",
                    "primaryGenreName": song.get("primaryGenreName") or "",
                }
                matched = self._match_hints_to_itunes_tracks(
                    folder_hints, album_obj, col_tracks, country, total_folder_tracks=total_folder_tracks
                )
                if len(matched) >= 2:
                    ok, _ = verify_album_match_against_hints(
                        folder_hints, matched, folder_script=folder_script
                    )
                    if not ok:
                        continue
                    rank = self._album_match_rank(
                        matched, total_folder_tracks, folder_script=folder_script
                    )
                    if rank > best_rank:
                        best_matched = matched
                        best_rank = rank
            native_ok = (best_rank[3] >= 2) if folder_script == "kr" else (best_rank[3] >= 1)
            if best_rank[0] == 1 and len(best_matched) == total_folder_tracks and native_ok:
                break

        return best_matched

    def _match_hints_to_itunes_tracks(
        self,
        hints_list: list[TrackHints],
        album_obj: dict[str, Any],
        tracks: list[dict[str, Any]],
        country: str,
        total_folder_tracks: int,
    ) -> dict[Path, TrackLookupResult]:
        col_id = str(album_obj.get("collectionId") or "")
        alb_title = _strip_itunes_suffix(str(album_obj.get("collectionName") or "").strip())
        alb_artist_raw = str(album_obj.get("artistName") or "").strip()
        alb_artist_id = str(album_obj.get("artistId") or "") or None
        alb_date = str(album_obj.get("releaseDate") or "").strip()[:10]
        alb_genre = str(album_obj.get("primaryGenreName") or "").strip()
        album_track_count = len(tracks)

        rel_aa, rel_ar_en, rel_jp_st, rel_jp_dt = self._resolve_itunes_artist_names(
            alb_artist_raw, alb_artist_id, country
        )

        matched: dict[Path, TrackLookupResult] = {}
        used: set[int] = set()

        for hint in hints_list:
            best_idx: int | None = None
            best_score = 0.0
            for idx, tr in enumerate(tracks):
                if idx in used:
                    continue
                tr_title = str(tr.get("trackName") or "").strip()
                tr_num = int(tr.get("trackNumber") or 0)
                d_num = int(tr.get("discNumber") or 1)
                title_sim = self._best_title_similarity(hint, tr_title)
                pos_match = (
                    hint.track_num is not None
                    and hint.track_num == tr_num
                    and (hint.disc_num is None or hint.disc_num == d_num)
                )
                cross_script_title = bool(
                    hint.title and tr_title and _script_family(hint.title) != _script_family(tr_title)
                )

                if pos_match and title_sim >= 0.45:
                    score = 0.7 + 0.3 * title_sim
                elif pos_match and not hint.title:
                    score = 0.78
                elif pos_match and total_folder_tracks == len(tracks) and (cross_script_title or title_sim >= 0.35):
                    score = 0.75 + 0.25 * title_sim
                elif title_sim >= self.cfg.min_match_score:
                    score = title_sim
                else:
                    score = 0.0

                if score > best_score:
                    best_score = score
                    best_idx = idx

            if best_idx is None or best_score < self.cfg.min_match_score:
                continue

            used.add(best_idx)
            tr = tracks[best_idx]
            tr_title = str(tr.get("trackName") or "").strip()
            tr_artist_raw = str(tr.get("artistName") or alb_artist_raw).strip()
            tr_artist_id = str(tr.get("artistId") or alb_artist_id or "") or None
            tr_num = int(tr.get("trackNumber") or 0)
            tr_tot = int(tr.get("trackCount") or 0)
            d_num = int(tr.get("discNumber") or 1)
            d_tot = int(tr.get("discCount") or 1)
            tr_date = str(tr.get("releaseDate") or alb_date).strip()[:10]
            tr_genre = str(tr.get("primaryGenreName") or alb_genre).strip()

            if _norm_compare(tr_artist_raw) == _norm_compare(alb_artist_raw):
                tr_aa, tr_ar_en, jp_st, jp_dt = rel_aa, rel_ar_en, rel_jp_st, rel_jp_dt
            else:
                tr_aa, tr_ar_en, jp_st, jp_dt = self._resolve_itunes_artist_names(
                    tr_artist_raw, tr_artist_id, country
                )

            tags: dict[str, list[str]] = {}
            if tr_title:
                tags["TITLE"] = [tr_title]
            if alb_title:
                tags["ALBUM"] = [alb_title]
            if rel_aa or tr_aa:
                tags["ALBUMARTIST"] = [rel_aa or tr_aa]
            if tr_ar_en or rel_ar_en:
                tags["ARTIST"] = [tr_ar_en or rel_ar_en]
            if tr_date:
                tags["DATE"] = [tr_date]
            if tr_num > 0:
                tags["TRACKNUMBER"] = [str(tr_num)]
            if tr_tot > 0:
                tags["TRACKTOTAL"] = [str(tr_tot)]
            if d_num > 0:
                tags["DISCNUMBER"] = [str(d_num)]
            if d_tot > 0:
                tags["DISCTOTAL"] = [str(d_tot)]
            if tr_genre:
                tags["GENRE"] = [tr_genre]

            matched[hint.source] = TrackLookupResult(
                provider="itunes",
                tags=tags,
                score=round(best_score, 3),
                release_id=col_id,
                detail=f"iTunes({country}) collection {col_id} ({album_track_count}tr, score={best_score:.2f})",
                jp_artist_status=jp_st,
                jp_artist_detail=jp_dt,
                album_track_count=album_track_count,
            )

        return matched

    def _lookup_single_itunes_song(
        self, hint: TrackHints, countries: list[str]
    ) -> TrackLookupResult | None:
        terms = self._build_itunes_song_terms(hint)
        if not terms:
            return None
        provisional: TrackLookupResult | None = None

        for country in countries:
            lang = _ITUNES_LANG_MAP.get(country, "en_us")
            songs: list[dict[str, Any]] = []
            for term in terms:
                params = urllib.parse.urlencode(
                    {
                        "term": term,
                        "media": "music",
                        "entity": "song",
                        "country": country,
                        "lang": lang,
                        "limit": "5",
                    }
                )
                data = self._get_json("itunes", f"{self.ITUNES_BASE}/search?{params}")
                songs = [
                    r
                    for r in ((data or {}).get("results") or [])
                    if r.get("wrapperType") == "track"
                ]
                if songs:
                    break
            if not songs:
                continue

            def _score_song(s: dict[str, Any]) -> float:
                tr_name = str(s.get("trackName") or "")
                art_name = str(s.get("artistName") or "")
                col_name = _strip_itunes_suffix(str(s.get("collectionName") or ""))
                base = self._best_title_similarity(hint, tr_name)
                if not hint.from_clean_tags and hint.filename_segments:
                    if any(_similarity(seg, art_name) >= 0.7 for seg in hint.filename_segments):
                        base += 0.15
                    if any(_similarity(seg, col_name) >= 0.7 for seg in hint.filename_segments):
                        base += 0.10
                if self.cfg.prefer_japanese_script and has_japanese_script(tr_name):
                    base += 0.2
                return base

            best = max(songs, key=_score_song)
            sim = self._best_title_similarity(hint, str(best.get("trackName") or ""))
            if sim < self.cfg.min_match_score:
                continue

            tr_title = str(best.get("trackName") or "").strip()
            alb_title = _strip_itunes_suffix(str(best.get("collectionName") or "").strip())
            art_raw = str(best.get("artistName") or "").strip()
            art_id = str(best.get("artistId") or "") or None
            tr_date = str(best.get("releaseDate") or "").strip()[:10]
            tr_num = int(best.get("trackNumber") or hint.track_num or 0)
            tr_tot = int(best.get("trackCount") or 0)
            d_num = int(best.get("discNumber") or 1)
            d_tot = int(best.get("discCount") or 1)
            if not tr_title or not alb_title or not art_raw or tr_num <= 0:
                continue

            aa, ar_en, jp_st, jp_dt = self._resolve_itunes_artist_names(art_raw, art_id, country)
            tags: dict[str, list[str]] = {
                "TITLE": [tr_title],
                "ALBUM": [alb_title],
                "ALBUMARTIST": [aa],
                "ARTIST": [ar_en],
                "TRACKNUMBER": [str(tr_num)],
                "DISCNUMBER": [str(d_num)],
                "DISCTOTAL": [str(d_tot)],
            }
            if tr_tot > 0:
                tags["TRACKTOTAL"] = [str(tr_tot)]
            if tr_date:
                tags["DATE"] = [tr_date]
            if best.get("primaryGenreName"):
                tags["GENRE"] = [str(best["primaryGenreName"]).strip()]

            res = TrackLookupResult(
                provider="itunes",
                tags=tags,
                score=round(sim, 3),
                release_id=str(best.get("collectionId") or ""),
                detail=f"iTunes({country}) track {best.get('trackId')} (score={sim:.2f})",
                jp_artist_status=jp_st,
                jp_artist_detail=jp_dt,
                album_track_count=tr_tot,
            )
            if not self.cfg.prefer_japanese_script or _result_has_jp_original(res) or _result_has_hangul(res):
                return res
            if provisional is None:
                provisional = res

        return provisional

    # --- MusicBrainz provider ---

    def _fetch_mb_release_detail(self, mbid: str) -> dict[str, Any] | None:
        if not mbid:
            return None
        if mbid in self._mb_release_cache:
            return self._mb_release_cache[mbid]
        detail_url = (
            f"{self.MB_BASE}/release/{urllib.parse.quote(mbid)}"
            "?inc=recordings+artist-credits&fmt=json"
        )
        detail = self._get_json("musicbrainz", detail_url)
        self._mb_release_cache[mbid] = detail
        return detail

    def _lookup_folder_musicbrainz(
        self,
        hints_list: list[TrackHints],
        *,
        on_track_progress: Callable[[Path, str], None] | None = None,
    ) -> dict[Path, TrackLookupResult]:
        """Match the entire folder against the closest-track-count MusicBrainz release (no piecemeal track splitting)."""
        folder_script = detect_folder_script_hint(hints_list)
        total_tracks = len(hints_list)
        album_hint = next((h.album for h in hints_list if h.album), None)
        artist_hint = next(
            (h.albumartist or h.artist for h in hints_list if (h.albumartist or h.artist)), None
        )
        date_hint = next((h.date for h in hints_list if h.date), None)

        best_matched: dict[Path, TrackLookupResult] = {}
        best_rank = (0, 0, 0.0, -1, 0.0)

        def _consider(cand_matched: dict[Path, TrackLookupResult]) -> bool:
            nonlocal best_matched, best_rank
            if not cand_matched:
                return False
            ok, reason = verify_album_match_against_hints(
                hints_list, cand_matched, folder_script=folder_script
            )
            if not ok:
                logger.debug("MusicBrainz candidate rejected (%s)", reason)
                return False
            rank = self._album_match_rank(cand_matched, total_tracks, folder_script=folder_script)
            if rank > best_rank:
                best_matched = cand_matched
                best_rank = rank
            alb_cnt = max((r.album_track_count for r in best_matched.values()), default=0)
            native_ok = (best_rank[3] >= 2) if folder_script == "kr" else (best_rank[3] >= 1)
            return (
                best_rank[0] == 1
                and len(best_matched) == total_tracks
                and native_ok
                and (alb_cnt == 0 or abs(alb_cnt - total_tracks) <= 1)
            )

        done = False

        # 1. Release-level search prioritizing closest total track count first, then album/title match
        if album_hint:
            candidates = self._search_mb_release_candidates(
                album=album_hint,
                artist=artist_hint,
                date_hint=date_hint,
                expected_track_count=total_tracks,
                max_candidates=3,
                folder_script=folder_script,
            )
            for release in candidates:
                cand_matched = self._match_hints_to_mb_release(
                    hints_list, release, folder_script=folder_script
                )
                if _consider(cand_matched):
                    done = True
                    break

        # 2. Whole-album discovery via filename/track titles when album search missed or was incomplete
        if not done and (len(best_matched) < total_tracks or best_rank[2] < 0.7):
            disc_matched = self._discover_mb_release_from_filenames(
                hints_list, total_tracks, folder_script=folder_script
            )
            if _consider(disc_matched):
                done = True

        # 3. Single-recording fallback ONLY for single-track folders (N == 1)
        if not done and total_tracks == 1 and not best_matched and hints_list[0].title:
            rec_res = self._lookup_single_mb_recording(hints_list[0])
            if rec_res is not None:
                _consider({hints_list[0].source: rec_res})

        if on_track_progress is not None:
            for h in hints_list:
                on_track_progress(h.source, h.source.name)

        return best_matched

    def _search_mb_release_candidates(
        self,
        album: str,
        artist: str | None,
        date_hint: str | None,
        expected_track_count: int,
        max_candidates: int = 3,
        folder_script: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search MusicBrainz releases and return top candidates ranked by track-count proximity FIRST."""
        query_parts = [f'release:"{album}"']
        if artist:
            query_parts.append(f'artist:"{artist}"')
        q = urllib.parse.quote(" AND ".join(query_parts))
        url = f"{self.MB_BASE}/release/?query={q}&fmt=json&limit=25"
        data = self._get_json("musicbrainz", url)
        releases = (data or {}).get("releases") or []

        # Retry with release-only query if artist+release returned nothing
        if not releases and artist:
            q2 = urllib.parse.quote(f'release:"{album}"')
            data = self._get_json("musicbrainz", f"{self.MB_BASE}/release/?query={q2}&fmt=json&limit=25")
            releases = (data or {}).get("releases") or []

        if not releases:
            return []

        hint_has_kr = (
            folder_script == "kr"
            or has_hangul(album)
            or (artist is not None and has_hangul(artist))
        )
        hint_has_jp = (not hint_has_kr) and (
            folder_script == "jp"
            or has_japanese_script(album)
            or (artist is not None and has_japanese_script(artist))
        )
        any_kr_candidate = any(
            str((r.get("text-representation") or {}).get("script") or "") == "Kore"
            or str(r.get("country") or "").upper() == "KR"
            or has_hangul(str(r.get("title") or ""))
            for r in releases
        )
        any_jp_candidate = (not hint_has_kr) and any(
            str((r.get("text-representation") or {}).get("script") or "") == "Jpan"
            or str(r.get("country") or "").upper() == "JP"
            or has_japanese_script(str(r.get("title") or ""))
            for r in releases
        )

        min_raw = self.cfg.min_match_score * 100.0
        exp_year = _extract_year_int(date_hint)

        def _is_eligible(rel: dict[str, Any]) -> bool:
            if float(rel.get("score") or 0) < min_raw or not rel.get("id"):
                return False
            cand_year = _extract_year_int(str(rel.get("date") or ""))
            if exp_year is not None and cand_year is not None and abs(cand_year - exp_year) > 1:
                return False
            if hint_has_kr:
                title = str(rel.get("title") or "")
                country = str(rel.get("country") or "").upper()
                script = str((rel.get("text-representation") or {}).get("script") or "")
                ac_names = " ".join(str(ac.get("name") or "") for ac in (rel.get("artist-credit") or []))
                if (
                    country == "JP"
                    or script == "Jpan"
                    or has_kana(title)
                    or has_kana(ac_names)
                    or has_japanese_script(ac_names)
                ):
                    return False
            return True

        def _score_release(rel: dict[str, Any]) -> float:
            base = float(rel.get("score") or 0)
            title = str(rel.get("title") or "")
            country = str(rel.get("country") or "").upper()
            script = str((rel.get("text-representation") or {}).get("script") or "")
            ac_names = " ".join(str(ac.get("name") or "") for ac in (rel.get("artist-credit") or []))

            track_count = int(rel.get("track-count") or 0)
            if track_count <= 0:
                media = rel.get("media") or []
                track_count = sum(int(m.get("track-count") or 0) for m in media)

            if expected_track_count > 0:
                prox = track_count_proximity_score(track_count, expected_track_count)
                # Weight total track-count proximity FIRST alongside search relevance score
                score = prox * 65.0 + base * 0.35
            else:
                score = base

            bonus = 0.0
            if hint_has_kr:
                # Korean folder: strongly prefer KR / Hangul releases and penalize JP editions
                if script == "Kore" or has_hangul(title) or has_hangul(ac_names):
                    bonus += 25.0
                if country == "KR":
                    bonus += 15.0
                if script == "Jpan" or has_kana(title) or has_kana(ac_names) or has_japanese_script(ac_names):
                    bonus -= 40.0
                if country == "JP":
                    bonus -= 25.0
            elif any_kr_candidate and not hint_has_jp:
                # English/romanized hints with a Korean release available: prefer KR over JP localization
                if script == "Kore" or has_hangul(title) or has_hangul(ac_names):
                    bonus += 22.0
                if country == "KR":
                    bonus += 14.0
                if country == "JP" or has_kana(title) or has_kana(ac_names):
                    bonus -= 18.0
            elif self.cfg.prefer_japanese_script and (hint_has_jp or any_jp_candidate):
                if script == "Jpan" or has_japanese_script(title) or has_japanese_script(ac_names):
                    bonus += 20.0
                if country == "JP":
                    bonus += 12.0
                if script == "Latn" and country != "JP" and not has_japanese_script(title):
                    bonus -= 10.0

            cand_year = _extract_year_int(str(rel.get("date") or ""))
            if exp_year is not None and cand_year is not None and abs(cand_year - exp_year) <= 1:
                bonus += 15.0

            if artist and ac_names:
                sim = _similarity(artist, ac_names)
                bonus += sim * 25.0

            return score + bonus

        eligible = [r for r in releases if _is_eligible(r)]
        if not eligible:
            return []

        ranked = sorted(eligible, key=_score_release, reverse=True)
        details: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for rel in ranked:
            mbid = str(rel.get("id") or "")
            if not mbid or mbid in seen_ids:
                continue
            seen_ids.add(mbid)
            detail = self._fetch_mb_release_detail(mbid)
            if detail is not None:
                details.append(detail)
                if len(details) >= max_candidates:
                    break
        return details

    def _search_best_mb_release(
        self,
        album: str,
        artist: str | None,
        date_hint: str | None,
        expected_track_count: int,
    ) -> dict[str, Any] | None:
        cands = self._search_mb_release_candidates(
            album=album,
            artist=artist,
            date_hint=date_hint,
            expected_track_count=expected_track_count,
            max_candidates=1,
        )
        return cands[0] if cands else None

    def _discover_mb_release_from_filenames(
        self,
        hints_list: list[TrackHints],
        total_folder_tracks: int,
        folder_script: str | None = None,
    ) -> dict[Path, TrackLookupResult]:
        """Discover candidate MusicBrainz releases from filename/track titles, ranking by closest track count FIRST."""
        if folder_script is None:
            folder_script = detect_folder_script_hint(hints_list)
        seed = next((h for h in hints_list if h.candidate_titles()), None)
        if seed is None:
            return {}

        title_cands = seed.candidate_titles()
        artist_q = seed.artist or seed.albumartist
        album_q = seed.album
        candidate_queries: list[list[str]] = []
        seen_q: set[str] = set()

        def _add_q(parts: list[str]) -> None:
            joined = " AND ".join(parts)
            if joined not in seen_q:
                seen_q.add(joined)
                candidate_queries.append(parts)

        primary_title = title_cands[0]
        if artist_q and album_q:
            _add_q([f'recording:"{primary_title}"', f'artist:"{artist_q}"', f'release:"{album_q}"'])
        if artist_q:
            _add_q([f'recording:"{primary_title}"', f'artist:"{artist_q}"'])
        if album_q and not artist_q:
            _add_q([f'recording:"{primary_title}"', f'release:"{album_q}"'])
        _add_q([f'recording:"{primary_title}"'])

        if not seed.from_clean_tags and len(seed.filename_segments) >= 2:
            segs = seed.filename_segments
            for i, title_seg in enumerate(segs):
                others = [segs[j] for j in range(len(segs)) if j != i]
                if others:
                    _add_q([f'recording:"{title_seg}"', f'artist:"{others[0]}"'])
                _add_q([f'recording:"{title_seg}"'])

        recs: list[dict[str, Any]] = []
        for q_parts in candidate_queries:
            q = urllib.parse.quote(" AND ".join(q_parts))
            data = self._get_json("musicbrainz", f"{self.MB_BASE}/recording/?query={q}&fmt=json&limit=15")
            recs = (data or {}).get("recordings") or []
            if recs:
                break
        if not recs:
            return {}

        # Gather unique candidate releases across recordings and rank by track-count proximity FIRST
        cand_releases: dict[str, tuple[float, str]] = {}
        for rec in recs:
            raw_score = float(rec.get("score") or 0) / 100.0
            if raw_score < self.cfg.min_match_score:
                continue
            rec_title = str(rec.get("title") or "")
            t_sim = self._best_title_similarity(seed, rec_title)
            for rel in rec.get("releases") or []:
                rel_id = str(rel.get("id") or "")
                if not rel_id:
                    continue
                rel_tc = int(rel.get("track-count") or 0)
                if rel_tc <= 0:
                    rel_tc = sum(int(m.get("track-count") or 0) for m in (rel.get("media") or []))
                prox = track_count_proximity_score(rel_tc, total_folder_tracks)
                rel_title = str(rel.get("title") or "")
                rel_country = str(rel.get("country") or "").upper()
                sc = prox * 60.0 + max(raw_score, t_sim) * 30.0
                if album_q and _similarity(album_q, rel_title) >= 0.6:
                    sc += 12.0
                if folder_script == "kr":
                    if has_hangul(rel_title):
                        sc += 22.0
                    if rel_country == "KR":
                        sc += 15.0
                    if has_kana(rel_title):
                        sc -= 35.0
                    if rel_country == "JP":
                        sc -= 20.0
                elif self.cfg.prefer_japanese_script:
                    if has_japanese_script(rel_title):
                        sc += 18.0
                    if rel_country == "JP":
                        sc += 10.0
                prev = cand_releases.get(rel_id)
                if prev is None or sc > prev[0]:
                    cand_releases[rel_id] = (sc, rel_id)

        if not cand_releases:
            return {}

        top_rel_ids = [
            rid for _, rid in sorted(cand_releases.values(), key=lambda x: x[0], reverse=True)[:3]
        ]

        best_matched: dict[Path, TrackLookupResult] = {}
        best_rank = (0, 0, 0.0, -1, 0.0)
        for rel_id in top_rel_ids:
            detail = self._fetch_mb_release_detail(rel_id)
            if detail is None:
                continue
            cand_matched = self._match_hints_to_mb_release(
                hints_list, detail, folder_script=folder_script
            )
            if not cand_matched:
                continue
            ok, _ = verify_album_match_against_hints(
                hints_list, cand_matched, folder_script=folder_script
            )
            if not ok:
                continue
            rank = self._album_match_rank(
                cand_matched, total_folder_tracks, folder_script=folder_script
            )
            if rank > best_rank:
                best_matched = cand_matched
                best_rank = rank
            alb_cnt = max((r.album_track_count for r in best_matched.values()), default=0)
            native_ok = (best_rank[3] >= 2) if folder_script == "kr" else (best_rank[3] >= 1)
            if (
                best_rank[0] == 1
                and len(best_matched) == total_folder_tracks
                and native_ok
                and (alb_cnt == 0 or abs(alb_cnt - total_folder_tracks) <= 1)
            ):
                break

        return best_matched

    def _format_mb_artist_credit(
        self,
        artist_credit: list[dict[str, Any]],
        *,
        prefer_korean: bool = False,
    ) -> tuple[str | None, str | None, str, str]:
        """Resolve MusicBrainz artist-credit list into (albumartist, track_artist, jp_status, jp_detail)."""
        if not artist_credit:
            return None, None, "not_applicable", ""

        native_parts: list[str] = []
        english_parts: list[str] = []
        any_jp_applied = False
        any_jp_unresolved = False
        details: list[str] = []

        for entry in artist_credit:
            join = str(entry.get("joinphrase") or "")
            artist_obj = entry.get("artist") or {}
            credit_name = str(entry.get("name") or artist_obj.get("name") or "").strip()
            mbid = artist_obj.get("id")

            if mbid and (self.cfg.normalize_japanese_artist or prefer_korean):
                res = self.resolve_artist_by_mbid(str(mbid))
                if prefer_korean and res.is_korean and res.korean_name and not has_hangul(credit_name):
                    native_parts.append(res.korean_name + join)
                    english_parts.append(res.korean_name + join)
                    continue
                if self.cfg.normalize_japanese_artist and res.is_japanese:
                    nat = res.kanji_name or credit_name
                    eng = res.english_name or credit_name
                    native_parts.append(nat + join)
                    english_parts.append(eng + join)
                    if res.kanji_name and res.english_name:
                        any_jp_applied = True
                        details.append(f"{nat}/{eng}")
                    else:
                        any_jp_unresolved = True
                        details.append(res.detail)
                    continue

            native_parts.append(credit_name + join)
            english_parts.append(credit_name + join)

        albumartist = "".join(native_parts).strip() or None
        track_artist = "".join(english_parts).strip() or None

        if any_jp_applied:
            return albumartist, track_artist, "applied", "; ".join(details)
        if any_jp_unresolved:
            return albumartist, track_artist, "unresolved", "; ".join(details)
        return albumartist, track_artist, "not_applicable", ""

    def _match_hints_to_mb_release(
        self,
        hints_list: list[TrackHints],
        release: dict[str, Any],
        folder_script: str | None = None,
    ) -> dict[Path, TrackLookupResult]:
        media_list = release.get("media") or []
        if not media_list:
            return {}

        prefer_korean = folder_script == "kr"
        disc_total = len(media_list)
        release_title = strip_album_release_type(str(release.get("title") or "").strip())
        release_date = str(release.get("date") or "").strip()
        release_id = str(release.get("id") or "")
        rel_ac = release.get("artist-credit") or []
        rel_aa, rel_ar_en, rel_jp_status, rel_jp_detail = self._format_mb_artist_credit(
            rel_ac, prefer_korean=prefer_korean
        )

        # Flatten all release tracks
        flat_tracks: list[tuple[int, int, int, dict[str, Any]]] = []
        for medium in media_list:
            disc_pos = int(medium.get("position") or 1)
            m_tracks = medium.get("tracks") or []
            track_total = int(medium.get("track-count") or len(m_tracks))
            for tr in m_tracks:
                tr_pos = int(tr.get("position") or 0)
                flat_tracks.append((disc_pos, tr_pos, track_total, tr))

        album_tc = len(flat_tracks)
        matched: dict[Path, TrackLookupResult] = {}
        used_indices: set[int] = set()

        for hint in hints_list:
            best_idx: int | None = None
            best_score = 0.0

            for idx, (disc_pos, tr_pos, _, tr) in enumerate(flat_tracks):
                if idx in used_indices:
                    continue
                tr_title = str(tr.get("title") or (tr.get("recording") or {}).get("title") or "")
                title_sim = self._best_title_similarity(hint, tr_title)

                pos_match = (
                    hint.track_num is not None
                    and hint.track_num == tr_pos
                    and (hint.disc_num is None or hint.disc_num == disc_pos)
                )

                cross_script_title = bool(
                    hint.title and tr_title and _script_family(hint.title) != _script_family(tr_title)
                )

                if pos_match and title_sim >= 0.45:
                    score = 0.7 + 0.3 * title_sim
                elif pos_match and not hint.title:
                    score = 0.78
                elif pos_match and len(hints_list) == album_tc and (cross_script_title or title_sim >= 0.35):
                    # Same track count & exact disc/track position (e.g. English filename vs JP title!)
                    score = 0.75 + 0.25 * title_sim
                elif title_sim >= self.cfg.min_match_score:
                    score = title_sim
                else:
                    score = 0.0

                if score > best_score:
                    best_score = score
                    best_idx = idx

            if best_idx is None or best_score < self.cfg.min_match_score:
                continue

            used_indices.add(best_idx)
            disc_pos, tr_pos, track_total, tr = flat_tracks[best_idx]
            recording = tr.get("recording") or {}
            tr_title = str(tr.get("title") or recording.get("title") or "").strip()

            tr_ac = tr.get("artist-credit") or recording.get("artist-credit") or rel_ac
            tr_aa, tr_ar_en, tr_jp_status, tr_jp_detail = self._format_mb_artist_credit(
                tr_ac, prefer_korean=prefer_korean
            )

            tags: dict[str, list[str]] = {}
            if tr_title:
                tags["TITLE"] = [tr_title]
            if release_title:
                tags["ALBUM"] = [release_title]
            if rel_aa or tr_aa:
                tags["ALBUMARTIST"] = [rel_aa or tr_aa]
            if tr_ar_en or rel_ar_en:
                tags["ARTIST"] = [tr_ar_en or rel_ar_en]
            if release_date:
                tags["DATE"] = [release_date]
            if tr_pos > 0:
                tags["TRACKNUMBER"] = [str(tr_pos)]
            if track_total > 0:
                tags["TRACKTOTAL"] = [str(track_total)]
            if disc_pos > 0:
                tags["DISCNUMBER"] = [str(disc_pos)]
            if disc_total > 0:
                tags["DISCTOTAL"] = [str(disc_total)]
            if release_id:
                tags["MUSICBRAINZ_ALBUMID"] = [release_id]
            if recording.get("id"):
                tags["MUSICBRAINZ_TRACKID"] = [str(recording["id"])]

            jp_st = tr_jp_status if tr_jp_status != "not_applicable" else rel_jp_status
            jp_dt = tr_jp_detail or rel_jp_detail

            matched[hint.source] = TrackLookupResult(
                provider="musicbrainz",
                tags=tags,
                score=round(best_score, 3),
                release_id=release_id,
                detail=f"MusicBrainz release {release_id} (score={best_score:.2f})",
                jp_artist_status=jp_st,
                jp_artist_detail=jp_dt,
                album_track_count=album_tc,
            )

        return matched

    def _lookup_single_mb_recording(self, hint: TrackHints) -> TrackLookupResult | None:
        title_cands = hint.candidate_titles()
        if not title_cands:
            return None
        is_kr_hint = detect_folder_script_hint([hint]) == "kr"
        artist_q = hint.artist or hint.albumartist
        candidate_queries: list[list[str]] = []
        seen_q: set[str] = set()

        def _add_q(parts: list[str]) -> None:
            joined = " AND ".join(parts)
            if joined not in seen_q:
                seen_q.add(joined)
                candidate_queries.append(parts)

        primary_title = title_cands[0]
        if artist_q and hint.album:
            _add_q([f'recording:"{primary_title}"', f'artist:"{artist_q}"', f'release:"{hint.album}"'])
        if artist_q:
            _add_q([f'recording:"{primary_title}"', f'artist:"{artist_q}"'])
        if hint.album and not artist_q:
            _add_q([f'recording:"{primary_title}"', f'release:"{hint.album}"'])
        _add_q([f'recording:"{primary_title}"'])

        # Multi-hypothesis split filename queries (e.g. reversed 'Title - Artist' or 'Album - Artist - Title')
        if not hint.from_clean_tags and len(hint.filename_segments) >= 2:
            segs = hint.filename_segments
            for i, title_seg in enumerate(segs):
                others = [segs[j] for j in range(len(segs)) if j != i]
                if others:
                    _add_q([f'recording:"{title_seg}"', f'artist:"{others[0]}"'])
                _add_q([f'recording:"{title_seg}"'])

        recs: list[dict[str, Any]] = []
        for q_parts in candidate_queries:
            q = urllib.parse.quote(" AND ".join(q_parts))
            data = self._get_json("musicbrainz", f"{self.MB_BASE}/recording/?query={q}&fmt=json&limit=5")
            recs = (data or {}).get("recordings") or []
            if recs:
                break
        if not recs:
            return None

        best = recs[0]
        raw_score = float(best.get("score") or 0) / 100.0
        if raw_score < self.cfg.min_match_score:
            return None

        rec_title = str(best.get("title") or "").strip()
        rec_ac = best.get("artist-credit") or []
        aa, ar_en, jp_st, jp_dt = self._format_mb_artist_credit(rec_ac, prefer_korean=is_kr_hint)

        releases = best.get("releases") or []
        chosen_rel: dict[str, Any] | None = None
        if releases:
            def _rel_rank(r: dict[str, Any]) -> float:
                rel_tc = int(r.get("track-count") or 0)
                if rel_tc <= 0:
                    rel_tc = sum(int(m.get("track-count") or 0) for m in (r.get("media") or []))
                s = track_count_proximity_score(rel_tc, 1) * 20.0
                r_country = str(r.get("country") or "").upper()
                r_title = str(r.get("title") or "")
                if is_kr_hint:
                    if r_country == "KR":
                        s += 20.0
                    if has_hangul(r_title):
                        s += 25.0
                    if r_country == "JP":
                        s -= 20.0
                    if has_kana(r_title):
                        s -= 35.0
                elif self.cfg.prefer_japanese_script:
                    if r_country == "JP":
                        s += 20.0
                    if has_japanese_script(r_title):
                        s += 25.0
                if hint.album and _similarity(hint.album, r_title) > 0.7:
                    s += 30.0
                return s
            chosen_rel = max(releases, key=_rel_rank)

        tags: dict[str, list[str]] = {}
        if rec_title:
            tags["TITLE"] = [rec_title]
        if aa:
            tags["ALBUMARTIST"] = [aa]
        if ar_en:
            tags["ARTIST"] = [ar_en]
        rel_tc = 0
        if chosen_rel:
            if chosen_rel.get("title"):
                tags["ALBUM"] = [strip_album_release_type(str(chosen_rel["title"]).strip())]
            if chosen_rel.get("date"):
                tags["DATE"] = [str(chosen_rel["date"]).strip()]
            if chosen_rel.get("id"):
                tags["MUSICBRAINZ_ALBUMID"] = [str(chosen_rel["id"])]
            media = chosen_rel.get("media") or []
            rel_tc = int(chosen_rel.get("track-count") or 0)
            if rel_tc <= 0 and media:
                rel_tc = sum(int(m.get("track-count") or 0) for m in media)
            if media:
                m0 = media[0]
                if m0.get("position"):
                    tags["DISCNUMBER"] = [str(m0["position"])]
                if m0.get("track-count"):
                    tags["TRACKTOTAL"] = [str(m0["track-count"])]
                tracks = m0.get("track") or []
                if tracks and tracks[0].get("number"):
                    tags["TRACKNUMBER"] = [str(tracks[0]["number"])]
        if "TRACKNUMBER" not in tags and hint.track_num is not None:
            tags["TRACKNUMBER"] = [str(hint.track_num)]
        if best.get("id"):
            tags["MUSICBRAINZ_TRACKID"] = [str(best["id"])]

        # Must have at least artist, album, title, tracknumber to be usable
        if not all(k in tags for k in ("ALBUM", "TITLE", "TRACKNUMBER")) or not (
            "ARTIST" in tags or "ALBUMARTIST" in tags
        ):
            return None

        rel_id = str(chosen_rel["id"]) if chosen_rel and chosen_rel.get("id") else None
        return TrackLookupResult(
            provider="musicbrainz",
            tags=tags,
            score=round(raw_score, 3),
            release_id=rel_id,
            detail=f"MusicBrainz recording {best.get('id')} (score={raw_score:.2f})",
            jp_artist_status=jp_st,
            jp_artist_detail=jp_dt,
            album_track_count=rel_tc,
        )

    # --- Discogs provider ---

    def _discogs_headers(self) -> dict[str, str]:
        token = self.cfg.discogs_token or os.environ.get("DISCOGS_TOKEN")
        if token:
            return {"Authorization": f"Discogs token={token}"}
        return {}

    def _match_hints_to_discogs_release(
        self,
        hints_list: list[TrackHints],
        rel_id: str,
        detail: dict[str, Any],
    ) -> dict[Path, TrackLookupResult]:
        rel_title = strip_album_release_type(str(detail.get("title") or "").strip())
        rel_date = str(detail.get("released") or detail.get("year") or "").strip()
        artists_raw = detail.get("artists") or []
        raw_artist_name = ", ".join(
            re.sub(r"\s*\(\d+\)\s*$", "", str(a.get("name") or "")).strip()
            for a in artists_raw
            if a.get("name")
        ).strip()

        tracklist = [t for t in (detail.get("tracklist") or []) if t.get("type_", "track") == "track"]
        parsed_tracks: list[tuple[int, int, str]] = []
        seq = 0
        for item in tracklist:
            pos_str = str(item.get("position") or "").strip()
            t_title = str(item.get("title") or "").strip()
            m = _DISCOGS_POS_RE.match(pos_str)
            if m:
                d_num = int(m.group(1)) if m.group(1) else 1
                t_num = int(m.group(2))
            else:
                seq += 1
                d_num, t_num = 1, seq
            parsed_tracks.append((d_num, t_num, t_title))

        if not parsed_tracks:
            return {}

        album_tc = len(parsed_tracks)
        disc_total = max(d for d, _, _ in parsed_tracks)
        tracks_per_disc: dict[int, int] = {}
        for d, _, _ in parsed_tracks:
            tracks_per_disc[d] = tracks_per_disc.get(d, 0) + 1

        # Match tracks before resolving artist normalization to avoid unnecessary MB calls on zero-match candidates
        prelim: list[tuple[TrackHints, int, float]] = []
        used: set[int] = set()
        for hint in hints_list:
            best_idx: int | None = None
            best_score = 0.0
            for idx, (d_num, t_num, t_title) in enumerate(parsed_tracks):
                if idx in used:
                    continue
                sim = self._best_title_similarity(hint, t_title)
                pos_match = (
                    hint.track_num is not None
                    and hint.track_num == t_num
                    and (hint.disc_num is None or hint.disc_num == d_num)
                )
                cross_script_title = bool(
                    hint.title and t_title and _script_family(hint.title) != _script_family(t_title)
                )
                if pos_match and (
                    sim >= 0.45
                    or not hint.title
                    or (len(hints_list) == album_tc and (cross_script_title or sim >= 0.35))
                ):
                    score = max(0.75, 0.7 + 0.3 * sim)
                elif sim >= self.cfg.min_match_score:
                    score = sim
                else:
                    score = 0.0
                if score > best_score:
                    best_score = score
                    best_idx = idx

            if best_idx is None or best_score < self.cfg.min_match_score:
                continue
            used.add(best_idx)
            prelim.append((hint, best_idx, best_score))

        if not prelim:
            return {}

        # Apply Japanese artist normalization via MusicBrainz if enabled
        albumartist = raw_artist_name
        track_artist = raw_artist_name
        jp_status = "not_applicable"
        jp_detail = ""
        if self.cfg.normalize_japanese_artist and raw_artist_name:
            base_tags = {"ALBUMARTIST": [raw_artist_name], "ARTIST": [raw_artist_name]}
            upd, jp_status, jp_detail = self.apply_japanese_artist_rule(base_tags)
            albumartist = extract_first(upd, "ALBUMARTIST") or raw_artist_name
            track_artist = extract_first(upd, "ARTIST") or raw_artist_name

        matched: dict[Path, TrackLookupResult] = {}
        for hint, best_idx, best_score in prelim:
            d_num, t_num, t_title = parsed_tracks[best_idx]
            tags: dict[str, list[str]] = {
                "TITLE": [t_title],
                "ALBUM": [rel_title],
                "ALBUMARTIST": [albumartist],
                "ARTIST": [track_artist],
                "TRACKNUMBER": [str(t_num)],
                "TRACKTOTAL": [str(tracks_per_disc[d_num])],
                "DISCNUMBER": [str(d_num)],
                "DISCTOTAL": [str(disc_total)],
            }
            if rel_date:
                tags["DATE"] = [rel_date]

            matched[hint.source] = TrackLookupResult(
                provider="discogs",
                tags=tags,
                score=round(best_score, 3),
                release_id=str(rel_id),
                detail=f"Discogs release {rel_id} (score={best_score:.2f})",
                jp_artist_status=jp_status,
                jp_artist_detail=jp_detail,
                album_track_count=album_tc,
            )

        return matched

    def _lookup_folder_discogs(
        self,
        hints_list: list[TrackHints],
    ) -> dict[Path, TrackLookupResult]:
        """Match the entire folder against the closest-track-count Discogs release (comparing top candidates)."""
        folder_script = detect_folder_script_hint(hints_list)
        total_tracks = len(hints_list)
        album_hint = next((h.album for h in hints_list if h.album), None)
        artist_hint = next((h.albumartist or h.artist for h in hints_list if (h.albumartist or h.artist)), None)
        title_hint = next((h.title for h in hints_list if h.title), None)
        seed_hint = next((h for h in hints_list if h.filename_segments), None)

        search_attempts: list[dict[str, str]] = []
        seen_attempts: set[tuple[tuple[str, str], ...]] = set()

        def _add_attempt(params: dict[str, str]) -> None:
            key = tuple(sorted(params.items()))
            if key not in seen_attempts:
                seen_attempts.add(key)
                search_attempts.append(params)

        if album_hint:
            if artist_hint:
                _add_attempt(
                    {"type": "release", "release_title": album_hint, "artist": artist_hint, "per_page": "15"}
                )
            _add_attempt({"type": "release", "release_title": album_hint, "per_page": "15"})
        if title_hint:
            if artist_hint:
                _add_attempt(
                    {"type": "release", "track": title_hint, "artist": artist_hint, "per_page": "15"}
                )
            _add_attempt({"type": "release", "track": title_hint, "per_page": "15"})

        # Multi-hypothesis split filename attempts (handles reversed or mixed artist/album/title)
        if seed_hint and not seed_hint.from_clean_tags and len(seed_hint.filename_segments) >= 2:
            segs = seed_hint.filename_segments
            _add_attempt({"type": "release", "q": " ".join(segs), "per_page": "15"})
            for seg in segs:
                _add_attempt({"type": "release", "track": seg, "per_page": "15"})

        results: list[dict[str, Any]] = []
        for params in search_attempts:
            url = f"{self.DISCOGS_BASE}/database/search?{urllib.parse.urlencode(params)}"
            data = self._get_json("discogs", url, extra_headers=self._discogs_headers())
            results = (data or {}).get("results") or []
            if results:
                break
        if not results:
            return {}

        target_query = f"{artist_hint or ''} {album_hint or title_hint or ''}".strip()
        exp_year = _extract_year_int(next((h.date for h in hints_list if h.date), None))

        def _score_discogs(item: dict[str, Any]) -> float:
            title = str(item.get("title") or "")
            country = str(item.get("country") or "").lower()
            formats = [str(f).lower() for f in (item.get("format") or [])]
            s = _similarity(target_query, title) * 100.0
            cand_year = _extract_year_int(str(item.get("year") or ""))
            if exp_year is not None and cand_year is not None:
                if abs(cand_year - exp_year) <= 1:
                    s += 15.0
                else:
                    s -= 40.0
            if total_tracks >= 4:
                if "album" in formats:
                    s += 8.0
                elif "single" in formats:
                    s -= 10.0
            elif total_tracks <= 2 and "single" in formats:
                s += 6.0
            if folder_script == "kr":
                if "korea" in country:
                    s += 20.0
                if has_hangul(title):
                    s += 25.0
                if country == "japan":
                    s -= 30.0
                if has_kana(title) or has_japanese_script(title):
                    s -= 40.0
            elif self.cfg.prefer_japanese_script:
                if country == "japan":
                    s += 20.0
                if has_japanese_script(title):
                    s += 25.0
            return s

        ranked = sorted(results, key=_score_discogs, reverse=True)
        best_matched: dict[Path, TrackLookupResult] = {}
        best_rank = (0, 0, 0.0, -1, 0.0)
        seen_ids: set[str] = set()
        fetched = 0

        for item in ranked:
            rel_id = item.get("id")
            if not rel_id:
                continue
            rel_key = str(rel_id)
            if rel_key in seen_ids:
                continue
            seen_ids.add(rel_key)

            detail = self._get_json(
                "discogs",
                f"{self.DISCOGS_BASE}/releases/{rel_id}",
                extra_headers=self._discogs_headers(),
            )
            fetched += 1
            if detail:
                cand_matched = self._match_hints_to_discogs_release(hints_list, rel_key, detail)
                if cand_matched:
                    ok, reason = verify_album_match_against_hints(
                        hints_list, cand_matched, folder_script=folder_script
                    )
                    if not ok:
                        logger.debug("Discogs candidate %s rejected (%s)", rel_key, reason)
                    else:
                        rank = self._album_match_rank(
                            cand_matched, total_tracks, folder_script=folder_script
                        )
                        if rank > best_rank:
                            best_matched = cand_matched
                            best_rank = rank
                        alb_cnt = max((r.album_track_count for r in best_matched.values()), default=0)
                        native_ok = (best_rank[3] >= 2) if folder_script == "kr" else (best_rank[3] >= 1)
                        if (
                            best_rank[0] == 1
                            and len(best_matched) == total_tracks
                            and native_ok
                            and (alb_cnt == 0 or abs(alb_cnt - total_tracks) <= 1)
                        ):
                            break
            if fetched >= 3:
                break

        return best_matched
