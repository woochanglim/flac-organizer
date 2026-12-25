"""Command-line interface for flac-organizer."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys

from . import __version__
from .config import OrganizerConfig
from .organizer import OrganizeReport, organize_library
from .progress import ProgressReporter


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flac-organize",
        description=(
            "Offline FLAC library organizer: normalize Vorbis tags, auto-lookup missing tags via "
            "MusicBrainz/Discogs (Japanese script & Kanji/English artist rules), format "
            "'Artist/[YYYY.mm.dd] Album/01. Title.flac' (101./201. for multi-disc), "
            "and apply Track/Album ReplayGain (including ReplayGain-only fallback)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-i",
        "--input",
        required=True,
        type=Path,
        help="Source directory containing FLAC files.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Target library root directory (defaults to --input when omitted).",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="Optional TOML configuration file path.",
    )
    parser.add_argument(
        "--mode",
        choices=("copy", "move"),
        default=None,
        help="File operation mode: 'copy' (keep originals) or 'move' (restructure).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview all tag/path/ReplayGain changes without modifying any files.",
    )
    parser.add_argument(
        "--prune-empty-dirs",
        action="store_true",
        help="Remove empty source subdirectories after moving files (--mode move).",
    )
    parser.add_argument(
        "--no-sidecars",
        action="store_true",
        help="Do not copy/move sidecar files (.lrc, cover images, .cue, .log).",
    )
    parser.add_argument(
        "--ignore-dir",
        action="append",
        default=None,
        help="Additional directory name to exclude (can be repeated; #recycle and @eaDir are excluded by default).",
    )

    # Tag options
    tag_group = parser.add_argument_group("tag options")
    tag_group.add_argument(
        "--date-tag-style",
        choices=("iso", "dot"),
        default=None,
        help="Normalized DATE tag format: 'iso' (YYYY-MM-DD, default) or 'dot' (YYYY.MM.DD).",
    )
    tag_group.add_argument(
        "--prune-unknown-tags",
        action="store_true",
        help="Remove Vorbis Comment tags outside the configured allowed_tags whitelist.",
    )
    tag_group.add_argument(
        "--no-fill-albumartist",
        action="store_true",
        help="Do not auto-populate missing ALBUMARTIST tags.",
    )

    # Online lookup & Japanese artist options
    lookup_group = parser.add_argument_group("online lookup & Japanese artist options")
    lookup_group.add_argument(
        "--no-online-lookup",
        action="store_true",
        help="Disable iTunes/Discogs/MusicBrainz online lookup and Japanese artist resolution.",
    )
    lookup_group.add_argument(
        "--force-lookup",
        action="store_true",
        help="Search iTunes/Discogs/MusicBrainz even when tags already exist (enabled by default).",
    )
    lookup_group.add_argument(
        "--missing-only",
        action="store_true",
        help="Only query iTunes/Discogs/MusicBrainz when tags are missing, garbled, or unreadable.",
    )
    lookup_group.add_argument(
        "--providers",
        default=None,
        help="Comma-separated lookup provider order (default: itunes,discogs,musicbrainz).",
    )
    lookup_group.add_argument(
        "--itunes-countries",
        default=None,
        help="Comma-separated iTunes storefront country codes (default: JP,KR).",
    )
    lookup_group.add_argument(
        "--discogs-token",
        default=None,
        help="Discogs Personal Access Token (or set DISCOGS_TOKEN env var).",
    )
    lookup_group.add_argument(
        "--no-jp-artist-rule",
        action="store_true",
        help="Disable Japanese artist rule (ALBUMARTIST=Kanji/JP, ARTIST=English).",
    )

    # Naming options
    naming_group = parser.add_argument_group("naming options")
    naming_group.add_argument(
        "--always-disc-prefix",
        action="store_true",
        help="Always prefix disc number (101., 102., ...) even for single-disc albums.",
    )
    naming_group.add_argument(
        "--no-disc-prefix",
        action="store_true",
        help="Omit disc prefix in multi-disc filenames (01. Title) and place tracks under DISC1/, DISC2/ subfolders.",
    )
    naming_group.add_argument(
        "--no-quality-suffix",
        action="store_true",
        help="Do not append format/quality badges ([16Bit-44.1kHz], [ALAC], [320K], [DSD64], etc.) to album folders.",
    )
    naming_group.add_argument(
        "--sanitize-style",
        choices=("fullwidth", "underscore"),
        default=None,
        help="How to replace illegal path characters (default: fullwidth).",
    )
    naming_group.add_argument(
        "--allow-unknown",
        action="store_true",
        help="Use 'Unknown Artist' / 'Unknown Album' fallback instead of ReplayGain-only fallback.",
    )

    # ReplayGain options
    rg_group = parser.add_argument_group("replaygain options")
    rg_group.add_argument(
        "--no-replaygain",
        action="store_true",
        help="Skip ReplayGain calculation.",
    )
    rg_group.add_argument(
        "--no-rg-only-fallback",
        action="store_true",
        help="Skip tracks with unresolved tags instead of applying ReplayGain only.",
    )
    rg_group.add_argument(
        "--rg-backend",
        choices=("auto", "rsgain", "metaflac"),
        default=None,
        help="ReplayGain backend (default: auto -> rsgain, fallback metaflac).",
    )
    rg_group.add_argument(
        "--force-rg",
        action="store_true",
        help="Recalculate ReplayGain even if all tracks in an album already have RG tags.",
    )
    rg_group.add_argument(
        "--loudness",
        type=float,
        default=None,
        help="Target loudness in LUFS for rsgain (default: -18.0).",
    )
    rg_group.add_argument(
        "--no-true-peak",
        action="store_true",
        help="Disable true-peak scanning in rsgain.",
    )
    rg_group.add_argument(
        "--preserve-mtime",
        action="store_true",
        help="Restore file modification time after writing ReplayGain tags.",
    )

    # Reporting & logging options
    out_group = parser.add_argument_group("output & logging options")
    out_group.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show per-file path changes, online lookup details, JP artist status, and tag diffs.",
    )
    out_group.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable per-step percentage progress display.",
    )
    out_group.add_argument(
        "--plain-progress",
        action="store_true",
        help="Print progress as plain lines instead of updating the same line in place (useful when redirecting stderr to a file).",
    )
    out_group.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Write detailed execution log to the given file path.",
    )
    out_group.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write full JSON execution report to the given path.",
    )

    return parser


def _configure_logging(log_file: Path | None, verbose: bool) -> list[logging.Handler]:
    root_logger = logging.getLogger("flac_organizer")
    root_logger.setLevel(logging.DEBUG)
    # Remove any prior handlers (important when cli.main is called multiple times in tests)
    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
        h.close()

    created: list[logging.Handler] = []
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG if verbose else logging.INFO)
        fh.setFormatter(formatter)
        root_logger.addHandler(fh)
        created.append(fh)
    else:
        # Avoid leaking unconfigured warning logs to stderr if no file handler
        root_logger.addHandler(logging.NullHandler())

    return created


def _print_report(report: OrganizeReport, verbose: bool) -> None:
    banner = "[DRY-RUN] " if report.dry_run else ""
    print(f"{banner}FLAC Organize Summary ({report.mode} mode)")
    print(f"  Input : {report.input_dir}")
    print(f"  Output: {report.output_dir}")

    if report.ignored_dirs:
        print(f"  Ignored system dirs ({len(report.ignored_dirs)}):")
        for d in report.ignored_dirs:
            print(f"    - {d}")

    if verbose or report.dry_run:
        for t in report.tracks:
            if t.status == "unchanged" and not verbose:
                continue
            arrow = f" -> {t.destination}" if t.destination and t.destination != t.source else ""
            meta_badges = (
                f"level={t.action_level}, codec={t.codec}, badge={t.quality_suffix or 'none'}, "
                f"tag_src={t.tag_source}, jp_artist={t.jp_artist_status}, rg={t.replaygain_status}"
            )
            print(f"  [{t.action_level.upper():15s}] {t.source}{arrow}")
            print(f"      STATUS: {t.status} ({t.message}) | {meta_badges}")
            if t.lookup_detail:
                print(f"      LOOKUP: {t.lookup_detail}")
            if t.jp_artist_detail and t.jp_artist_status != "not_applicable":
                print(f"      JP-ART: {t.jp_artist_detail}")
            if t.tag_diffs:
                for diff in t.tag_diffs:
                    print(f"      TAG   : {diff.key}: {diff.before} -> {diff.after}")

        for sc in report.sidecars:
            if sc.status == "skipped" and not verbose:
                continue
            print(
                f"  [SIDECAR        ] ({sc.kind}) {sc.source} -> {sc.destination} "
                f"({sc.status}: {sc.message})"
            )

        for rg in report.replaygain:
            print(
                f"  [RG {rg.status.upper():11s}] {rg.album_dir} "
                f"({rg.track_count} tracks, {rg.backend}: {rg.message})"
            )

    c = report.summary_counts()
    rg_applied = sum(1 for r in report.replaygain if r.status in ("applied", "would_apply"))
    rg_skipped = sum(1 for r in report.replaygain if r.status == "skipped")
    rg_unsupported = sum(1 for r in report.replaygain if r.status == "unsupported")

    print("-" * 68)
    print(
        f"  Tracks          : total={c['tracks_total']} | full={c['action_full']} | "
        f"rg_only={c['action_replaygain_only']} | tag+path={c['action_tag_and_path_only']} | "
        f"unchanged={c['action_unchanged']} | skipped={c['tracks_skipped']} | errors={c['tracks_error']}"
    )
    print(
        f"  Tag Sources     : existing={c['tag_source_existing']} | "
        f"itunes={c['tag_source_itunes']} | discogs={c['tag_source_discogs']} | "
        f"musicbrainz={c['tag_source_musicbrainz']} | not_found={c['tag_source_not_found']}"
    )
    if c.get("tag_issue_garbled") or c.get("tag_issue_unreadable"):
        print(
            f"  Tag Recovery    : garbled={c['tag_issue_garbled']} | "
            f"unreadable={c['tag_issue_unreadable']}"
        )
    print(
        f"  JP Artist Rule  : applied={c['jp_artist_applied']} | "
        f"already_compliant={c['jp_artist_already_compliant']} | "
        f"unresolved={c['jp_artist_unresolved']}"
    )
    print(
        f"  Sidecars        : total={c['sidecars_total']}, "
        f"processed={sum(1 for s in report.sidecars if s.status in ('done', 'planned'))}"
    )
    print(
        f"  ReplayGain      : albums={c['albums_replaygain']}, "
        f"applied={rg_applied}, skipped={rg_skipped}, unsupported={rg_unsupported}"
    )
    if c["ignored_dirs"]:
        print(f"  Ignored NAS dirs: {c['ignored_dirs']}")
    if report.removed_dirs:
        print(f"  Pruned dirs     : {len(report.removed_dirs)}")

    if report.warnings:
        print("\nWarnings:")
        for w in report.warnings:
            print(f"  ! {w}")

    if report.errors:
        print("\nErrors:", file=sys.stderr)
        for e in report.errors:
            print(f"  x {e}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg = OrganizerConfig.from_toml(args.config) if args.config else OrganizerConfig()

    output_dir = args.output if args.output is not None else args.input
    if args.mode is not None:
        cfg.mode = args.mode
    elif args.config is None and args.input.resolve() == output_dir.resolve():
        cfg.mode = "move"

    if args.dry_run:
        cfg.dry_run = True
    if args.prune_empty_dirs:
        cfg.prune_empty_dirs = True
    if args.no_sidecars:
        cfg.include_sidecars = False
    if args.ignore_dir:
        for d in args.ignore_dir:
            if d not in cfg.ignore_dirs:
                cfg.ignore_dirs.append(d)

    if args.date_tag_style is not None:
        cfg.tags.date_tag_style = args.date_tag_style
    if args.prune_unknown_tags:
        cfg.tags.prune_unknown_tags = True
    if args.no_fill_albumartist:
        cfg.tags.fill_missing_albumartist = False

    if args.no_online_lookup:
        cfg.lookup.enabled = False
    if args.missing_only:
        cfg.lookup.force_update = False
    if args.force_lookup:
        cfg.lookup.force_update = True
    if args.providers is not None:
        cfg.lookup.providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    if args.itunes_countries is not None:
        cfg.lookup.itunes_countries = [
            c.strip().upper() for c in args.itunes_countries.split(",") if c.strip()
        ]
    if args.discogs_token is not None:
        cfg.lookup.discogs_token = args.discogs_token
    if args.no_jp_artist_rule:
        cfg.lookup.normalize_japanese_artist = False

    if args.always_disc_prefix:
        cfg.naming.always_disc_prefix = True
    if args.no_disc_prefix:
        cfg.naming.disc_prefix_in_filename = False
    if args.no_quality_suffix:
        cfg.naming.append_quality_suffix = False
    if args.sanitize_style is not None:
        cfg.naming.sanitize_style = args.sanitize_style
    if args.allow_unknown:
        cfg.naming.allow_unknown_metadata = True

    if args.no_replaygain:
        cfg.replaygain.enabled = False
    if args.no_rg_only_fallback:
        cfg.replaygain.fallback_on_missing_tags = False
    if args.rg_backend is not None:
        cfg.replaygain.backend = args.rg_backend
    if args.force_rg:
        cfg.replaygain.force = True
    if args.loudness is not None:
        cfg.replaygain.loudness = args.loudness
    if args.no_true_peak:
        cfg.replaygain.true_peak = False
    if args.preserve_mtime:
        cfg.replaygain.preserve_mtime = True

    log_file = args.log_file or (Path(cfg.log_file) if cfg.log_file else None)
    handlers = _configure_logging(log_file, verbose=args.verbose)
    progress = ProgressReporter(
        stream=sys.stderr,
        enabled=not args.no_progress,
        inline=not args.plain_progress,
    )

    try:
        report = organize_library(args.input, output_dir, cfg, progress=progress)
    except Exception as exc:
        logging.getLogger("flac_organizer").exception("Fatal error: %s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    finally:
        root_logger = logging.getLogger("flac_organizer")
        for h in handlers:
            root_logger.removeHandler(h)
            h.close()

    _print_report(report, verbose=args.verbose)

    if log_file:
        print(f"  Log file written to   : {log_file}")

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"  JSON report written to: {args.report}")

    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
