"""Track and Album ReplayGain calculation using rsgain (EBU R128) or metaflac."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from mutagen.flac import FLAC

from .config import ReplayGainConfig


REQUIRED_RG_TAGS = (
    "REPLAYGAIN_TRACK_GAIN",
    "REPLAYGAIN_TRACK_PEAK",
    "REPLAYGAIN_ALBUM_GAIN",
    "REPLAYGAIN_ALBUM_PEAK",
)


@dataclass(frozen=True)
class ReplayGainResult:
    """Outcome of ReplayGain processing for a single album."""

    album_dir: Path
    track_count: int
    backend: str
    status: str  # "applied" | "skipped" | "would_apply" | "error"
    message: str = ""


def resolve_backend(requested: str) -> str:
    """Resolve 'auto', 'rsgain', or 'metaflac' to an installed executable name."""
    if requested == "auto":
        if shutil.which("rsgain"):
            return "rsgain"
        if shutil.which("metaflac"):
            return "metaflac"
        raise RuntimeError(
            "Neither 'rsgain' nor 'metaflac' is installed on PATH. "
            "Install rsgain (recommended) or flac package."
        )
    if requested == "rsgain":
        if not shutil.which("rsgain"):
            raise RuntimeError("ReplayGain backend 'rsgain' requested but not found on PATH.")
        return "rsgain"
    if requested == "metaflac":
        if not shutil.which("metaflac"):
            raise RuntimeError("ReplayGain backend 'metaflac' requested but not found on PATH.")
        return "metaflac"
    raise ValueError(f"Unsupported ReplayGain backend: {requested!r}")


def album_has_complete_replaygain(flac_files: list[Path]) -> bool:
    """Return True if every track has all 4 ReplayGain tags and a consistent album gain."""
    if not flac_files:
        return True

    album_gains: set[str] = set()
    for path in flac_files:
        try:
            audio = FLAC(path)
        except Exception:
            return False
        if audio.tags is None:
            return False
        tag_map = {k.upper(): v for k, v in audio.tags.items()}
        for key in REQUIRED_RG_TAGS:
            vals = tag_map.get(key)
            if not vals or not str(vals[0]).strip():
                return False
        album_gains.add(str(tag_map["REPLAYGAIN_ALBUM_GAIN"][0]).strip())

    # If tracks disagree on album gain (e.g., a new track was merged into the album), recalculate
    return len(album_gains) == 1


def apply_album_replaygain(
    album_dir: Path,
    flac_files: list[Path],
    cfg: ReplayGainConfig,
    backend: str,
    dry_run: bool = False,
) -> ReplayGainResult:
    """Calculate and write Track + Album ReplayGain for all FLAC files in an album."""
    sorted_files = sorted(flac_files)
    if not sorted_files:
        return ReplayGainResult(
            album_dir=album_dir,
            track_count=0,
            backend=backend,
            status="skipped",
            message="no FLAC files",
        )

    if not cfg.force and album_has_complete_replaygain(sorted_files):
        return ReplayGainResult(
            album_dir=album_dir,
            track_count=len(sorted_files),
            backend=backend,
            status="skipped",
            message="already tagged",
        )

    if dry_run:
        return ReplayGainResult(
            album_dir=album_dir,
            track_count=len(sorted_files),
            backend=backend,
            status="would_apply",
            message=f"would calculate track+album ReplayGain via {backend}",
        )

    saved_times: dict[Path, tuple[int, int]] = {}
    if cfg.preserve_mtime:
        for f in sorted_files:
            st = f.stat()
            saved_times[f] = (st.st_atime_ns, st.st_mtime_ns)

    if backend == "rsgain":
        cmd = [
            "rsgain",
            "custom",
            "-a",
            "-s",
            "i",
            "-l",
            f"{cfg.loudness:g}",
            "-c",
            cfg.clip_mode,
            "-q",
        ]
        if cfg.true_peak:
            cmd.append("-t")
        cmd.extend(str(f) for f in sorted_files)
    elif backend == "metaflac":
        cmd = ["metaflac", "--add-replay-gain", *(str(f) for f in sorted_files)]
    else:
        raise ValueError(f"Unsupported backend: {backend!r}")

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)

    if cfg.preserve_mtime:
        for f, times in saved_times.items():
            if f.exists():
                os.utime(f, ns=times)

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return ReplayGainResult(
            album_dir=album_dir,
            track_count=len(sorted_files),
            backend=backend,
            status="error",
            message=err_msg,
        )

    return ReplayGainResult(
        album_dir=album_dir,
        track_count=len(sorted_files),
        backend=backend,
        status="applied",
        message=f"applied via {backend}",
    )
