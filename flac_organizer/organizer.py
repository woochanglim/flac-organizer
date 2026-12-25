"""Core FLAC library organizer: scan, lookup, normalize tags, organize paths, sidecars, and ReplayGain."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import shutil
import uuid

from mutagen.flac import FLAC

from .config import OrganizerConfig
from .lookup import MetadataLookupClient, TrackHints, TrackLookupResult, extract_hints_from_path
from .naming import (
    build_relative_target,
    extract_naming_fields,
    format_album_folder,
    sanitize_component,
)
from .replaygain import ReplayGainResult, apply_album_replaygain, resolve_backend
from .tags import ParsedDate, TagDiff, clean_string, extract_first, normalize_tags


logger = logging.getLogger("flac_organizer")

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
    """Planned organization operation and stage-level reflection status for a single FLAC track."""

    source: Path
    destination: Path | None
    album_dir: Path | None
    normalized_tags: dict[str, list[str]]
    tag_diffs: list[TagDiff]
    is_multi_disc: bool = False
    status: str = "planned"  # planned | done | unchanged | skipped | error
    message: str = ""
    # Reflection-level tracking for detailed logs & JSON report
    tag_source: str = "existing"  # existing | musicbrainz | discogs | not_found
    lookup_detail: str = ""
    jp_artist_status: str = "not_applicable"  # applied | already_compliant | not_applicable | unresolved
    jp_artist_detail: str = ""
    action_level: str = "pending"  # full | tag_and_path_only | replaygain_only | unchanged | skipped | error
    replaygain_status: str = "pending"  # applied | skipped | would_apply | disabled | error | pending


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
            "tag_source_musicbrainz": sum(1 for t in self.tracks if t.tag_source == "musicbrainz"),
            "tag_source_discogs": sum(1 for t in self.tracks if t.tag_source == "discogs"),
            "tag_source_not_found": sum(1 for t in self.tracks if t.tag_source == "not_found"),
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
                    "is_multi_disc": t.is_multi_disc,
                    "status": t.status,
                    "action_level": t.action_level,
                    "tag_source": t.tag_source,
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
    original_raw_tags: dict[str, list[str]]
    working_tags: dict[str, list[str]]
    album_key: tuple[Path, str]
    tag_source: str = "existing"
    lookup_detail: str = ""
    jp_artist_status: str = "not_applicable"
    jp_artist_detail: str = ""


@dataclass
class _PreparedTrack:
    source: Path
    normalized_tags: dict[str, list[str]]
    tag_diffs: list[TagDiff]
    artist: str
    album: str
    date: ParsedDate | None
    track_num: int
    disc_num: int | None
    disc_total: int | None
    title: str
    artist_dir: str
    album_dir_name: str
    tag_source: str
    lookup_detail: str
    jp_artist_status: str
    jp_artist_detail: str


def _is_ignored_dir(dirname: str, ignore_dirs: list[str]) -> bool:
    low = dirname.lower()
    if low.startswith(".trash-"):
        return True
    return any(low == pat.lower() for pat in ignore_dirs)


def _discover_flac_files(
    input_dir: Path,
    ignore_dirs: list[str],
) -> tuple[list[Path], list[Path]]:
    """Walk input_dir for .flac files while excluding Synology/NAS system folders."""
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
            if name.lower().endswith(".flac"):
                found.append(Path(root) / name)
    return found, ignored


def _read_raw_tags(path: Path) -> dict[str, list[str]]:
    audio = FLAC(path)
    if audio.tags is None:
        return {}
    return {k: list(v) for k, v in audio.tags.items()}


def _write_tags(path: Path, tags: dict[str, list[str]]) -> None:
    audio = FLAC(path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.clear()
    for key in sorted(tags.keys()):
        audio.tags[key] = list(tags[key])
    audio.save()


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


def _missing_core_tags(tags: dict[str, list[str]], cfg: OrganizerConfig) -> list[str]:
    upper = {k.upper(): v for k, v in tags.items()}
    artist, album, _, track_num, _, _, title = extract_naming_fields(upper, cfg.naming)
    missing: list[str] = []
    if not artist:
        missing.append("ARTIST/ALBUMARTIST")
    if not album:
        missing.append("ALBUM")
    if not title:
        missing.append("TITLE")
    if track_num is None:
        missing.append("TRACKNUMBER")
    return missing


def _merge_lookup_tags(
    original_raw: dict[str, list[str]],
    lookup_tags: dict[str, list[str]],
) -> dict[str, list[str]]:
    """Merge online lookup tags onto existing tags while preserving extra tags (e.g. ReplayGain, lyrics)."""
    merged: dict[str, list[str]] = {}
    for k, vals in original_raw.items():
        uk = k.upper()
        cleaned = [v for v in vals if str(v).strip()]
        if cleaned:
            merged[uk] = list(cleaned)
    for k, vals in lookup_tags.items():
        uk = k.upper()
        cleaned = [v for v in vals if str(v).strip()]
        if cleaned:
            # Fill missing tags or apply resolved Japanese/official release metadata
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
            ):
                merged[uk] = list(cleaned)
    return merged


def _infer_group_albumartists(
    scanned: list[_ScannedTrack],
    cfg: OrganizerConfig,
) -> dict[tuple[Path, str], str]:
    """Infer ALBUMARTIST per (source_dir, album) group to keep compilations together."""
    groups: dict[tuple[Path, str], list[_ScannedTrack]] = defaultdict(list)
    for item in scanned:
        groups[item.album_key].append(item)

    inferred: dict[tuple[Path, str], str] = {}
    for key, items in groups.items():
        album_artists: set[str] = set()
        artists: set[str] = set()
        is_compilation = False

        for item in items:
            upper = {k.upper(): v for k, v in item.working_tags.items()}
            comp = extract_first(upper, "COMPILATION")
            if comp and comp.lower() in ("1", "true", "yes"):
                is_compilation = True
            aa = extract_first(upper, "ALBUMARTIST")
            if aa:
                album_artists.add(clean_string(aa, cfg.tags))
            ar = extract_first(upper, "ARTIST")
            if ar:
                artists.add(clean_string(ar, cfg.tags))

        if len(album_artists) == 1:
            inferred[key] = next(iter(album_artists))
        elif is_compilation or len(artists) > 1:
            inferred[key] = cfg.tags.various_artists_name
        elif len(artists) == 1:
            inferred[key] = next(iter(artists))
    return inferred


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
) -> OrganizeReport:
    """Scan, resolve missing tags online, normalize tags, organize paths, sidecars, and apply ReplayGain."""
    cfg.validate()
    input_dir = input_dir.resolve()
    output_dir = output_dir.resolve()

    if not input_dir.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {input_dir}")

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
        "Starting flac-organizer: input=%s output=%s mode=%s dry_run=%s lookup=%s rg=%s",
        input_dir,
        output_dir,
        cfg.mode,
        cfg.dry_run,
        ",".join(cfg.lookup.providers) if cfg.lookup.enabled else "disabled",
        rg_backend or "disabled",
    )

    # 1. Discover & read raw FLAC tags (excluding Synology #recycle, @eaDir, etc.)
    flac_paths, ignored_dirs = _discover_flac_files(input_dir, cfg.ignore_dirs)
    report.ignored_dirs.extend(ignored_dirs)

    scanned: list[_ScannedTrack] = []
    for src in flac_paths:
        try:
            raw_tags = _read_raw_tags(src)
        except Exception as exc:
            msg = f"Failed to read FLAC metadata ({src}): {exc}"
            report.errors.append(msg)
            logger.error("[ERROR] %s", msg)
            report.tracks.append(
                TrackPlan(
                    source=src,
                    destination=None,
                    album_dir=None,
                    normalized_tags={},
                    tag_diffs=[],
                    status="error",
                    action_level="error",
                    replaygain_status="error",
                    message=str(exc),
                )
            )
            continue
        upper = {k.upper(): v for k, v in raw_tags.items()}
        album_raw = extract_first(upper, "ALBUM") or ""
        album_key = (src.parent, clean_string(album_raw, cfg.tags).lower())
        scanned.append(
            _ScannedTrack(
                source=src,
                original_raw_tags=raw_tags,
                working_tags=dict(upper),
                album_key=album_key,
            )
        )

    # 2. Online metadata lookup for tracks with missing core tags (grouped per source folder)
    if client is not None:
        incomplete_by_folder: dict[Path, list[_ScannedTrack]] = defaultdict(list)
        for item in scanned:
            if _missing_core_tags(item.working_tags, cfg):
                incomplete_by_folder[item.source.parent].append(item)

        for folder, items in sorted(incomplete_by_folder.items()):
            hints_list: list[TrackHints] = [
                extract_hints_from_path(it.source, input_dir, it.working_tags) for it in items
            ]
            logger.info(
                "[LOOKUP] Resolving %d incomplete track(s) in %s via %s",
                len(items),
                folder,
                ",".join(cfg.lookup.providers),
            )
            lookup_results: dict[Path, TrackLookupResult] = client.lookup_folder_tracks(hints_list)
            for it in items:
                res = lookup_results.get(it.source)
                if res and res.provider != "not_found" and res.tags:
                    it.working_tags = _merge_lookup_tags(it.original_raw_tags, res.tags)
                    it.tag_source = res.provider
                    it.lookup_detail = res.detail
                    it.jp_artist_status = res.jp_artist_status
                    it.jp_artist_detail = res.jp_artist_detail
                    album_raw = extract_first(it.working_tags, "ALBUM") or ""
                    it.album_key = (it.source.parent, clean_string(album_raw, cfg.tags).lower())
                    logger.info(
                        "[LOOKUP OK] %s -> %s (%s) [jp_artist=%s]",
                        it.source.name,
                        res.provider,
                        res.detail,
                        res.jp_artist_status,
                    )
                else:
                    it.tag_source = "not_found"
                    it.lookup_detail = res.detail if res else "no online match"
                    logger.warning(
                        "[LOOKUP MISS] %s -> %s",
                        it.source,
                        it.lookup_detail,
                    )

    # 3. Infer compilation/shared ALBUMARTIST per source folder + album
    inferred_aa = _infer_group_albumartists(scanned, cfg)

    # 4. Apply Japanese artist rule (ALBUMARTIST=Kanji/JP, ARTIST=English) + normalize tags
    prepared_by_album: dict[tuple[str, str], list[_PreparedTrack]] = defaultdict(list)
    rg_only_tracks: list[TrackPlan] = []

    for item in scanned:
        # Apply Japanese artist rule to tracks with existing tags as well
        if (
            client is not None
            and cfg.lookup.normalize_japanese_artist
            and item.tag_source == "existing"
            and not _missing_core_tags(item.working_tags, cfg)
        ):
            # Ensure working tags have inferred ALBUMARTIST if missing before JP rule check
            if cfg.tags.fill_missing_albumartist and "ALBUMARTIST" not in item.working_tags:
                cand_aa = inferred_aa.get(item.album_key) or extract_first(item.working_tags, "ARTIST")
                if cand_aa:
                    item.working_tags["ALBUMARTIST"] = [cand_aa]
            updated_tags, jp_st, jp_dt = client.apply_japanese_artist_rule(item.working_tags)
            item.working_tags = updated_tags
            item.jp_artist_status = jp_st
            item.jp_artist_detail = jp_dt
            if jp_st in ("applied", "unresolved"):
                logger.info(
                    "[JP-ARTIST %s] %s -> %s",
                    jp_st.upper(),
                    item.source.name,
                    jp_dt,
                )

        norm_tags, _ = normalize_tags(
            item.working_tags,
            cfg.tags,
            inferred_albumartist=inferred_aa.get(item.album_key),
        )
        diffs = _compute_tag_diffs(item.original_raw_tags, norm_tags)
        artist, album, date, track_num, disc_num, disc_total, title = extract_naming_fields(
            norm_tags, cfg.naming
        )

        missing: list[str] = []
        if not artist:
            missing.append("ARTIST/ALBUMARTIST")
        if not album:
            missing.append("ALBUM")
        if not title:
            missing.append("TITLE")
        if track_num is None:
            missing.append("TRACKNUMBER")

        if missing:
            reason = f"Missing required tag(s): {', '.join(missing)}"
            if item.tag_source == "existing":
                item.tag_source = "not_found"
            detail_suffix = f" ({item.lookup_detail})" if item.lookup_detail else ""

            if cfg.replaygain.enabled and cfg.replaygain.fallback_on_missing_tags:
                # ReplayGain-only fallback: keep original tags & filename, apply ReplayGain only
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

                warn_msg = (
                    f"ReplayGain-only fallback for {item.source}: {reason}{detail_suffix}"
                )
                report.warnings.append(warn_msg)
                logger.warning("[RG-ONLY] %s", warn_msg)
                rg_only_tracks.append(
                    TrackPlan(
                        source=item.source,
                        destination=dst,
                        album_dir=rg_dir,
                        normalized_tags=item.original_raw_tags,
                        tag_diffs=[],
                        status="planned",
                        action_level="replaygain_only",
                        tag_source=item.tag_source,
                        lookup_detail=item.lookup_detail,
                        jp_artist_status="not_applicable",
                        message=f"tags not found -> ReplayGain only ({reason})",
                    )
                )
            else:
                report.warnings.append(f"Skipped {item.source}: {reason}{detail_suffix}")
                logger.warning("[SKIP] %s: %s%s", item.source, reason, detail_suffix)
                report.tracks.append(
                    TrackPlan(
                        source=item.source,
                        destination=None,
                        album_dir=None,
                        normalized_tags=norm_tags,
                        tag_diffs=diffs,
                        status="skipped",
                        action_level="skipped",
                        tag_source=item.tag_source,
                        lookup_detail=item.lookup_detail,
                        jp_artist_status=item.jp_artist_status,
                        jp_artist_detail=item.jp_artist_detail,
                        replaygain_status="disabled" if not cfg.replaygain.enabled else "skipped",
                        message=reason,
                    )
                )
            continue

        artist_dir = sanitize_component(artist, cfg.naming)
        album_dir_name = format_album_folder(album, date, cfg.naming)
        prepared_by_album[(artist_dir, album_dir_name)].append(
            _PreparedTrack(
                source=item.source,
                normalized_tags=norm_tags,
                tag_diffs=diffs,
                artist=artist,
                album=album,
                date=date,
                track_num=track_num,
                disc_num=disc_num,
                disc_total=disc_total,
                title=title,
                artist_dir=artist_dir,
                album_dir_name=album_dir_name,
                tag_source=item.tag_source,
                lookup_detail=item.lookup_detail,
                jp_artist_status=item.jp_artist_status,
                jp_artist_detail=item.jp_artist_detail,
            )
        )

    # 5. Determine multi-disc status per album and build TrackPlans
    planned_tracks: list[TrackPlan] = []
    for (artist_dir, album_dir_name), items in sorted(prepared_by_album.items()):
        disc_nums = {t.disc_num for t in items if t.disc_num is not None}
        has_disc_total_gt1 = any(t.disc_total is not None and t.disc_total > 1 for t in items)
        has_disc_num_gt1 = any(t.disc_num is not None and t.disc_num > 1 for t in items)
        is_multi_disc = (
            cfg.naming.always_disc_prefix
            or has_disc_total_gt1
            or has_disc_num_gt1
            or len(disc_nums) > 1
        )
        max_track_num = max(t.track_num for t in items)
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
                ext=".flac",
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
                    tag_source=t.tag_source,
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

    # 7. Plan sidecars (track-matched .lrc/.srt/.vtt + album-level covers/cue/log)
    if cfg.include_sidecars:
        _plan_sidecars(planned_tracks, report)

    # 8. Execute normal track file operations + tag writes
    touched_albums: dict[Path, list[tuple[Path, TrackPlan]]] = defaultdict(list)
    for plan in planned_tracks:
        report.tracks.append(plan)
        if plan.status != "planned":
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
            continue

        needs_file_op = plan.source != plan.destination
        needs_tag_write = bool(plan.tag_diffs)

        if not needs_file_op and not needs_tag_write:
            plan.status = "unchanged"
            plan.action_level = "unchanged"
            plan.message = "already normalized"
            touched_albums[plan.album_dir].append((plan.destination, plan))
            continue

        if cfg.dry_run:
            actions: list[str] = []
            if needs_file_op:
                actions.append(cfg.mode)
            if needs_tag_write:
                actions.append(f"update {len(plan.tag_diffs)} tag(s)")
            plan.status = "planned"
            plan.action_level = "full" if cfg.replaygain.enabled else "tag_and_path_only"
            plan.message = ", ".join(actions)
            touched_albums[plan.album_dir].append((plan.source, plan))
            continue

        try:
            if cfg.mode == "copy":
                _safe_copy(plan.source, plan.destination)
            else:
                _safe_move(plan.source, plan.destination)

            if needs_tag_write:
                _write_tags(plan.destination, plan.normalized_tags)

            plan.status = "done"
            plan.action_level = "full" if cfg.replaygain.enabled else "tag_and_path_only"
            actions_done: list[str] = []
            if needs_file_op:
                actions_done.append("copied" if cfg.mode == "copy" else "moved")
            if needs_tag_write:
                actions_done.append(f"updated {len(plan.tag_diffs)} tag(s)")
            plan.message = ", ".join(actions_done)
            touched_albums[plan.album_dir].append((plan.destination, plan))
        except Exception as exc:
            plan.status = "error"
            plan.action_level = "error"
            plan.replaygain_status = "error"
            plan.message = str(exc)
            report.errors.append(f"Failed processing {plan.source}: {exc}")
            logger.error("[ERROR] Failed processing %s: %s", plan.source, exc)

    # 9. Execute ReplayGain-only fallback file handling (copy to _untagged in copy mode, or in-place in move mode)
    for plan in rg_only_tracks:
        report.tracks.append(plan)
        assert plan.destination is not None and plan.album_dir is not None

        if cfg.dry_run:
            touched_albums[plan.album_dir].append((plan.source, plan))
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

    # 10. Execute sidecar operations
    for sc in report.sidecars:
        if sc.status != "planned":
            continue
        if sc.source == sc.destination or _is_same_file(sc.source, sc.destination):
            sc.status = "skipped"
            sc.message = "already in place"
            continue
        if sc.destination.exists():
            sc.status = "skipped"
            sc.message = "destination already exists"
            continue
        if cfg.dry_run:
            sc.message = f"would {cfg.mode}"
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

    # 11. Apply ReplayGain per target album directory (Track + Album Gain)
    if cfg.replaygain.enabled and rg_backend is not None:
        for album_dir, entries in sorted(touched_albums.items()):
            track_paths = [p for p, _ in entries]
            track_plans = [pl for _, pl in entries]

            if not cfg.dry_run and album_dir.is_dir():
                album_flacs = sorted(
                    p for p in album_dir.iterdir() if p.is_file() and p.suffix.lower() == ".flac"
                )
            else:
                album_flacs = sorted(track_paths)

            rg_result = apply_album_replaygain(
                album_dir=album_dir,
                flac_files=album_flacs,
                cfg=cfg.replaygain,
                backend=rg_backend,
                dry_run=cfg.dry_run,
            )
            report.replaygain.append(rg_result)
            for pl in track_plans:
                pl.replaygain_status = rg_result.status
                if rg_result.status == "error" and pl.action_level == "full":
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
    else:
        for plan in report.tracks:
            if plan.replaygain_status == "pending":
                plan.replaygain_status = "disabled"

    # Log per-track reflection summary
    for t in report.tracks:
        logger.info(
            "[TRACK] level=%s status=%s tag_source=%s jp_artist=%s rg=%s | %s%s",
            t.action_level,
            t.status,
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
        "Completed: total=%d full=%d rg_only=%d unchanged=%d skipped=%d errors=%d "
        "lookup(mb=%d,discogs=%d,miss=%d) jp_artist(applied=%d,compliant=%d,unresolved=%d) "
        "ignored_dirs=%d",
        counts["tracks_total"],
        counts["action_full"],
        counts["action_replaygain_only"],
        counts["action_unchanged"],
        counts["tracks_skipped"],
        counts["tracks_error"],
        counts["tag_source_musicbrainz"],
        counts["tag_source_discogs"],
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
