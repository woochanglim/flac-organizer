"""Core multi-format audio library organizer: scan, lookup, normalize tags, organize paths, sidecars, and ReplayGain."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import shutil
import uuid

from .audio import (
    SUPPORTED_AUDIO_EXTS,
    AudioSpec,
    format_album_quality_suffix,
    is_sacd_iso,
    read_audio_info_and_tags,
    write_audio_tags,
)
from .config import OrganizerConfig
from .lookup import (
    FolderLookupState,
    MetadataLookupClient,
    TrackHints,
    TrackLookupResult,
    detect_folder_script_hint,
    extract_hints_from_path,
    has_hangul,
    has_japanese_script,
    has_kana,
    has_non_latin_script,
    is_latin_only,
    tags_have_jp_contamination,
)
from .naming import (
    build_relative_target,
    extract_naming_fields,
    format_album_folder,
    sanitize_component,
)
from .progress import ProgressReporter
from .replaygain import ReplayGainResult, apply_album_replaygain, resolve_backend
from .tags import (
    ParsedDate,
    TagDiff,
    clean_string,
    extract_first,
    find_garbled_tags,
    is_garbled_text,
    normalize_tags,
)


logger = logging.getLogger("flac_organizer")

_DISC_SUBDIR_RE = re.compile(r"^(?:cd|disc|disk)\s*0*(\d+)\b", re.IGNORECASE)


def _extract_folder_disc_num(src: Path, input_dir: Path) -> int | None:
    """Return disc number if src's immediate parent is named CD1/DISC2/Disk 01, else None."""
    parent = src.parent
    if parent == input_dir:
        return None
    m = _DISC_SUBDIR_RE.match(parent.name.strip())
    return int(m.group(1)) if m else None


def _collect_album_audio_files(album_dir: Path, ignore_dirs: list[str]) -> list[Path]:
    """Collect all supported audio files in album_dir and any DISC* subdirectories."""
    collected: list[Path] = []
    if not album_dir.is_dir():
        return collected
    for entry in sorted(album_dir.iterdir()):
        if entry.is_file() and entry.suffix.lower() in SUPPORTED_AUDIO_EXTS:
            collected.append(entry)
        elif entry.is_dir() and not _is_ignored_dir(entry.name, ignore_dirs):
            if _DISC_SUBDIR_RE.match(entry.name.strip()):
                for sub in sorted(entry.iterdir()):
                    if sub.is_file() and sub.suffix.lower() in SUPPORTED_AUDIO_EXTS:
                        collected.append(sub)
    return collected

TRACK_SIDECAR_EXTS = frozenset({".lrc", ".srt", ".vtt"})
ALBUM_SIDECAR_EXTS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".bmp",
        ".pdf",
        ".cue",
        ".log",
        ".m3u",
        ".m3u8",
        ".nfo",
        ".txt",
    }
)


@dataclass
class TrackPlan:
    """Planned organization operation and stage-level reflection status for a single audio file."""

    source: Path
    destination: Path | None
    album_dir: Path | None
    normalized_tags: dict[str, list[str]]
    tag_diffs: list[TagDiff]
    is_multi_disc: bool = False
    codec: str = "flac"
    quality_suffix: str = ""
    is_tag_writable: bool = True
    is_disc_image: bool = False
    status: str = "planned"  # planned | done | unchanged | skipped | error
    message: str = ""
    # Reflection-level tracking for detailed logs & JSON report
    tag_source: str = "existing"  # existing | itunes | discogs | musicbrainz | not_found
    tag_issue: str = "ok"  # ok | missing | garbled | unreadable
    lookup_detail: str = ""
    jp_artist_status: str = "not_applicable"  # applied | already_compliant | not_applicable | unresolved
    jp_artist_detail: str = ""
    action_level: str = "pending"  # full | tag_and_path_only | replaygain_only | unchanged | skipped | error
    replaygain_status: str = "pending"  # applied | skipped | would_apply | unsupported | disabled | error | pending


@dataclass
class SidecarPlan:
    """Planned copy/move operation for a track or album sidecar file."""

    source: Path
    destination: Path
    kind: str  # "track" | "album"
    status: str = "planned"  # planned | done | skipped | error
    message: str = ""


@dataclass
class OrganizeReport:
    """Structured summary of an organizer run."""

    input_dir: Path
    output_dir: Path
    mode: str
    dry_run: bool
    ignored_dirs: list[Path] = field(default_factory=list)
    tracks: list[TrackPlan] = field(default_factory=list)
    sidecars: list[SidecarPlan] = field(default_factory=list)
    replaygain: list[ReplayGainResult] = field(default_factory=list)
    removed_dirs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary_counts(self) -> dict[str, int]:
        return {
            "ignored_dirs": len(self.ignored_dirs),
            "tracks_total": len(self.tracks),
            "tracks_processed": sum(1 for t in self.tracks if t.status in ("done", "planned")),
            "tracks_unchanged": sum(1 for t in self.tracks if t.status == "unchanged"),
            "tracks_skipped": sum(1 for t in self.tracks if t.status == "skipped"),
            "tracks_error": sum(1 for t in self.tracks if t.status == "error"),
            "action_full": sum(1 for t in self.tracks if t.action_level == "full"),
            "action_tag_and_path_only": sum(
                1 for t in self.tracks if t.action_level == "tag_and_path_only"
            ),
            "action_replaygain_only": sum(
                1 for t in self.tracks if t.action_level == "replaygain_only"
            ),
            "action_unchanged": sum(1 for t in self.tracks if t.action_level == "unchanged"),
            "tag_source_existing": sum(1 for t in self.tracks if t.tag_source == "existing"),
            "tag_source_itunes": sum(1 for t in self.tracks if t.tag_source == "itunes"),
            "tag_source_discogs": sum(1 for t in self.tracks if t.tag_source == "discogs"),
            "tag_source_musicbrainz": sum(1 for t in self.tracks if t.tag_source == "musicbrainz"),
            "tag_source_not_found": sum(1 for t in self.tracks if t.tag_source == "not_found"),
            "tag_issue_garbled": sum(1 for t in self.tracks if t.tag_issue == "garbled"),
            "tag_issue_unreadable": sum(1 for t in self.tracks if t.tag_issue == "unreadable"),
            "jp_artist_applied": sum(1 for t in self.tracks if t.jp_artist_status == "applied"),
            "jp_artist_already_compliant": sum(
                1 for t in self.tracks if t.jp_artist_status == "already_compliant"
            ),
            "jp_artist_unresolved": sum(
                1 for t in self.tracks if t.jp_artist_status == "unresolved"
            ),
            "sidecars_total": len(self.sidecars),
            "albums_replaygain": len(self.replaygain),
            "removed_dirs": len(self.removed_dirs),
            "warnings": len(self.warnings),
            "errors": len(self.errors),
        }

    def to_dict(self) -> dict:
        return {
            "input_dir": str(self.input_dir),
            "output_dir": str(self.output_dir),
            "mode": self.mode,
            "dry_run": self.dry_run,
            "summary": self.summary_counts(),
            "ignored_dirs": [str(d) for d in self.ignored_dirs],
            "tracks": [
                {
                    "source": str(t.source),
                    "destination": str(t.destination) if t.destination else None,
                    "codec": t.codec,
                    "quality_suffix": t.quality_suffix,
                    "is_multi_disc": t.is_multi_disc,
                    "is_disc_image": t.is_disc_image,
                    "status": t.status,
                    "action_level": t.action_level,
                    "tag_source": t.tag_source,
                    "tag_issue": t.tag_issue,
                    "lookup_detail": t.lookup_detail,
                    "jp_artist_status": t.jp_artist_status,
                    "jp_artist_detail": t.jp_artist_detail,
                    "replaygain_status": t.replaygain_status,
                    "message": t.message,
                    "tag_diffs": [
                        {"key": d.key, "before": d.before, "after": d.after}
                        for d in t.tag_diffs
                    ],
                }
                for t in self.tracks
            ],
            "sidecars": [
                {
                    "source": str(s.source),
                    "destination": str(s.destination),
                    "kind": s.kind,
                    "status": s.status,
                    "message": s.message,
                }
                for s in self.sidecars
            ],
            "replaygain": [
                {
                    "album_dir": str(r.album_dir),
                    "track_count": r.track_count,
                    "backend": r.backend,
                    "status": r.status,
                    "message": r.message,
                }
                for r in self.replaygain
            ],
            "removed_dirs": [str(d) for d in self.removed_dirs],
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }


@dataclass
class _ScannedTrack:
    source: Path
    spec: AudioSpec
    original_raw_tags: dict[str, list[str]]
    working_tags: dict[str, list[str]]
    album_key: tuple[Path, str]
    release_root: Path
    folder_disc_num: int | None = None
    tag_source: str = "existing"
    tag_issue: str = "ok"  # ok | missing | garbled | unreadable
    tag_issue_detail: str = ""
    lookup_detail: str = ""
    jp_artist_status: str = "not_applicable"
    jp_artist_detail: str = ""


@dataclass
class _PreparedTrack:
    source: Path
    spec: AudioSpec
    quality_suffix: str
    normalized_tags: dict[str, list[str]]
    tag_diffs: list[TagDiff]
    artist: str
    album: str
    date: ParsedDate | None
    track_num: int | None
    disc_num: int | None
    disc_total: int | None
    folder_disc_num: int | None
    title: str | None
    artist_dir: str
    base_album_dir_name: str
    release_root: Path
    album_dir_name: str = ""
    tag_source: str = "existing"
    tag_issue: str = "ok"
    lookup_detail: str = ""
    jp_artist_status: str = "not_applicable"
    jp_artist_detail: str = ""


def _is_ignored_dir(dirname: str, ignore_dirs: list[str]) -> bool:
    low = dirname.lower()
    if low.startswith(".trash-"):
        return True
    return any(low == pat.lower() for pat in ignore_dirs)


def _release_root_dir(src: Path, input_dir: Path) -> Path:
    """Return logical album root folder (collapsing CD1/Disc 2 subfolders into parent)."""
    parent = src.parent
    if parent != input_dir and _DISC_SUBDIR_RE.match(parent.name.strip()):
        return parent.parent
    return parent


def _discover_audio_files(
    input_dir: Path,
    ignore_dirs: list[str],
) -> tuple[list[Path], list[Path]]:
    """Walk input_dir for supported audio files while excluding Synology/NAS system folders."""
    found: list[Path] = []
    ignored: list[Path] = []
    for root, dirs, files in os.walk(input_dir):
        kept: list[str] = []
        for d in sorted(dirs):
            if _is_ignored_dir(d, ignore_dirs):
                ignored_path = Path(root) / d
                ignored.append(ignored_path)
                logger.info("[IGNORE] Excluded system directory: %s", ignored_path)
            else:
                kept.append(d)
        dirs[:] = kept
        for name in sorted(files):
            ext = Path(name).suffix.lower()
            if ext not in SUPPORTED_AUDIO_EXTS:
                continue
            full_path = Path(root) / name
            if ext == ".iso" and not is_sacd_iso(full_path):
                logger.info("[IGNORE] Skipped non-SACD ISO file: %s", full_path)
                continue
            found.append(full_path)
    return found, ignored


def _compute_tag_diffs(
    original_raw: dict[str, list[str]],
    final_norm: dict[str, list[str]],
) -> list[TagDiff]:
    before: dict[str, list[str]] = {}
    for k, vals in original_raw.items():
        uk = k.upper()
        before.setdefault(uk, []).extend(list(vals))

    diffs: list[TagDiff] = []
    for key in sorted(set(before.keys()) | set(final_norm.keys())):
        b_vals = before.get(key, [])
        a_vals = final_norm.get(key, [])
        if b_vals != a_vals:
            diffs.append(TagDiff(key=key, before=b_vals, after=a_vals))
    return diffs


def _is_same_file(a: Path, b: Path) -> bool:
    try:
        return b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _safe_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src == dst:
        return
    if _is_same_file(src, dst):
        tmp = dst.parent / f".flac_org_tmp_{uuid.uuid4().hex}{dst.suffix}"
        shutil.move(str(src), str(tmp))
        shutil.move(str(tmp), str(dst))
        return
    shutil.move(str(src), str(dst))


def _safe_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src == dst or _is_same_file(src, dst):
        return
    shutil.copy2(str(src), str(dst))


def _verify_tags_updated(path: Path, expected_tags: dict[str, list[str]]) -> None:
    """Read back tags from path and confirm core written tags persisted before renaming."""
    _, actual = read_audio_info_and_tags(path)
    for key in ("TITLE", "ALBUM", "ARTIST", "ALBUMARTIST"):
        exp_vals = expected_tags.get(key)
        if exp_vals and exp_vals[0]:
            act_vals = actual.get(key)
            if not act_vals or act_vals[0] != exp_vals[0]:
                raise RuntimeError(
                    f"Tag verification failed for {key}: expected {exp_vals[0]!r}, got {act_vals!r}"
                )
    for num_key in ("TRACKNUMBER", "DISCNUMBER"):
        exp_vals = expected_tags.get(num_key)
        if exp_vals and exp_vals[0].isdigit():
            act_vals = actual.get(num_key)
            if not act_vals or not act_vals[0].isdigit() or int(act_vals[0]) != int(exp_vals[0]):
                raise RuntimeError(
                    f"Tag verification failed for {num_key}: expected {exp_vals[0]!r}, got {act_vals!r}"
                )


def _missing_core_tags(
    tags: dict[str, list[str]],
    cfg: OrganizerConfig,
    is_disc_image: bool = False,
) -> list[str]:
    upper = {k.upper(): v for k, v in tags.items()}
    artist, album, _, track_num, _, _, title = extract_naming_fields(upper, cfg.naming)
    missing: list[str] = []
    if not artist:
        missing.append("ARTIST/ALBUMARTIST")
    if not album:
        missing.append("ALBUM")
    if not is_disc_image:
        if not title:
            missing.append("TITLE")
        if track_num is None:
            missing.append("TRACKNUMBER")
    return missing


def _tags_native_script_kind(tags: dict[str, list[str]]) -> str | None:
    """Detect whether clean core text tags contain a native non-Latin script ('jp', 'kr', 'other', or None)."""
    upper = {k.upper(): v for k, v in tags.items()}
    texts = [
        val
        for key in ("TITLE", "ALBUM", "ALBUMARTIST", "ARTIST")
        if (val := extract_first(upper, key)) and not is_garbled_text(val)
    ]
    if any(has_hangul(t) for t in texts):
        return "kr"
    if any(has_japanese_script(t) for t in texts):
        return "jp"
    if any(has_non_latin_script(t) for t in texts):
        return "other"
    return None


def _has_matching_native_script(tags: dict[str, list[str]], kind: str) -> bool:
    """Return True if tags contain the requested native script kind ('jp', 'kr', or 'other')."""
    upper = {k.upper(): v for k, v in tags.items()}
    texts = [
        val
        for key in ("TITLE", "ALBUM", "ALBUMARTIST", "ARTIST")
        if (val := extract_first(upper, key)) and not is_garbled_text(val)
    ]
    if kind == "kr":
        # Reject any Japanese-localized release (Kana OR pure-Kanji artist/album) for an existing Korean track
        if tags_have_jp_contamination(tags):
            return False
        return any(has_hangul(t) for t in texts)
    if kind == "jp":
        return any(has_japanese_script(t) for t in texts)
    return any(has_non_latin_script(t) for t in texts)


def _merge_lookup_tags(
    original_raw: dict[str, list[str]],
    lookup_tags: dict[str, list[str]],
    allow_en_artist_for_jp: bool = False,
) -> dict[str, list[str]]:
    """Merge online lookup tags onto existing tags while always prioritizing clean native-language tags.

    Garbled/mojibake values in existing tags are discarded so clean online tags replace them.
    Never overwrites a clean existing Korean Hangul field with English OR Japanese, never lets a
    non-Hangul online ALBUMARTIST override a clean existing Hangul ARTIST when ALBUMARTIST was
    absent, and never downgrades clean Japanese/other native fields to Latin-only.
    """
    merged: dict[str, list[str]] = {}
    for k, vals in original_raw.items():
        uk = k.upper()
        cleaned = [v for v in vals if str(v).strip() and not is_garbled_text(str(v))]
        if cleaned:
            merged[uk] = list(cleaned)

    orig_native_kind = _tags_native_script_kind(merged)

    for k, vals in lookup_tags.items():
        uk = k.upper()
        cleaned = [v for v in vals if str(v).strip()]
        if not cleaned:
            continue

        if uk in ("TITLE", "ALBUM", "ALBUMARTIST", "ARTIST"):
            new_val = cleaned[0]
            # Never write Japanese Kana or pure-Kanji Japanese artist into a Korean track
            if orig_native_kind == "kr" and (
                has_kana(new_val)
                or (uk in ("ALBUMARTIST", "ARTIST") and has_japanese_script(new_val))
            ):
                continue

            # If original file had clean Hangul ARTIST (and no ALBUMARTIST), don't let an English/JP
            # online ALBUMARTIST override it — leave ALBUMARTIST to inherit the clean Hangul ARTIST!
            if (
                uk == "ALBUMARTIST"
                and uk not in merged
                and "ARTIST" in merged
                and has_hangul(merged["ARTIST"][0])
                and not has_hangul(new_val)
            ):
                continue

            # Native-language priority guard per field
            if uk in merged:
                existing_val = merged[uk][0]
                if has_hangul(existing_val) and not has_hangul(new_val):
                    # Never overwrite Hangul with English/romanized OR Japanese Katakana/Kanji
                    continue
                if has_non_latin_script(existing_val) and is_latin_only(new_val):
                    # Exception: Japanese artist rule intentionally sets ARTIST to English while ALBUMARTIST stays Kanji/JP
                    if not (uk == "ARTIST" and allow_en_artist_for_jp):
                        continue

        if uk not in merged or uk in (
            "TITLE",
            "ALBUM",
            "ARTIST",
            "ALBUMARTIST",
            "DATE",
            "TRACKNUMBER",
            "TRACKTOTAL",
            "DISCNUMBER",
            "DISCTOTAL",
            "GENRE",
            "MUSICBRAINZ_ALBUMID",
            "MUSICBRAINZ_TRACKID",
        ):
            merged[uk] = list(cleaned)
    return merged


_FEAT_RE = re.compile(r"\b(?:feat\.?|ft\.?|featuring)\b", re.IGNORECASE)


def _apply_korean_folder_hints_to_tags(
    tags: dict[str, list[str]],
    hint: TrackHints,
    *,
    is_various_artists: bool = False,
) -> tuple[dict[str, list[str]], list[str]]:
    """Upgrade English/Latin-only core tags using clean Korean Hangul folder/filename hints.

    Only modifies a field when:
      - The folder/filename provides clean Hangul (e.g. folder '성시경 - [2008.06.12] 여기 내 맘속에',
        filename '01. 안녕 나의 사랑.flac'), AND
      - The current tag value is missing or Latin-only (never overwrites existing Hangul or Japanese tags).
    Respects multi-artist compilations (Various Artist) so track artists are never collapsed.
    """
    out = {k.upper(): list(v) for k, v in tags.items()}
    changed: list[str] = []

    if not is_various_artists and hint.folder_artist and has_hangul(hint.folder_artist):
        cur_aa = extract_first(out, "ALBUMARTIST")
        if not cur_aa or is_latin_only(cur_aa):
            out["ALBUMARTIST"] = [hint.folder_artist]
            changed.append("ALBUMARTIST")
        cur_ar = extract_first(out, "ARTIST")
        if not cur_ar or (is_latin_only(cur_ar) and not _FEAT_RE.search(cur_ar)):
            out["ARTIST"] = [hint.folder_artist]
            changed.append("ARTIST")

    if hint.folder_album and has_hangul(hint.folder_album):
        cur_alb = extract_first(out, "ALBUM")
        if not cur_alb or is_latin_only(cur_alb):
            out["ALBUM"] = [hint.folder_album]
            changed.append("ALBUM")

    if (
        hint.fn_title
        and has_hangul(hint.fn_title)
        and len(hint.filename_segments) == 1
    ):
        cur_title = extract_first(out, "TITLE")
        cur_aa = extract_first(out, "ALBUMARTIST") or ""
        cur_ar = extract_first(out, "ARTIST") or ""
        if (
            (not cur_title or is_latin_only(cur_title))
            and hint.fn_title.strip() not in (cur_aa.strip(), cur_ar.strip())
        ):
            out["TITLE"] = [hint.fn_title]
            changed.append("TITLE")

    if hint.folder_date:
        cur_date = extract_first(out, "DATE")
        if not cur_date:
            out["DATE"] = [hint.folder_date]
            changed.append("DATE")
        elif (
            len(hint.folder_date) > len(cur_date)
            and cur_date[:4].isdigit()
            and hint.folder_date.startswith(cur_date[:4])
        ):
            out["DATE"] = [hint.folder_date]
            changed.append("DATE")

    return out, changed


def _analyze_release_folder_artists(
    scanned: list[_ScannedTrack],
    cfg: OrganizerConfig,
) -> tuple[dict[Path, str], set[Path]]:
    """Analyze artist unity per logical source folder (release_root).

    Returns:
        inferred_aa: mapping release_root -> inferred ALBUMARTIST
        forced_va_roots: set of release_root paths that contain multiple artists or compilation markers
                         and MUST be unified under cfg.tags.various_artists_name ('Various Artist')
                         so files in one source folder NEVER split into multiple folders.
    """
    groups: dict[Path, list[_ScannedTrack]] = defaultdict(list)
    for item in scanned:
        groups[item.release_root].append(item)

    inferred: dict[Path, str] = {}
    forced_va: set[Path] = set()
    va_names_lower = {"various artist", "various artists", cfg.tags.various_artists_name.lower()}

    for root, items in groups.items():
        album_artists: dict[str, str] = {}
        artists: dict[str, str] = {}
        effective_artists: dict[str, str] = {}
        is_compilation = False

        for item in items:
            upper = {k.upper(): v for k, v in item.working_tags.items()}
            comp = extract_first(upper, "COMPILATION")
            if comp and comp.lower() in ("1", "true", "yes"):
                is_compilation = True

            aa_raw = extract_first(upper, "ALBUMARTIST")
            ar_raw = extract_first(upper, "ARTIST")
            aa = clean_string(aa_raw, cfg.tags) if aa_raw else None
            ar = clean_string(ar_raw, cfg.tags) if ar_raw else None

            if aa:
                if aa.lower() in va_names_lower:
                    is_compilation = True
                else:
                    album_artists.setdefault(aa.lower(), aa)
            if ar:
                artists.setdefault(ar.lower(), ar)

            eff = aa or ar
            if eff and eff.lower() not in va_names_lower:
                effective_artists.setdefault(eff.lower(), eff)

        if is_compilation or len(album_artists) > 1 or len(effective_artists) > 1 or (
            not album_artists and len(artists) > 1
        ):
            inferred[root] = cfg.tags.various_artists_name
            forced_va.add(root)
            logger.info(
                "[MULTI-ARTIST FOLDER] %s -> unifying under %r (%d track(s))",
                root,
                cfg.tags.various_artists_name,
                len(items),
            )
        elif len(album_artists) == 1:
            inferred[root] = next(iter(album_artists.values()))
        elif len(artists) == 1:
            inferred[root] = next(iter(artists.values()))

    return inferred, forced_va


def _select_unified_folder_album_and_date(
    rel_items: list[_PreparedTrack],
    release_root: Path,
    input_dir: Path,
) -> tuple[str, ParsedDate | None]:
    """Select one consistent album name and release date for all tracks from the same source folder."""
    album_counts: Counter[str] = Counter()
    album_display: dict[str, str] = {}
    for t in rel_items:
        key = t.album.strip().lower()
        if key:
            album_counts[key] += 1
            album_display.setdefault(key, t.album.strip())

    unified_album = rel_items[0].album
    used_folder_fallback = False
    if len(album_counts) == 1:
        unified_album = album_display[next(iter(album_counts))]
    elif album_counts:
        top_key, top_cnt = album_counts.most_common(1)[0]
        # Use majority album name if >= 50% of tracks agree (and at least 2 tracks);
        # otherwise (e.g. mixed playlist folder where every track is from a different album),
        # keep the source folder's own name so everything stays cleanly in one folder.
        if top_cnt * 2 >= len(rel_items) and top_cnt >= 2:
            unified_album = album_display[top_key]
        elif release_root != input_dir:
            folder_hint = extract_hints_from_path(release_root / "_dummy.flac", input_dir, {})
            unified_album = folder_hint.album or release_root.name
            used_folder_fallback = True
        else:
            unified_album = album_display[top_key]

    date_counts: Counter[ParsedDate] = Counter(t.date for t in rel_items if t.date is not None)
    unified_date: ParsedDate | None = None
    if date_counts:
        top_date_cnt = date_counts.most_common(1)[0][1]
        if not used_folder_fallback or len(date_counts) == 1 or (
            top_date_cnt * 2 >= len(rel_items) and top_date_cnt >= 2
        ):
            def _date_rank(d: ParsedDate) -> tuple[int, int, int, int, int]:
                precision = (1 if d.month is not None else 0) + (1 if d.day is not None else 0)
                return (date_counts[d], precision, d.year, d.month or 0, d.day or 0)

            unified_date = max(date_counts.keys(), key=_date_rank)

    return unified_album, unified_date


def _prune_empty_directories(root_dir: Path, ignore_dirs: list[str]) -> list[Path]:
    removed: list[Path] = []
    root_resolved = root_dir.resolve()
    for current, dirs, files in os.walk(root_dir, topdown=False):
        cur_path = Path(current)
        if cur_path.resolve() == root_resolved:
            continue
        if any(_is_ignored_dir(part, ignore_dirs) for part in cur_path.relative_to(root_dir).parts):
            continue
        try:
            if not any(cur_path.iterdir()):
                cur_path.rmdir()
                removed.append(cur_path)
        except OSError:
            pass
    return removed


def organize_library(
    input_dir: Path,
    output_dir: Path,
    cfg: OrganizerConfig,
    lookup_client: MetadataLookupClient | None = None,
    progress: ProgressReporter | None = None,
) -> OrganizeReport:
    """Scan, resolve missing tags online, normalize tags, organize paths with quality badges, sidecars, and ReplayGain."""
    cfg.validate()
    input_dir = input_dir.resolve()
    output_dir = output_dir.resolve()

    if not input_dir.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {input_dir}")

    prog = progress if progress is not None else ProgressReporter(enabled=False)
    total_steps = 6

    report = OrganizeReport(
        input_dir=input_dir,
        output_dir=output_dir,
        mode=cfg.mode,
        dry_run=cfg.dry_run,
    )

    rg_backend: str | None = None
    if cfg.replaygain.enabled:
        rg_backend = resolve_backend(cfg.replaygain.backend)

    client: MetadataLookupClient | None = None
    if cfg.lookup.enabled:
        client = lookup_client or MetadataLookupClient(cfg.lookup)

    logger.info(
        "Starting flac-organizer: input=%s output=%s mode=%s dry_run=%s lookup=%s force_lookup=%s rg=%s quality_suffix=%s",
        input_dir,
        output_dir,
        cfg.mode,
        cfg.dry_run,
        ",".join(cfg.lookup.providers) if cfg.lookup.enabled else "disabled",
        cfg.lookup.force_update,
        rg_backend or "disabled",
        cfg.naming.append_quality_suffix,
    )

    # 1. Discover & inspect all supported audio files (excluding Synology #recycle, @eaDir, etc.)
    audio_paths, ignored_dirs = _discover_audio_files(input_dir, cfg.ignore_dirs)
    report.ignored_dirs.extend(ignored_dirs)

    prog.start_step(1, total_steps, "오디오 스캔 & 메타데이터 읽기", len(audio_paths))
    scanned: list[_ScannedTrack] = []
    for idx, src in enumerate(audio_paths, start=1):
        try:
            spec, raw_tags = read_audio_info_and_tags(src)
        except Exception as exc:
            msg = f"Failed to read audio metadata ({src}): {exc}"
            report.errors.append(msg)
            logger.error("[ERROR] %s", msg)
            report.tracks.append(
                TrackPlan(
                    source=src,
                    destination=None,
                    album_dir=None,
                    normalized_tags={},
                    tag_diffs=[],
                    codec=src.suffix.lower().lstrip("."),
                    status="error",
                    action_level="error",
                    replaygain_status="error",
                    message=str(exc),
                )
            )
            prog.update(idx, src.name)
            continue

        upper = {k.upper(): v for k, v in raw_tags.items()}
        working = dict(upper)
        tag_issue = "ok"
        tag_issue_detail = ""

        if spec.tag_read_error is not None:
            tag_issue = "unreadable"
            tag_issue_detail = spec.tag_read_error
            working = {}
            logger.warning(
                "[TAG UNREADABLE] %s (%s) -> will look up album/track from folder & filename",
                src,
                spec.tag_read_error,
            )
        else:
            garbled_core = find_garbled_tags(upper, ("TITLE", "ALBUM", "ARTIST", "ALBUMARTIST"))
            garbled_extra = find_garbled_tags(
                upper, tuple(k for k in upper.keys() if k not in ("TITLE", "ALBUM", "ARTIST", "ALBUMARTIST"))
            )
            for gk in garbled_core + garbled_extra:
                working.pop(gk, None)
            if garbled_core:
                tag_issue = "garbled"
                tag_issue_detail = f"broken encoding in {', '.join(garbled_core)}"
                logger.warning(
                    "[TAG GARBLED] %s (%s) -> will look up album/track from folder & filename",
                    src,
                    tag_issue_detail,
                )
            elif _missing_core_tags(working, cfg, is_disc_image=spec.is_disc_image):
                tag_issue = "missing"

        album_raw = extract_first(working, "ALBUM") or ""
        album_key = (src.parent, clean_string(album_raw, cfg.tags).lower())
        scanned.append(
            _ScannedTrack(
                source=src,
                spec=spec,
                original_raw_tags=raw_tags,
                working_tags=working,
                album_key=album_key,
                release_root=_release_root_dir(src, input_dir),
                folder_disc_num=_extract_folder_disc_num(src, input_dir),
                tag_issue=tag_issue,
                tag_issue_detail=tag_issue_detail,
            )
        )
        prog.update(idx, src.name)
    prog.finish_step()

    # 2. Online metadata lookup (missing/garbled/unreadable tags, or ALL files when force_update=True)
    if client is not None:
        lookup_tracks_by_folder: dict[Path, list[_ScannedTrack]] = defaultdict(list)
        lookup_disc_images: list[_ScannedTrack] = []

        for item in scanned:
            has_missing = _missing_core_tags(
                item.working_tags, cfg, is_disc_image=item.spec.is_disc_image
            )
            if (
                cfg.lookup.force_update
                or has_missing
                or item.tag_issue in ("garbled", "unreadable")
            ):
                if item.spec.is_disc_image:
                    lookup_disc_images.append(item)
                else:
                    lookup_tracks_by_folder[item.source.parent].append(item)

        lookup_total = sum(len(v) for v in lookup_tracks_by_folder.values()) + len(lookup_disc_images)
        lookup_tag = "[LOOKUP FORCE]" if cfg.lookup.force_update else "[LOOKUP]"

        if lookup_total == 0:
            prog.start_step(2, total_steps, "온라인 태그 조회", 0)
        else:
            providers = list(cfg.lookup.providers)
            provider_labels = {
                "itunes": "iTunes 조회",
                "discogs": "Discogs 조회",
                "musicbrainz": "MusicBrainz 조회",
            }
            total_substeps = 2 + len(providers)

            # Step 2-1: Extract & refine hints from tags / folder / split filenames
            prog.start_substep(2, 1, total_substeps, "힌트 추출 (태그/폴더/파일명)", lookup_total)
            folder_hints_map: dict[Path, list[TrackHints]] = {}
            disc_hints_map: dict[Path, TrackHints] = {}
            hint_done = 0

            for folder, items in sorted(lookup_tracks_by_folder.items()):
                hints_list: list[TrackHints] = []
                for it in items:
                    hints_list.append(
                        extract_hints_from_path(
                            it.source,
                            input_dir,
                            it.working_tags,
                            ignore_existing_tags=(it.tag_issue == "unreadable"),
                        )
                    )
                    hint_done += 1
                    prog.update(hint_done, it.source.name)
                client.refine_folder_hints(hints_list)
                folder_hints_map[folder] = hints_list
                logger.info(
                    "%s Resolving %d track(s) in %s via %s",
                    lookup_tag,
                    len(items),
                    folder,
                    ",".join(providers),
                )

            for it in lookup_disc_images:
                disc_hints_map[it.source] = extract_hints_from_path(
                    it.source,
                    input_dir,
                    it.working_tags,
                    ignore_existing_tags=(it.tag_issue == "unreadable"),
                )
                hint_done += 1
                prog.update(hint_done, it.source.name)
            prog.finish_step()

            # Step 2-2 .. 2-(1+len(providers)): Per-provider whole-folder lookup with live progress
            # Never splits leftover tracks piecemeal across providers; sends the full folder (all N tracks)
            # to the next provider until a complete, close-track-count, native-script album is confirmed.
            folder_states: dict[Path, FolderLookupState] = {
                f: FolderLookupState(folder_script=detect_folder_script_hint(hints_list))
                for f, hints_list in folder_hints_map.items()
            }
            disc_states: dict[Path, FolderLookupState] = {
                it.source: FolderLookupState(
                    folder_script=detect_folder_script_hint([disc_hints_map[it.source]])
                )
                for it in lookup_disc_images
            }

            for p_idx, provider in enumerate(providers, start=2):
                p_label = provider_labels.get(provider, f"{provider} 조회")
                pending_folders: list[tuple[Path, list[TrackHints]]] = [
                    (folder, hints_list)
                    for folder, hints_list in sorted(folder_hints_map.items())
                    if not folder_states[folder].finalized
                ]
                pending_discs = [
                    it for it in lookup_disc_images if not disc_states[it.source].finalized
                ]
                pending_total = sum(len(h) for _, h in pending_folders) + len(pending_discs)

                prog.start_substep(
                    2,
                    p_idx,
                    total_substeps,
                    p_label,
                    pending_total,
                    empty_reason="이전 단계에서 완료",
                )
                if pending_total == 0:
                    continue

                checked_paths: set[Path] = set()
                provider_hits = 0

                for folder, hints_list in pending_folders:
                    folder_label = folder.name or str(folder)
                    if prog.inline:
                        prog.update(
                            len(checked_paths),
                            f"조회 중: {folder_label} ({len(hints_list)}곡)",
                            force=True,
                        )

                    def _on_track(path: Path, name: str, fl: str = folder_label) -> None:
                        checked_paths.add(path)
                        prog.update(len(checked_paths), f"[{fl}] {name}")

                    matched = client.lookup_folder_tracks_provider(
                        provider, hints_list, on_track_progress=_on_track
                    )
                    provider_hits += client.update_folder_lookup_state(
                        folder_states[folder], provider, matched, len(hints_list)
                    )
                    for h in hints_list:
                        if h.source not in checked_paths:
                            checked_paths.add(h.source)
                            prog.update(len(checked_paths), f"[{folder_label}] {h.source.name}")

                for it in pending_discs:
                    hint = disc_hints_map[it.source]
                    if prog.inline:
                        prog.update(len(checked_paths), f"조회 중: {it.source.name}", force=True)
                    res = client.lookup_disc_image_provider(provider, hint)
                    if res is not None:
                        provider_hits += client.update_folder_lookup_state(
                            disc_states[it.source], provider, {it.source: res}, 1
                        )
                    checked_paths.add(it.source)
                    prog.update(len(checked_paths), it.source.name)

                prog.finish_step(detail=f"매칭 {provider_hits}곡")

            # Step 2-last: Finalize, apply native-language guard, and merge resolved tags
            prog.start_substep(2, total_substeps, total_substeps, "온라인 태그 병합 & 검증", lookup_total)
            merge_done = 0
            applied_cnt = 0
            kept_cnt = 0
            miss_cnt = 0

            def _apply_lookup_res(it: _ScannedTrack, res: TrackLookupResult | None) -> None:
                nonlocal applied_cnt, kept_cnt, miss_cnt
                had_complete_tags = (
                    it.tag_issue == "ok"
                    and not _missing_core_tags(
                        it.working_tags, cfg, is_disc_image=it.spec.is_disc_image
                    )
                )
                existing_native_kind = _tags_native_script_kind(it.working_tags)
                if res and res.provider != "not_found" and res.tags:
                    if (
                        had_complete_tags
                        and existing_native_kind is not None
                        and not _has_matching_native_script(res.tags, existing_native_kind)
                    ):
                        it.tag_source = "existing"
                        it.lookup_detail = (
                            f"online ({res.provider}) had no native ({existing_native_kind}) tags "
                            "-> kept existing native tags"
                        )
                        kept_cnt += 1
                        logger.info(
                            "[LOOKUP KEPT NATIVE] %s -> %s",
                            it.source.name,
                            it.lookup_detail,
                        )
                    else:
                        allow_en_jp = res.jp_artist_status in ("applied", "already_compliant")
                        it.working_tags = _merge_lookup_tags(
                            it.working_tags,
                            res.tags,
                            allow_en_artist_for_jp=allow_en_jp,
                        )
                        it.tag_source = res.provider
                        detail_suffix = ""
                        if it.tag_issue in ("garbled", "unreadable"):
                            detail_suffix = f" [repaired {it.tag_issue} tags]"
                        elif cfg.lookup.force_update and had_complete_tags:
                            detail_suffix = " [force-updated]"
                        it.lookup_detail = f"{res.detail}{detail_suffix}"
                        it.jp_artist_status = res.jp_artist_status
                        it.jp_artist_detail = res.jp_artist_detail
                        album_raw = extract_first(it.working_tags, "ALBUM") or ""
                        it.album_key = (it.source.parent, clean_string(album_raw, cfg.tags).lower())
                        applied_cnt += 1
                        logger.info(
                            "[LOOKUP OK] %s -> %s (%s) [jp_artist=%s]",
                            it.source.name,
                            res.provider,
                            it.lookup_detail,
                            res.jp_artist_status,
                        )
                else:
                    miss_detail = res.detail if res else "no online match"
                    if had_complete_tags:
                        it.tag_source = "existing"
                        it.lookup_detail = f"force-lookup miss (kept existing tags): {miss_detail}"
                        kept_cnt += 1
                        logger.info(
                            "[LOOKUP MISS -> KEPT EXISTING] %s -> %s",
                            it.source,
                            miss_detail,
                        )
                    else:
                        it.tag_source = "not_found"
                        if it.tag_issue in ("garbled", "unreadable") and it.tag_issue_detail:
                            it.lookup_detail = f"{it.tag_issue} ({it.tag_issue_detail}); {miss_detail}"
                        else:
                            it.lookup_detail = miss_detail
                        miss_cnt += 1
                        logger.warning("[LOOKUP MISS] %s -> %s", it.source, it.lookup_detail)

            for folder, items in sorted(lookup_tracks_by_folder.items()):
                finalized = client.finalize_folder_lookup_state(
                    folder_hints_map[folder], folder_states[folder]
                )
                for it in items:
                    _apply_lookup_res(it, finalized.get(it.source))
                    merge_done += 1
                    prog.update(merge_done, it.source.name)

            for it in lookup_disc_images:
                disc_finalized = client.finalize_folder_lookup_state(
                    [disc_hints_map[it.source]],
                    disc_states[it.source],
                    is_disc_image=True,
                )
                _apply_lookup_res(it, disc_finalized.get(it.source))
                merge_done += 1
                prog.update(merge_done, it.source.name)

            prog.finish_step(detail=f"반영 {applied_cnt}곡, 유지 {kept_cnt}곡, 미발견 {miss_cnt}곡")
    else:
        prog.start_step(2, total_steps, "온라인 태그 조회 (비활성)", 0)

    # 3. Analyze artist unity per logical source folder (release_root)
    # Multi-artist folders are always unified under cfg.tags.various_artists_name ('Various Artist')
    # so files inside a single source folder are NEVER split across multiple folders.
    inferred_aa, forced_va_roots = _analyze_release_folder_artists(scanned, cfg)

    # 3b. Upgrade English/Latin-only tags using Korean Hangul folder/filename info when online lookup
    #     returned English-only tags or missed (preserves existing Hangul/Japanese tags and VA compilations).
    reanalyze_artists = False
    for item in scanned:
        if _missing_core_tags(item.working_tags, cfg, is_disc_image=item.spec.is_disc_image):
            continue
        f_hint = extract_hints_from_path(
            item.source,
            input_dir,
            item.working_tags,
            ignore_existing_tags=(item.tag_issue == "unreadable"),
        )
        updated_kr, kr_fields = _apply_korean_folder_hints_to_tags(
            item.working_tags,
            f_hint,
            is_various_artists=(item.release_root in forced_va_roots),
        )
        if kr_fields:
            item.working_tags = updated_kr
            album_raw = extract_first(item.working_tags, "ALBUM") or ""
            item.album_key = (item.source.parent, clean_string(album_raw, cfg.tags).lower())
            note = f"[folder KR -> {','.join(kr_fields)}]"
            item.lookup_detail = f"{item.lookup_detail} {note}".strip()
            logger.info(
                "[FOLDER-KR-TAG] %s -> applied Hangul from folder/filename (%s)",
                item.source.name,
                ",".join(kr_fields),
            )
            if "ALBUMARTIST" in kr_fields or "ARTIST" in kr_fields:
                reanalyze_artists = True

    if reanalyze_artists:
        inferred_aa, forced_va_roots = _analyze_release_folder_artists(scanned, cfg)

    # 4. Apply Japanese artist rule + normalize tags
    # Group strictly by release_root so every organized track from one source folder stays in ONE folder.
    prog.start_step(3, total_steps, "태그 정규화 & 아티스트 규칙", len(scanned))
    prepared_by_release: dict[Path, list[_PreparedTrack]] = defaultdict(list)
    rg_only_tracks: list[TrackPlan] = []

    for norm_idx, item in enumerate(scanned, start=1):
        # Force ALBUMARTIST='Various Artist' on multi-artist folders before JP artist rule & normalization
        if item.release_root in forced_va_roots:
            item.working_tags["ALBUMARTIST"] = [cfg.tags.various_artists_name]

        if (
            client is not None
            and cfg.lookup.normalize_japanese_artist
            and item.tag_source == "existing"
            and not _missing_core_tags(item.working_tags, cfg, is_disc_image=item.spec.is_disc_image)
        ):
            if cfg.tags.fill_missing_albumartist and "ALBUMARTIST" not in item.working_tags:
                cand_aa = inferred_aa.get(item.release_root) or extract_first(item.working_tags, "ARTIST")
                if cand_aa:
                    item.working_tags["ALBUMARTIST"] = [cand_aa]
            updated_tags, jp_st, jp_dt = client.apply_japanese_artist_rule(item.working_tags)
            item.working_tags = updated_tags
            item.jp_artist_status = jp_st
            item.jp_artist_detail = jp_dt
            if jp_st in ("applied", "unresolved"):
                logger.info("[JP-ARTIST %s] %s -> %s", jp_st.upper(), item.source.name, jp_dt)

        norm_tags, _ = normalize_tags(
            item.working_tags,
            cfg.tags,
            inferred_albumartist=inferred_aa.get(item.release_root),
        )
        if item.release_root in forced_va_roots:
            norm_tags["ALBUMARTIST"] = [cfg.tags.various_artists_name]

        diffs = (
            _compute_tag_diffs(item.original_raw_tags, norm_tags)
            if item.spec.is_tag_writable
            else []
        )
        artist, album, date, track_num, disc_num, disc_total, title = extract_naming_fields(
            norm_tags, cfg.naming
        )

        missing = _missing_core_tags(norm_tags, cfg, is_disc_image=item.spec.is_disc_image)
        if missing:
            q_single = (
                format_album_quality_suffix([item.spec]) if cfg.naming.append_quality_suffix else ""
            )
            reason = f"Missing required tag(s): {', '.join(missing)}"
            if item.tag_source == "existing":
                item.tag_source = "not_found"
            detail_suffix = f" ({item.lookup_detail})" if item.lookup_detail else ""

            if (
                cfg.replaygain.enabled
                and cfg.replaygain.fallback_on_missing_tags
                and item.spec.replaygain_supported
            ):
                if cfg.mode == "copy" and input_dir != output_dir:
                    rel = item.source.relative_to(input_dir)
                    dst = (
                        output_dir / cfg.untagged_subdir / rel
                        if cfg.untagged_subdir
                        else output_dir / rel
                    )
                    rg_dir = dst.parent
                else:
                    dst = item.source
                    rg_dir = item.source.parent

                warn_msg = f"ReplayGain-only fallback for {item.source}: {reason}{detail_suffix}"
                report.warnings.append(warn_msg)
                logger.warning("[RG-ONLY] %s", warn_msg)
                rg_only_tracks.append(
                    TrackPlan(
                        source=item.source,
                        destination=dst,
                        album_dir=rg_dir,
                        normalized_tags=item.original_raw_tags,
                        tag_diffs=[],
                        codec=item.spec.codec,
                        quality_suffix=q_single,
                        is_tag_writable=item.spec.is_tag_writable,
                        is_disc_image=item.spec.is_disc_image,
                        status="planned",
                        action_level="replaygain_only",
                        tag_source=item.tag_source,
                        tag_issue=item.tag_issue,
                        lookup_detail=item.lookup_detail,
                        jp_artist_status="not_applicable",
                        message=f"tags not found -> ReplayGain only ({reason})",
                    )
                )
            else:
                rg_st = (
                    "disabled"
                    if not cfg.replaygain.enabled
                    else ("unsupported" if not item.spec.replaygain_supported else "skipped")
                )
                report.warnings.append(f"Skipped {item.source}: {reason}{detail_suffix}")
                logger.warning("[SKIP] %s: %s%s", item.source, reason, detail_suffix)
                report.tracks.append(
                    TrackPlan(
                        source=item.source,
                        destination=None,
                        album_dir=None,
                        normalized_tags=norm_tags,
                        tag_diffs=diffs,
                        codec=item.spec.codec,
                        quality_suffix=q_single,
                        is_tag_writable=item.spec.is_tag_writable,
                        is_disc_image=item.spec.is_disc_image,
                        status="skipped",
                        action_level="skipped",
                        tag_source=item.tag_source,
                        tag_issue=item.tag_issue,
                        lookup_detail=item.lookup_detail,
                        jp_artist_status=item.jp_artist_status,
                        jp_artist_detail=item.jp_artist_detail,
                        replaygain_status=rg_st,
                        message=reason,
                    )
                )
            prog.update(norm_idx, item.source.name)
            continue

        assert artist is not None and album is not None
        artist_dir = sanitize_component(artist, cfg.naming)
        base_album_dir_name = format_album_folder(album, date, cfg.naming, quality_suffix="")
        prepared_by_release[item.release_root].append(
            _PreparedTrack(
                source=item.source,
                spec=item.spec,
                quality_suffix="",
                normalized_tags=norm_tags,
                tag_diffs=diffs,
                artist=artist,
                album=album,
                date=date,
                track_num=track_num,
                disc_num=disc_num,
                disc_total=disc_total,
                folder_disc_num=item.folder_disc_num,
                title=title,
                artist_dir=artist_dir,
                base_album_dir_name=base_album_dir_name,
                release_root=item.release_root,
                tag_source=item.tag_source,
                tag_issue=item.tag_issue,
                lookup_detail=item.lookup_detail,
                jp_artist_status=item.jp_artist_status,
                jp_artist_detail=item.jp_artist_detail,
            )
        )
        prog.update(norm_idx, item.source.name)
    prog.finish_step()

    # Keep all tracks from a single release_root unified into ONE target album folder:
    # - Multiple artists -> Various Artist (with ALBUMARTIST unified on every track)
    # - Inconsistent album/date tags inside one folder -> unified folder album name & date
    # - Mixed codecs/qualities -> majority quality badge + '(v)'
    orig_raw_by_src = {it.source: it.original_raw_tags for it in scanned}
    prepared_by_album: dict[tuple[str, str], list[_PreparedTrack]] = defaultdict(list)

    for rel_root, rel_items in sorted(prepared_by_release.items()):
        distinct_artist_dirs = {t.artist_dir.lower() for t in rel_items}
        is_multi_artist_release = rel_root in forced_va_roots or len(distinct_artist_dirs) > 1

        if is_multi_artist_release:
            unified_artist = cfg.tags.various_artists_name
            unified_artist_dir = sanitize_component(unified_artist, cfg.naming)
        else:
            unified_artist = rel_items[0].artist
            unified_artist_dir = rel_items[0].artist_dir

        unified_album, unified_date = _select_unified_folder_album_and_date(
            rel_items, rel_root, input_dir
        )
        q_suffix = (
            format_album_quality_suffix([t.spec for t in rel_items])
            if cfg.naming.append_quality_suffix
            else ""
        )
        final_album_dir_name = format_album_folder(
            unified_album, unified_date, cfg.naming, quality_suffix=q_suffix
        )

        for t in rel_items:
            t.artist = unified_artist
            t.artist_dir = unified_artist_dir
            t.album = unified_album
            t.date = unified_date
            t.quality_suffix = q_suffix
            t.album_dir_name = final_album_dir_name
            if is_multi_artist_release and t.normalized_tags.get("ALBUMARTIST") != [unified_artist]:
                t.normalized_tags["ALBUMARTIST"] = [unified_artist]
                if t.spec.is_tag_writable:
                    t.tag_diffs = _compute_tag_diffs(
                        orig_raw_by_src.get(t.source, {}), t.normalized_tags
                    )
            prepared_by_album[(unified_artist_dir, final_album_dir_name)].append(t)

    # 5. Determine multi-disc status & DISC1/DISC2 vs flat placement per album
    planned_tracks: list[TrackPlan] = []
    for (artist_dir, album_dir_name), items in sorted(prepared_by_album.items()):
        effective_disc_nums = {
            (t.disc_num or t.folder_disc_num)
            for t in items
            if (t.disc_num or t.folder_disc_num) is not None
        }
        has_disc_total_gt1 = any(t.disc_total is not None and t.disc_total > 1 for t in items)
        has_disc_num_gt1 = any(
            (t.disc_num or t.folder_disc_num or 0) > 1 for t in items
        )
        is_multi_disc = has_disc_total_gt1 or has_disc_num_gt1 or len(effective_disc_nums) > 1

        # Flatten multi-disc into the parent album folder ONLY when all files are individual
        # tracks and carry %disc%%track%. %title% (e.g. 101. Title, 201. Title) in their filenames.
        # Otherwise (e.g., --no-disc-prefix, missing DISCNUMBER tags on CD1/CD2 tracks, or multi-disc .iso),
        # organize under DISC1/, DISC2/ subfolders while keeping quality suffix on parent album folder only.
        all_tracks_have_disc_filename = (
            not any(t.spec.is_disc_image for t in items)
            and cfg.naming.disc_prefix_in_filename
            and all(
                t.disc_num is not None and t.disc_num > 0 and t.track_num is not None
                for t in items
            )
        )
        use_disc_subdir = is_multi_disc and not all_tracks_have_disc_filename
        use_disc_prefix = (
            (is_multi_disc and all_tracks_have_disc_filename) or cfg.naming.always_disc_prefix
        )

        valid_track_nums = [t.track_num for t in items if t.track_num is not None]
        max_track_num = max(valid_track_nums) if valid_track_nums else 99
        album_dir = output_dir / artist_dir / album_dir_name

        for t in items:
            rel_path = build_relative_target(
                artist=t.artist,
                album=t.album,
                date=t.date,
                track_num=t.track_num,
                title=t.title,
                disc_num=t.disc_num,
                is_multi_disc=is_multi_disc,
                cfg=cfg.naming,
                max_track_num=max_track_num,
                ext=t.spec.ext,
                quality_suffix=t.quality_suffix,
                is_disc_image=t.spec.is_disc_image,
                use_disc_prefix=use_disc_prefix,
                use_disc_subdir=use_disc_subdir,
                folder_disc_num=t.folder_disc_num,
            )
            dst = output_dir / rel_path
            planned_tracks.append(
                TrackPlan(
                    source=t.source,
                    destination=dst,
                    album_dir=album_dir,
                    normalized_tags=t.normalized_tags,
                    tag_diffs=t.tag_diffs,
                    is_multi_disc=is_multi_disc,
                    codec=t.spec.codec,
                    quality_suffix=t.quality_suffix,
                    is_tag_writable=t.spec.is_tag_writable,
                    is_disc_image=t.spec.is_disc_image,
                    tag_source=t.tag_source,
                    tag_issue=t.tag_issue,
                    lookup_detail=t.lookup_detail,
                    jp_artist_status=t.jp_artist_status,
                    jp_artist_detail=t.jp_artist_detail,
                )
            )

    # 6. Detect intra-batch destination collisions (case-insensitive safe)
    dest_counts: dict[str, list[TrackPlan]] = defaultdict(list)
    for plan in planned_tracks:
        assert plan.destination is not None
        dest_counts[os.path.normcase(str(plan.destination))].append(plan)

    for _, colliding in dest_counts.items():
        if len(colliding) > 1:
            sources_str = ", ".join(str(p.source) for p in colliding)
            msg = f"Destination collision -> {colliding[0].destination} from: {sources_str}"
            report.errors.append(msg)
            logger.error("[ERROR] %s", msg)
            for p in colliding:
                p.status = "error"
                p.action_level = "error"
                p.replaygain_status = "error"
                p.message = "destination collision with another source track"

    # 7. Plan sidecars
    if cfg.include_sidecars:
        _plan_sidecars(planned_tracks, report)

    # 8. Execute tag writes FIRST (verified), then commit filename/path rename or copy
    file_step_label = "태그 기록 & 파일 정리 (미리보기)" if cfg.dry_run else "태그 기록 & 파일 정리"
    prog.start_step(4, total_steps, file_step_label, len(planned_tracks) + len(rg_only_tracks))
    file_done = 0

    touched_albums: dict[Path, list[tuple[Path, TrackPlan]]] = defaultdict(list)
    for plan in planned_tracks:
        report.tracks.append(plan)
        if plan.status != "planned":
            file_done += 1
            prog.update(file_done, plan.source.name)
            continue
        assert plan.destination is not None and plan.album_dir is not None

        same_file = plan.source == plan.destination or _is_same_file(plan.source, plan.destination)
        if not same_file and plan.destination.exists():
            plan.status = "skipped"
            plan.action_level = "skipped"
            plan.replaygain_status = "skipped"
            plan.message = "destination file already exists"
            report.warnings.append(
                f"Skipped {plan.source} -> {plan.destination}: destination already exists"
            )
            logger.warning("[SKIP] %s -> %s: destination already exists", plan.source, plan.destination)
            file_done += 1
            prog.update(file_done, plan.source.name)
            continue

        needs_file_op = plan.source != plan.destination
        needs_tag_write = bool(plan.tag_diffs) and plan.is_tag_writable

        if not needs_file_op and not needs_tag_write:
            plan.status = "unchanged"
            plan.action_level = "unchanged"
            plan.message = "already normalized"
            touched_albums[plan.album_dir].append((plan.destination, plan))
            file_done += 1
            prog.update(file_done, plan.destination.name)
            continue

        if cfg.dry_run:
            actions: list[str] = []
            if needs_tag_write:
                actions.append(f"update {len(plan.tag_diffs)} tag(s)")
            if needs_file_op:
                actions.append(cfg.mode)
            plan.status = "planned"
            plan.action_level = "full" if cfg.replaygain.enabled else "tag_and_path_only"
            plan.message = ", ".join(actions)
            touched_albums[plan.album_dir].append((plan.source, plan))
            file_done += 1
            prog.update(file_done, plan.destination.name)
            continue

        try:
            if cfg.mode == "move":
                # Tag-first guarantee: write and verify tags BEFORE renaming/moving the file.
                if needs_tag_write:
                    write_audio_tags(plan.source, plan.normalized_tags)
                    _verify_tags_updated(plan.source, plan.normalized_tags)
                if needs_file_op:
                    _safe_move(plan.source, plan.destination)
            else:
                # Copy mode (source may be :ro): stage copy -> write & verify tags -> atomic rename to final filename.
                if needs_file_op and needs_tag_write:
                    plan.destination.parent.mkdir(parents=True, exist_ok=True)
                    tmp_stage = (
                        plan.destination.parent
                        / f".flac_org_stage_{uuid.uuid4().hex}{plan.destination.suffix}"
                    )
                    try:
                        shutil.copy2(str(plan.source), str(tmp_stage))
                        write_audio_tags(tmp_stage, plan.normalized_tags)
                        _verify_tags_updated(tmp_stage, plan.normalized_tags)
                        shutil.move(str(tmp_stage), str(plan.destination))
                    except Exception:
                        if tmp_stage.exists():
                            try:
                                tmp_stage.unlink()
                            except OSError:
                                pass
                        raise
                elif needs_file_op:
                    _safe_copy(plan.source, plan.destination)
                elif needs_tag_write:
                    write_audio_tags(plan.destination, plan.normalized_tags)
                    _verify_tags_updated(plan.destination, plan.normalized_tags)

            plan.status = "done"
            plan.action_level = "full" if cfg.replaygain.enabled else "tag_and_path_only"
            actions_done: list[str] = []
            if needs_tag_write:
                actions_done.append(f"updated {len(plan.tag_diffs)} tag(s)")
            if needs_file_op:
                actions_done.append("copied" if cfg.mode == "copy" else "moved")
            plan.message = ", ".join(actions_done)
            touched_albums[plan.album_dir].append((plan.destination, plan))
        except Exception as exc:
            plan.status = "error"
            plan.action_level = "error"
            plan.replaygain_status = "error"
            plan.message = str(exc)
            report.errors.append(f"Failed processing {plan.source}: {exc}")
            logger.error("[ERROR] Failed processing %s: %s", plan.source, exc)
        file_done += 1
        prog.update(file_done, plan.destination.name if plan.destination else plan.source.name)

    # 9. Execute ReplayGain-only fallback file handling
    for plan in rg_only_tracks:
        report.tracks.append(plan)
        assert plan.destination is not None and plan.album_dir is not None

        if cfg.dry_run:
            touched_albums[plan.album_dir].append((plan.source, plan))
            file_done += 1
            prog.update(file_done, plan.source.name)
            continue

        try:
            if plan.source != plan.destination and not _is_same_file(plan.source, plan.destination):
                if not plan.destination.exists():
                    _safe_copy(plan.source, plan.destination)
            plan.status = "done"
            touched_albums[plan.album_dir].append((plan.destination, plan))
        except Exception as exc:
            plan.status = "error"
            plan.action_level = "error"
            plan.replaygain_status = "error"
            plan.message = str(exc)
            report.errors.append(f"Failed ReplayGain-only preparation for {plan.source}: {exc}")
            logger.error("[ERROR] Failed ReplayGain-only prep for %s: %s", plan.source, exc)
        file_done += 1
        prog.update(file_done, plan.source.name)
    prog.finish_step()

    # 10. Execute sidecar operations
    prog.start_step(5, total_steps, "동반 파일(Sidecar) 정리", len(report.sidecars))
    for sc_idx, sc in enumerate(report.sidecars, start=1):
        if sc.status != "planned":
            prog.update(sc_idx, sc.source.name)
            continue
        if sc.source == sc.destination or _is_same_file(sc.source, sc.destination):
            sc.status = "skipped"
            sc.message = "already in place"
            prog.update(sc_idx, sc.source.name)
            continue
        if sc.destination.exists():
            sc.status = "skipped"
            sc.message = "destination already exists"
            prog.update(sc_idx, sc.source.name)
            continue
        if cfg.dry_run:
            sc.message = f"would {cfg.mode}"
            prog.update(sc_idx, sc.destination.name)
            continue
        try:
            if cfg.mode == "copy":
                _safe_copy(sc.source, sc.destination)
            else:
                _safe_move(sc.source, sc.destination)
            sc.status = "done"
            sc.message = "copied" if cfg.mode == "copy" else "moved"
        except Exception as exc:
            sc.status = "error"
            sc.message = str(exc)
            report.errors.append(f"Failed sidecar {sc.source}: {exc}")
            logger.error("[ERROR] Failed sidecar %s: %s", sc.source, exc)
        prog.update(sc_idx, sc.destination.name)
    prog.finish_step()

    # 11. Apply ReplayGain per target album directory (including DISC1/DISC2 subfolders)
    if cfg.replaygain.enabled and rg_backend is not None:
        rg_label = (
            f"ReplayGain 계산 ({rg_backend}, 미리보기)"
            if cfg.dry_run
            else f"ReplayGain 계산 ({rg_backend})"
        )
        prog.start_step(6, total_steps, rg_label, len(touched_albums))
        for rg_idx, (album_dir, entries) in enumerate(sorted(touched_albums.items()), start=1):
            track_paths = [p for p, _ in entries]
            track_plans = [pl for _, pl in entries]

            if not cfg.dry_run and album_dir.is_dir():
                album_audio = _collect_album_audio_files(album_dir, cfg.ignore_dirs)
            else:
                album_audio = sorted(track_paths)

            rg_result = apply_album_replaygain(
                album_dir=album_dir,
                audio_files=album_audio,
                cfg=cfg.replaygain,
                backend=rg_backend,
                dry_run=cfg.dry_run,
            )
            report.replaygain.append(rg_result)
            for pl in track_plans:
                pl.replaygain_status = rg_result.status
                if rg_result.status in ("error", "unsupported") and pl.action_level == "full":
                    pl.action_level = "tag_and_path_only"
                elif rg_result.status == "error" and pl.action_level == "replaygain_only":
                    pl.status = "error"
                    pl.action_level = "error"

            if rg_result.status == "error":
                report.errors.append(f"ReplayGain failed for {album_dir}: {rg_result.message}")
                logger.error("[RG ERROR] %s: %s", album_dir, rg_result.message)
            else:
                logger.info(
                    "[RG %s] %s (%d tracks, %s: %s)",
                    rg_result.status.upper(),
                    album_dir,
                    rg_result.track_count,
                    rg_result.backend,
                    rg_result.message,
                )
            prog.update(rg_idx, album_dir.name)
        prog.finish_step()
    else:
        prog.start_step(6, total_steps, "ReplayGain 계산 (비활성)", 0)
        for plan in report.tracks:
            if plan.replaygain_status == "pending":
                plan.replaygain_status = "disabled"

    # Log per-track reflection summary
    for t in report.tracks:
        logger.info(
            "[TRACK] level=%s status=%s codec=%s badge=%r tag_source=%s jp_artist=%s rg=%s | %s%s",
            t.action_level,
            t.status,
            t.codec,
            t.quality_suffix,
            t.tag_source,
            t.jp_artist_status,
            t.replaygain_status,
            t.source,
            f" -> {t.destination}" if t.destination and t.destination != t.source else "",
        )

    # 12. Optionally prune empty source directories after move (never touching ignored dirs)
    if cfg.mode == "move" and cfg.prune_empty_dirs and not cfg.dry_run:
        report.removed_dirs = _prune_empty_directories(input_dir, cfg.ignore_dirs)

    counts = report.summary_counts()
    logger.info(
        "Completed: total=%d full=%d tag+path=%d rg_only=%d unchanged=%d skipped=%d errors=%d "
        "lookup(itunes=%d,discogs=%d,mb=%d,miss=%d) jp_artist(applied=%d,compliant=%d,unresolved=%d) "
        "ignored_dirs=%d",
        counts["tracks_total"],
        counts["action_full"],
        counts["action_tag_and_path_only"],
        counts["action_replaygain_only"],
        counts["action_unchanged"],
        counts["tracks_skipped"],
        counts["tracks_error"],
        counts["tag_source_itunes"],
        counts["tag_source_discogs"],
        counts["tag_source_musicbrainz"],
        counts["tag_source_not_found"],
        counts["jp_artist_applied"],
        counts["jp_artist_already_compliant"],
        counts["jp_artist_unresolved"],
        counts["ignored_dirs"],
    )

    return report


def _plan_sidecars(planned_tracks: list[TrackPlan], report: OrganizeReport) -> None:
    """Attach track-matched (.lrc/.srt/.vtt) and album-level sidecars to the report."""
    handled_sources: set[Path] = set()
    planned_dests: set[str] = set()
    src_dir_to_albums: dict[Path, set[Path]] = defaultdict(set)

    for track in planned_tracks:
        if track.status != "planned" or track.destination is None or track.album_dir is None:
            continue
        src_dir_to_albums[track.source.parent].add(track.album_dir)

        for ext in TRACK_SIDECAR_EXTS:
            for candidate in (
                track.source.with_suffix(ext),
                track.source.with_suffix(ext.upper()),
            ):
                if candidate.is_file() and candidate not in handled_sources:
                    dst = track.destination.with_suffix(candidate.suffix.lower())
                    key = os.path.normcase(str(dst))
                    if key not in planned_dests:
                        handled_sources.add(candidate)
                        planned_dests.add(key)
                        report.sidecars.append(
                            SidecarPlan(source=candidate, destination=dst, kind="track")
                        )

    for src_dir, target_albums in sorted(src_dir_to_albums.items()):
        if len(target_albums) != 1 or not src_dir.is_dir():
            continue
        target_album_dir = next(iter(target_albums))
        for entry in sorted(src_dir.iterdir()):
            if not entry.is_file() or entry in handled_sources:
                continue
            if entry.suffix.lower() not in ALBUM_SIDECAR_EXTS:
                continue
            dst = target_album_dir / entry.name
            key = os.path.normcase(str(dst))
            if key in planned_dests:
                continue
            handled_sources.add(entry)
            planned_dests.add(key)
            report.sidecars.append(
                SidecarPlan(source=entry, destination=dst, kind="album")
            )
