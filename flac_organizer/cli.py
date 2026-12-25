"""Command-line interface for flac-organizer."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import __version__
from .config import OrganizerConfig
from .organizer import OrganizeReport, organize_library


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flac-organize",
        description=(
            "Offline FLAC library organizer: normalize Vorbis tags, format "
            "'Artist/[YYYY.mm.dd] Album/01. Title.flac' (101./201. for multi-disc), "
            "and apply Track/Album ReplayGain."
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

    # Naming options
    naming_group = parser.add_argument_group("naming options")
    naming_group.add_argument(
        "--always-disc-prefix",
        action="store_true",
        help="Always prefix disc number (101., 102., ...) even for single-disc albums.",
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
        help="Use 'Unknown Artist' / 'Unknown Album' fallback instead of skipping incomplete tags.",
    )

    # ReplayGain options
    rg_group = parser.add_argument_group("replaygain options")
    rg_group.add_argument(
        "--no-replaygain",
        action="store_true",
        help="Skip ReplayGain calculation.",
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

    # Reporting options
    out_group = parser.add_argument_group("output options")
    out_group.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show per-file path changes and tag diffs.",
    )
    out_group.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write full JSON execution report to the given path.",
    )

    return parser


def _print_report(report: OrganizeReport, verbose: bool) -> None:
    banner = "[DRY-RUN] " if report.dry_run else ""
    print(f"{banner}FLAC Organize Summary ({report.mode} mode)")
    print(f"  Input : {report.input_dir}")
    print(f"  Output: {report.output_dir}")

    if verbose or report.dry_run:
        for t in report.tracks:
            if t.status == "unchanged" and not verbose:
                continue
            arrow = f" -> {t.destination}" if t.destination and t.destination != t.source else ""
            print(f"  [{t.status.upper():9s}] {t.source}{arrow} ({t.message})")
            if t.tag_diffs:
                for diff in t.tag_diffs:
                    print(f"      TAG {diff.key}: {diff.before} -> {diff.after}")

        for sc in report.sidecars:
            if sc.status == "skipped" and not verbose:
                continue
            print(f"  [SIDECAR  ] ({sc.kind}) {sc.source} -> {sc.destination} ({sc.status}: {sc.message})")

        for rg in report.replaygain:
            print(
                f"  [RG {rg.status.upper():11s}] {rg.album_dir} "
                f"({rg.track_count} tracks, {rg.backend}: {rg.message})"
            )

    done_cnt = sum(1 for t in report.tracks if t.status in ("done", "planned"))
    unchanged_cnt = sum(1 for t in report.tracks if t.status == "unchanged")
    skipped_cnt = sum(1 for t in report.tracks if t.status == "skipped")
    error_cnt = sum(1 for t in report.tracks if t.status == "error")
    rg_applied = sum(1 for r in report.replaygain if r.status in ("applied", "would_apply"))
    rg_skipped = sum(1 for r in report.replaygain if r.status == "skipped")

    print("-" * 60)
    print(
        f"  Tracks     : total={len(report.tracks)}, processed={done_cnt}, "
        f"unchanged={unchanged_cnt}, skipped={skipped_cnt}, errors={error_cnt}"
    )
    print(
        f"  Sidecars   : total={len(report.sidecars)}, "
        f"processed={sum(1 for s in report.sidecars if s.status in ('done', 'planned'))}"
    )
    print(
        f"  ReplayGain : albums={len(report.replaygain)}, "
        f"applied={rg_applied}, skipped={rg_skipped}"
    )
    if report.removed_dirs:
        print(f"  Pruned dirs: {len(report.removed_dirs)}")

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
    # If input == output and user didn't pass --mode, default to "move" so in-place restructuring works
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

    if args.date_tag_style is not None:
        cfg.tags.date_tag_style = args.date_tag_style
    if args.prune_unknown_tags:
        cfg.tags.prune_unknown_tags = True
    if args.no_fill_albumartist:
        cfg.tags.fill_missing_albumartist = False

    if args.always_disc_prefix:
        cfg.naming.always_disc_prefix = True
    if args.sanitize_style is not None:
        cfg.naming.sanitize_style = args.sanitize_style
    if args.allow_unknown:
        cfg.naming.allow_unknown_metadata = True

    if args.no_replaygain:
        cfg.replaygain.enabled = False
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

    try:
        report = organize_library(args.input, output_dir, cfg)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    _print_report(report, verbose=args.verbose)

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
