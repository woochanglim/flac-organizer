"""Core FLAC library organizer: scan, normalize tags, organize paths, sidecars, and ReplayGain."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import uuid

from mutagen.flac import FLAC

from .config import OrganizerConfig
from .naming import (
    build_relative_target,
    extract_naming_fields,
    format_album_folder,
    sanitize_component,
)
from .replaygain import ReplayGainResult, apply_album_replaygain, resolve_backend
from .tags import ParsedDate, TagDiff, clean_string, extract_first, normalize_tags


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
    """Planned organization operation for a single FLAC track."""

    source: Path
    destination: Path | None
    album_dir: Path | None
    normalized_tags: dict[str, list[str]]
    tag_diffs: list[TagDiff]
    is_multi_disc: bool = False
    status: str = "planned"  # planned | done | unchanged | skipped | error
    message: str = ""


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
    tracks: list[TrackPlan] = field(default_factory=list)
    sidecars: list[SidecarPlan] = field(default_factory=list)
    replaygain: list[ReplayGainResult] = field(default_factory=list)
    removed_dirs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "input_dir": str(self.input_dir),
            "output_dir": str(self.output_dir),
            "mode": self.mode,
            "dry_run": self.dry_run,
            "summary": {
                "tracks_total": len(self.tracks),
                "tracks_processed": sum(1 for t in self.tracks if t.status in ("done", "planned")),
                "tracks_unchanged": sum(1 for t in self.tracks if t.status == "unchanged"),
                "tracks_skipped": sum(1 for t in self.tracks if t.status == "skipped"),
                "tracks_error": sum(1 for t in self.tracks if t.status == "error"),
                "sidecars_total": len(self.sidecars),
                "albums_replaygain": len(self.replaygain),
                "removed_dirs": len(self.removed_dirs),
                "warnings": len(self.warnings),
                "errors": len(self.errors),
            },
            "tracks": [
                {
                    "source": str(t.source),
                    "destination": str(t.destination) if t.destination else None,
                    "is_multi_disc": t.is_multi_disc,
                    "status": t.status,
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
    raw_tags: dict[str, list[str]]
    album_key: tuple[Path, str]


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


def _discover_flac_files(input_dir: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(input_dir):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".flac"):
                found.append(Path(root) / name)
    return found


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


def _is_same_file(a: Path, b: Path) -> bool:
    try:
        return b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _safe_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src == dst:
        return
    # Handle case-only renames on case-insensitive filesystems (e.g. SMB/exFAT/macOS mounts)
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
            upper = {k.upper(): v for k, v in item.raw_tags.items()}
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


def _prune_empty_directories(root_dir: Path) -> list[Path]:
    removed: list[Path] = []
    root_resolved = root_dir.resolve()
    for current, dirs, files in os.walk(root_dir, topdown=False):
        cur_path = Path(current)
        if cur_path.resolve() == root_resolved:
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
) -> OrganizeReport:
    """Scan, normalize tags, organize folder/filenames, move/copy sidecars, and apply ReplayGain."""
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

    # 1. Discover & read raw FLAC tags
    flac_paths = _discover_flac_files(input_dir)
    scanned: list[_ScannedTrack] = []
    for src in flac_paths:
        try:
            raw_tags = _read_raw_tags(src)
        except Exception as exc:
            msg = f"Failed to read FLAC metadata ({src}): {exc}"
            report.errors.append(msg)
            report.tracks.append(
                TrackPlan(
                    source=src,
                    destination=None,
                    album_dir=None,
                    normalized_tags={},
                    tag_diffs=[],
                    status="error",
                    message=str(exc),
                )
            )
            continue
        upper = {k.upper(): v for k, v in raw_tags.items()}
        album_raw = extract_first(upper, "ALBUM") or ""
        album_key = (src.parent, clean_string(album_raw, cfg.tags).lower())
        scanned.append(_ScannedTrack(source=src, raw_tags=raw_tags, album_key=album_key))

    # 2. Infer compilation/shared ALBUMARTIST per source folder + album
    inferred_aa = _infer_group_albumartists(scanned, cfg)

    # 3. Normalize tags and extract naming fields
    prepared_by_album: dict[tuple[str, str], list[_PreparedTrack]] = defaultdict(list)
    for item in scanned:
        norm_tags, diffs = normalize_tags(
            item.raw_tags,
            cfg.tags,
            inferred_albumartist=inferred_aa.get(item.album_key),
        )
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
            report.warnings.append(f"Skipped {item.source}: {reason}")
            report.tracks.append(
                TrackPlan(
                    source=item.source,
                    destination=None,
                    album_dir=None,
                    normalized_tags=norm_tags,
                    tag_diffs=diffs,
                    status="skipped",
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
            )
        )

    # 4. Determine multi-disc status per album and build TrackPlans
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
                )
            )

    # 5. Detect intra-batch destination collisions (case-insensitive safe)
    dest_counts: dict[str, list[TrackPlan]] = defaultdict(list)
    for plan in planned_tracks:
        assert plan.destination is not None
        dest_counts[os.path.normcase(str(plan.destination))].append(plan)

    for dest_key, colliding in dest_counts.items():
        if len(colliding) > 1:
            sources_str = ", ".join(str(p.source) for p in colliding)
            msg = f"Destination collision -> {colliding[0].destination} from: {sources_str}"
            report.errors.append(msg)
            for p in colliding:
                p.status = "error"
                p.message = "destination collision with another source track"

    # 6. Plan sidecars (track-matched .lrc/.srt/.vtt + album-level covers/cue/log)
    if cfg.include_sidecars:
        _plan_sidecars(planned_tracks, report)

    # 7. Execute track file operations + tag writes
    touched_albums: dict[Path, list[Path]] = defaultdict(list)
    for plan in planned_tracks:
        report.tracks.append(plan)
        if plan.status != "planned":
            continue
        assert plan.destination is not None and plan.album_dir is not None

        same_file = plan.source == plan.destination or _is_same_file(plan.source, plan.destination)
        if not same_file and plan.destination.exists():
            plan.status = "skipped"
            plan.message = "destination file already exists"
            report.warnings.append(
                f"Skipped {plan.source} -> {plan.destination}: destination already exists"
            )
            continue

        needs_file_op = plan.source != plan.destination
        needs_tag_write = bool(plan.tag_diffs)

        if not needs_file_op and not needs_tag_write:
            plan.status = "unchanged"
            plan.message = "already normalized"
            touched_albums[plan.album_dir].append(plan.destination)
            continue

        if cfg.dry_run:
            actions: list[str] = []
            if needs_file_op:
                actions.append(cfg.mode)
            if needs_tag_write:
                actions.append(f"update {len(plan.tag_diffs)} tag(s)")
            plan.status = "planned"
            plan.message = ", ".join(actions)
            touched_albums[plan.album_dir].append(plan.source)
            continue

        try:
            if cfg.mode == "copy":
                _safe_copy(plan.source, plan.destination)
            else:
                _safe_move(plan.source, plan.destination)

            if needs_tag_write:
                _write_tags(plan.destination, plan.normalized_tags)

            plan.status = "done"
            actions_done: list[str] = []
            if needs_file_op:
                actions_done.append("copied" if cfg.mode == "copy" else "moved")
            if needs_tag_write:
                actions_done.append(f"updated {len(plan.tag_diffs)} tag(s)")
            plan.message = ", ".join(actions_done)
            touched_albums[plan.album_dir].append(plan.destination)
        except Exception as exc:
            plan.status = "error"
            plan.message = str(exc)
            report.errors.append(f"Failed processing {plan.source}: {exc}")

    # 8. Execute sidecar operations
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

    # 9. Apply ReplayGain per target album directory (Track + Album Gain)
    if cfg.replaygain.enabled and rg_backend is not None:
        for album_dir, track_paths in sorted(touched_albums.items()):
            if not cfg.dry_run and album_dir.is_dir():
                # Scan all FLAC files present in the final album directory so album gain
                # covers every disc/track in that album folder.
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
            if rg_result.status == "error":
                report.errors.append(f"ReplayGain failed for {album_dir}: {rg_result.message}")

    # 10. Optionally prune empty source directories after move
    if cfg.mode == "move" and cfg.prune_empty_dirs and not cfg.dry_run:
        report.removed_dirs = _prune_empty_directories(input_dir)

    return report


def _plan_sidecars(planned_tracks: list[TrackPlan], report: OrganizeReport) -> None:
    """Attach track-matched (.lrc/.srt/.vtt) and album-level sidecars to the report."""
    handled_sources: set[Path] = set()
    planned_dests: set[str] = set()

    # Map source folder -> set of target album dirs for valid planned tracks
    src_dir_to_albums: dict[Path, set[Path]] = defaultdict(set)

    for track in planned_tracks:
        if track.status != "planned" or track.destination is None or track.album_dir is None:
            continue
        src_dir_to_albums[track.source.parent].add(track.album_dir)

        # Match track-level sidecars (same stem in same directory)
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

    # Match album-level sidecars only when a source folder maps cleanly to a single album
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
