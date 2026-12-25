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
from .tags import extract_first, parse_date, parse_index_and_total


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
    r"^\s*(?:[dD](?:isc|isk)?\s*)?(\d{1,2})\s*[-_.]\s*(\d{1,3})\s*(?:[.\-_)\s]+)(.+)$"
)
_FN_3DIGIT_DISC_TRACK_RE = re.compile(r"^\s*([1-9])(\d{2})\s*[.\-_)]\s*(.+)$")
_FN_TRACK_PREFIX_RE = re.compile(r"^\s*(\d{1,3})\s*(?:\.\s*|\s*-\s*|\)\s*|\s+)(.+)$")
_DISCOGS_POS_RE = re.compile(r"^(?:(?:CD|DISC|DISK)?\s*(\d+)\s*[-.]\s*)?0*(\d+)$", re.IGNORECASE)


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
        return ", ".join(parts) if parts else "none"


@dataclass
class JapaneseArtistResolution:
    """Result of resolving a Japanese artist into Kanji/native ALBUMARTIST and English ARTIST."""

    is_japanese: bool
    kanji_name: str | None = None
    english_name: str | None = None
    mbid: str | None = None
    status: str = "not_applicable"  # applied | already_compliant | not_applicable | unresolved
    detail: str = ""


@dataclass
class TrackLookupResult:
    """Resolved metadata tags for a single track from an online provider."""

    provider: str  # "musicbrainz" | "discogs" | "not_found"
    tags: dict[str, list[str]] = field(default_factory=dict)
    score: float = 0.0
    release_id: str | None = None
    detail: str = ""
    jp_artist_status: str = "not_applicable"
    jp_artist_detail: str = ""


def extract_hints_from_path(
    src: Path,
    input_dir: Path,
    existing_tags: dict[str, list[str]],
) -> TrackHints:
    """Extract artist/album/date/disc/track/title hints from path, filename, and partial tags."""
    upper = {k.upper(): v for k, v in existing_tags.items()}
    hints = TrackHints(source=src)

    # 1. Parse filename stem
    stem = _strip_noise(src.stem)
    fn_disc: int | None = None
    fn_track: int | None = None
    fn_title: str | None = stem or None
    fn_artist: str | None = None

    m = _FN_DISC_DASH_TRACK_RE.match(stem)
    if m:
        fn_disc = int(m.group(1))
        fn_track = int(m.group(2))
        fn_title = m.group(3).strip()
    else:
        m = _FN_3DIGIT_DISC_TRACK_RE.match(stem)
        if m:
            fn_disc = int(m.group(1))
            fn_track = int(m.group(2))
            fn_title = m.group(3).strip()
        else:
            m = _FN_TRACK_PREFIX_RE.match(stem)
            if m:
                fn_track = int(m.group(1))
                fn_title = m.group(2).strip()

    if fn_title and " - " in fn_title:
        left, right = fn_title.split(" - ", 1)
        if left.strip() and right.strip():
            fn_artist = left.strip()
            fn_title = right.strip()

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
        album_raw = _strip_noise(rel_parts[-1])
        # Extract date if attached to album folder name
        dm1 = _LEADING_DATE_BRACKET_RE.match(album_raw)
        dm2 = _TRAILING_YEAR_BRACKET_RE.match(album_raw)
        dm3 = _LEADING_YEAR_DASH_RE.match(album_raw)
        if dm1 and parse_date(dm1.group(1)):
            folder_date = parse_date(dm1.group(1)).format("-")
            album_raw = dm1.group(2).strip()
        elif dm2 and parse_date(dm2.group(2)):
            folder_date = parse_date(dm2.group(2)).format("-")
            album_raw = dm2.group(1).strip()
        elif dm3 and parse_date(dm3.group(1)):
            folder_date = parse_date(dm3.group(1)).format("-")
            album_raw = dm3.group(2).strip()

        if len(rel_parts) >= 2:
            folder_artist = _strip_noise(rel_parts[-2]) or None
            folder_album = album_raw or None
        else:
            if " - " in album_raw:
                left, right = album_raw.split(" - ", 1)
                folder_artist = left.strip() or None
                folder_album = right.strip() or None
            else:
                folder_album = album_raw or None

    # 3. Merge existing non-empty tags (highest priority) with parsed path/filename hints
    tag_track, _ = parse_index_and_total(extract_first(upper, "TRACKNUMBER"))
    tag_disc, _ = parse_index_and_total(extract_first(upper, "DISCNUMBER"))
    tag_date_obj = parse_date(extract_first(upper, "DATE", "ORIGINALDATE", "YEAR"))

    hints.albumartist = extract_first(upper, "ALBUMARTIST") or folder_artist
    hints.artist = extract_first(upper, "ARTIST") or fn_artist or folder_artist
    hints.album = extract_first(upper, "ALBUM") or folder_album
    hints.title = extract_first(upper, "TITLE") or fn_title
    hints.date = (tag_date_obj.format("-") if tag_date_obj else None) or folder_date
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

    # Explicitly exclude Korean / Chinese non-Japanese artists
    if country in ("KR", "CN", "TW", "HK") or has_hangul(name):
        return JapaneseArtistResolution(
            is_japanese=False,
            mbid=mbid,
            status="not_applicable",
            detail=f"non-Japanese artist ({country or 'Hangul'})",
        )

    has_ja_alias = any(str(a.get("locale") or "").lower().startswith("ja") for a in aliases)
    is_jp = (
        country == "JP"
        or "JP" in area_codes
        or area_name.lower() == "japan"
        or has_kana(name)
        or (has_ja_alias and not country)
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


class MetadataLookupClient:
    """Rate-limited, cached MusicBrainz + Discogs metadata resolver."""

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

        # Skip Various Artists compilations for ALBUMARTIST replacement
        if aa and aa.lower() == "various artists":
            # Still normalize track ARTIST if Japanese
            if ar and has_japanese_script(ar) and not has_hangul(ar):
                res = self.resolve_artist_by_mbid(mb_ar_id) if mb_ar_id else self.resolve_artist_by_name(ar)
                if res.is_japanese and res.english_name:
                    out["ARTIST"] = [res.english_name]
                    return out, "applied", f"VA track ARTIST={res.english_name!r}"
                if res.is_japanese:
                    return out, "unresolved", res.detail
            return out, "not_applicable", "Various Artists compilation"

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

    def lookup_folder_tracks(
        self,
        folder_hints: list[TrackHints],
    ) -> dict[Path, TrackLookupResult]:
        """Resolve missing tags for a folder of FLAC files using configured providers."""
        results: dict[Path, TrackLookupResult] = {}
        remaining = list(folder_hints)

        for provider in self.cfg.providers:
            if not remaining:
                break
            if provider == "musicbrainz":
                matched = self._lookup_folder_musicbrainz(remaining)
            elif provider == "discogs":
                matched = self._lookup_folder_discogs(remaining)
            else:
                matched = {}

            for path, res in matched.items():
                results[path] = res
            remaining = [h for h in remaining if h.source not in results]

        for h in remaining:
            results[h.source] = TrackLookupResult(
                provider="not_found",
                detail=f"no match across {','.join(self.cfg.providers)} (hints: {h.summary()})",
            )

        return results

    def lookup_disc_image(self, hint: TrackHints) -> TrackLookupResult:
        """Resolve album-level metadata (artist, album, date, disc) for an SACD .iso disc image."""
        album_hint = hint.album or hint.title
        artist_hint = hint.albumartist or hint.artist
        if not album_hint:
            return TrackLookupResult(
                provider="not_found",
                detail=f"no album hint for disc image (hints: {hint.summary()})",
            )

        for provider in self.cfg.providers:
            if provider == "musicbrainz":
                release = self._search_best_mb_release(
                    album=album_hint,
                    artist=artist_hint,
                    date_hint=hint.date,
                    expected_track_count=0,
                )
                if release is not None:
                    rel_id = str(release.get("id") or "")
                    rel_title = str(release.get("title") or "").strip()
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
        return TrackLookupResult(
            provider="not_found",
            detail=f"no disc image match across {','.join(self.cfg.providers)} (hints: {hint.summary()})",
        )

    # --- MusicBrainz provider ---

    def _lookup_folder_musicbrainz(
        self,
        hints_list: list[TrackHints],
    ) -> dict[Path, TrackLookupResult]:
        matched: dict[Path, TrackLookupResult] = {}

        # Determine folder-level album/artist/date hints
        album_hint = next((h.album for h in hints_list if h.album), None)
        artist_hint = next((h.albumartist or h.artist for h in hints_list if (h.albumartist or h.artist)), None)
        date_hint = next((h.date for h in hints_list if h.date), None)

        if album_hint:
            release = self._search_best_mb_release(
                album=album_hint,
                artist=artist_hint,
                date_hint=date_hint,
                expected_track_count=len(hints_list),
            )
            if release is not None:
                matched.update(self._match_hints_to_mb_release(hints_list, release))

        # Fallback: single-track recording search for any tracks still unmatched
        for h in hints_list:
            if h.source in matched:
                continue
            if h.title:
                rec_res = self._lookup_single_mb_recording(h)
                if rec_res is not None:
                    matched[h.source] = rec_res

        return matched

    def _search_best_mb_release(
        self,
        album: str,
        artist: str | None,
        date_hint: str | None,
        expected_track_count: int,
    ) -> dict[str, Any] | None:
        query_parts = [f'release:"{album}"']
        if artist:
            query_parts.append(f'artist:"{artist}"')
        q = urllib.parse.quote(" AND ".join(query_parts))
        url = f"{self.MB_BASE}/release/?query={q}&fmt=json&limit=10"
        data = self._get_json("musicbrainz", url)
        releases = (data or {}).get("releases") or []

        # Retry with release-only query if artist+release returned nothing
        if not releases and artist:
            q2 = urllib.parse.quote(f'release:"{album}"')
            data = self._get_json("musicbrainz", f"{self.MB_BASE}/release/?query={q2}&fmt=json&limit=10")
            releases = (data or {}).get("releases") or []

        if not releases:
            return None

        hint_has_jp = has_japanese_script(album) or (artist is not None and has_japanese_script(artist))
        any_jp_candidate = any(
            str((r.get("text-representation") or {}).get("script") or "") == "Jpan"
            or str(r.get("country") or "").upper() == "JP"
            or has_japanese_script(str(r.get("title") or ""))
            for r in releases
        )

        def _score_release(rel: dict[str, Any]) -> float:
            base = float(rel.get("score") or 0)
            title = str(rel.get("title") or "")
            country = str(rel.get("country") or "").upper()
            script = str((rel.get("text-representation") or {}).get("script") or "")
            ac_names = " ".join(str(ac.get("name") or "") for ac in (rel.get("artist-credit") or []))

            bonus = 0.0
            if self.cfg.prefer_japanese_script and (hint_has_jp or any_jp_candidate):
                if script == "Jpan" or has_japanese_script(title) or has_japanese_script(ac_names):
                    bonus += 25.0
                if country == "JP":
                    bonus += 15.0
                if script == "Latn" and country != "JP" and not has_japanese_script(title):
                    bonus -= 12.0

            if date_hint and str(rel.get("date") or "").startswith(date_hint[:4]):
                bonus += 10.0

            track_count = int(rel.get("track-count") or 0)
            if expected_track_count > 0 and track_count == expected_track_count:
                bonus += 12.0

            # Artist similarity check if artist_hint provided
            if artist and ac_names:
                sim = _similarity(artist, ac_names)
                bonus += sim * 10.0

            return base + bonus

        best = max(releases, key=_score_release)
        if float(best.get("score") or 0) < self.cfg.min_match_score * 100.0:
            return None

        mbid = str(best.get("id") or "")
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

    def _format_mb_artist_credit(
        self,
        artist_credit: list[dict[str, Any]],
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

            if self.cfg.normalize_japanese_artist and mbid:
                res = self.resolve_artist_by_mbid(str(mbid))
                if res.is_japanese:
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
    ) -> dict[Path, TrackLookupResult]:
        media_list = release.get("media") or []
        if not media_list:
            return {}

        disc_total = len(media_list)
        release_title = str(release.get("title") or "").strip()
        release_date = str(release.get("date") or "").strip()
        release_id = str(release.get("id") or "")
        rel_ac = release.get("artist-credit") or []
        rel_aa, rel_ar_en, rel_jp_status, rel_jp_detail = self._format_mb_artist_credit(rel_ac)

        # Flatten all release tracks
        flat_tracks: list[tuple[int, int, int, dict[str, Any]]] = []
        for medium in media_list:
            disc_pos = int(medium.get("position") or 1)
            m_tracks = medium.get("tracks") or []
            track_total = int(medium.get("track-count") or len(m_tracks))
            for tr in m_tracks:
                tr_pos = int(tr.get("position") or 0)
                flat_tracks.append((disc_pos, tr_pos, track_total, tr))

        matched: dict[Path, TrackLookupResult] = {}
        used_indices: set[int] = set()

        for hint in hints_list:
            best_idx: int | None = None
            best_score = 0.0

            for idx, (disc_pos, tr_pos, _, tr) in enumerate(flat_tracks):
                if idx in used_indices:
                    continue
                tr_title = str(tr.get("title") or (tr.get("recording") or {}).get("title") or "")
                title_sim = _similarity(hint.title or "", tr_title) if hint.title else 0.0

                pos_match = (
                    hint.track_num is not None
                    and hint.track_num == tr_pos
                    and (hint.disc_num is None or hint.disc_num == disc_pos)
                )

                if pos_match and title_sim >= 0.45:
                    score = 0.7 + 0.3 * title_sim
                elif pos_match and not hint.title:
                    score = 0.78
                elif pos_match and len(hints_list) == len(flat_tracks):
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
            tr_aa, tr_ar_en, tr_jp_status, tr_jp_detail = self._format_mb_artist_credit(tr_ac)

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
            )

        return matched

    def _lookup_single_mb_recording(self, hint: TrackHints) -> TrackLookupResult | None:
        if not hint.title:
            return None
        q_parts = [f'recording:"{hint.title}"']
        artist_q = hint.artist or hint.albumartist
        if artist_q:
            q_parts.append(f'artist:"{artist_q}"')
        if hint.album:
            q_parts.append(f'release:"{hint.album}"')
        q = urllib.parse.quote(" AND ".join(q_parts))
        data = self._get_json("musicbrainz", f"{self.MB_BASE}/recording/?query={q}&fmt=json&limit=5")
        recs = (data or {}).get("recordings") or []
        if not recs:
            return None

        best = recs[0]
        raw_score = float(best.get("score") or 0) / 100.0
        if raw_score < self.cfg.min_match_score:
            return None

        rec_title = str(best.get("title") or "").strip()
        rec_ac = best.get("artist-credit") or []
        aa, ar_en, jp_st, jp_dt = self._format_mb_artist_credit(rec_ac)

        releases = best.get("releases") or []
        chosen_rel: dict[str, Any] | None = None
        if releases:
            def _rel_rank(r: dict[str, Any]) -> int:
                s = 0
                if self.cfg.prefer_japanese_script:
                    if str(r.get("country") or "").upper() == "JP":
                        s += 20
                    if has_japanese_script(str(r.get("title") or "")):
                        s += 25
                if hint.album and _similarity(hint.album, str(r.get("title") or "")) > 0.7:
                    s += 30
                return s
            chosen_rel = max(releases, key=_rel_rank)

        tags: dict[str, list[str]] = {}
        if rec_title:
            tags["TITLE"] = [rec_title]
        if aa:
            tags["ALBUMARTIST"] = [aa]
        if ar_en:
            tags["ARTIST"] = [ar_en]
        if chosen_rel:
            if chosen_rel.get("title"):
                tags["ALBUM"] = [str(chosen_rel["title"]).strip()]
            if chosen_rel.get("date"):
                tags["DATE"] = [str(chosen_rel["date"]).strip()]
            if chosen_rel.get("id"):
                tags["MUSICBRAINZ_ALBUMID"] = [str(chosen_rel["id"])]
            media = chosen_rel.get("media") or []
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
        )

    # --- Discogs provider ---

    def _discogs_headers(self) -> dict[str, str]:
        token = self.cfg.discogs_token or os.environ.get("DISCOGS_TOKEN")
        if token:
            return {"Authorization": f"Discogs token={token}"}
        return {}

    def _lookup_folder_discogs(
        self,
        hints_list: list[TrackHints],
    ) -> dict[Path, TrackLookupResult]:
        album_hint = next((h.album for h in hints_list if h.album), None)
        artist_hint = next((h.albumartist or h.artist for h in hints_list if (h.albumartist or h.artist)), None)
        if not album_hint:
            return {}

        params: dict[str, str] = {"type": "release", "release_title": album_hint, "per_page": "10"}
        if artist_hint:
            params["artist"] = artist_hint
        url = f"{self.DISCOGS_BASE}/database/search?{urllib.parse.urlencode(params)}"
        data = self._get_json("discogs", url, extra_headers=self._discogs_headers())
        results = (data or {}).get("results") or []
        if not results:
            return {}

        def _score_discogs(item: dict[str, Any]) -> float:
            title = str(item.get("title") or "")
            country = str(item.get("country") or "").lower()
            s = _similarity(f"{artist_hint or ''} {album_hint}".strip(), title) * 100.0
            if self.cfg.prefer_japanese_script:
                if country == "japan":
                    s += 20.0
                if has_japanese_script(title):
                    s += 25.0
            return s

        best = max(results, key=_score_discogs)
        rel_id = best.get("id")
        if not rel_id:
            return {}

        detail = self._get_json(
            "discogs",
            f"{self.DISCOGS_BASE}/releases/{rel_id}",
            extra_headers=self._discogs_headers(),
        )
        if not detail:
            return {}

        rel_title = str(detail.get("title") or "").strip()
        rel_date = str(detail.get("released") or detail.get("year") or "").strip()
        artists_raw = detail.get("artists") or []
        raw_artist_name = ", ".join(
            re.sub(r"\s*\(\d+\)\s*$", "", str(a.get("name") or "")).strip()
            for a in artists_raw
            if a.get("name")
        ).strip()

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

        disc_total = max(d for d, _, _ in parsed_tracks)
        tracks_per_disc: dict[int, int] = {}
        for d, _, _ in parsed_tracks:
            tracks_per_disc[d] = tracks_per_disc.get(d, 0) + 1

        matched: dict[Path, TrackLookupResult] = {}
        used: set[int] = set()
        for hint in hints_list:
            best_idx: int | None = None
            best_score = 0.0
            for idx, (d_num, t_num, t_title) in enumerate(parsed_tracks):
                if idx in used:
                    continue
                sim = _similarity(hint.title or "", t_title) if hint.title else 0.0
                pos_match = (
                    hint.track_num is not None
                    and hint.track_num == t_num
                    and (hint.disc_num is None or hint.disc_num == d_num)
                )
                if pos_match and (sim >= 0.45 or len(hints_list) == len(parsed_tracks) or not hint.title):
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
            )

        return matched
