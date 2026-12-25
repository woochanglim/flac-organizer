"""Unit and end-to-end integration tests with real FLAC audio files."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
import unicodedata
import wave

from mutagen.flac import FLAC, Picture
import pytest

from flac_organizer.cli import main as cli_main
from flac_organizer.config import NamingConfig, OrganizerConfig, TagConfig
from flac_organizer.naming import build_relative_target, sanitize_component
from flac_organizer.organizer import organize_library
from flac_organizer.tags import normalize_tags, parse_date


def _make_real_flac(
    dest: Path,
    tags: dict[str, str | list[str]],
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
    duration_s: float = 0.5,
    embed_picture: bool = False,
) -> Path:
    """Synthesize a valid stereo 44.1kHz 16-bit FLAC file with given Vorbis tags."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    wav_path = dest.with_suffix(".tmp.wav")
    sample_rate = 44100
    n_frames = int(sample_rate * duration_s)

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))

    subprocess.run(
        ["flac", "-s", "-f", "-o", str(dest), str(wav_path)],
        check=True,
        capture_output=True,
    )
    wav_path.unlink()

    audio = FLAC(dest)
    for k, v in tags.items():
        audio[k] = [v] if isinstance(v, str) else list(v)
    if embed_picture:
        pic = Picture()
        pic.type = 3  # Cover (front)
        pic.mime = "image/jpeg"
        pic.desc = "Front Cover"
        pic.data = b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"
        audio.add_picture(pic)
    audio.save()
    return dest


# --- Unit tests ---


def test_parse_date_variants() -> None:
    assert parse_date("2024-05-03").format(".") == "2024.05.03"
    assert parse_date("2024/5/3").format(".") == "2024.05.03"
    assert parse_date("2024.05.03").format("-") == "2024-05-03"
    assert parse_date("20240503").format(".") == "2024.05.03"
    assert parse_date("2024년 5월 3일").format(".") == "2024.05.03"
    assert parse_date("2024-05").format(".") == "2024.05"
    assert parse_date("2024").format(".") == "2024"
    assert parse_date("invalid") is None


def test_normalize_tags_nfc_numbers_and_dates() -> None:
    nfd_title = unicodedata.normalize("NFD", "  라일락   꽃  ")
    raw = {
        "title": [nfd_title],
        "artist": ["IU"],
        "album": ["LILAC"],
        "year": ["2021.3.25"],
        "tracknumber": ["1/10"],
        "discnumber": ["01/02"],
        "totaltracks": ["10"],
        "comment": ["   "],
    }
    norm, diffs = normalize_tags(raw, TagConfig())
    assert norm["TITLE"] == [unicodedata.normalize("NFC", "라일락 꽃")]
    assert norm["DATE"] == ["2021-03-25"]
    assert "YEAR" not in norm
    assert norm["TRACKNUMBER"] == ["01"]
    assert norm["TRACKTOTAL"] == ["10"]
    assert "TOTALTRACKS" not in norm
    assert norm["DISCNUMBER"] == ["1"]
    assert norm["DISCTOTAL"] == ["2"]
    assert norm["ALBUMARTIST"] == ["IU"]
    assert "COMMENT" not in norm
    assert len(diffs) > 0


def test_naming_single_and_multidisc_formats() -> None:
    cfg = NamingConfig()
    d = parse_date("2024-05-03")
    single = build_relative_target("IU", "The Winning", d, 1, "Shopper", 1, False, cfg)
    assert single == Path("IU") / "[2024.05.03] The Winning" / "01. Shopper.flac"

    multi_d1 = build_relative_target("IU", "Anthology", d, 1, "Opening", 1, True, cfg)
    multi_d2 = build_relative_target("IU", "Anthology", d, 12, "Finale", 2, True, cfg)
    assert multi_d1 == Path("IU") / "[2024.05.03] Anthology" / "101. Opening.flac"
    assert multi_d2 == Path("IU") / "[2024.05.03] Anthology" / "212. Finale.flac"

    no_date = build_relative_target("IU", "Singles", None, 3, "Blue", None, False, cfg)
    assert no_date == Path("IU") / "Singles" / "03. Blue.flac"


def test_sanitize_component_illegal_chars() -> None:
    fw = NamingConfig(sanitize_style="fullwidth")
    us = NamingConfig(sanitize_style="underscore")
    assert sanitize_component("AC/DC: Live?", fw) == "AC／DC： Live？"
    assert sanitize_component("AC/DC: Live?", us) == "AC_DC_ Live_"
    assert sanitize_component("Album...", fw) == "Album"


# --- End-to-end integration tests with real FLAC files ---


def test_e2e_single_disc_copy_sidecars_cover_and_rsgain(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Use NFD Korean tags to verify NFC normalization end-to-end
    nfd_artist = unicodedata.normalize("NFD", "아이유")
    nfd_title_1 = unicodedata.normalize("NFD", "라일락")

    t1 = _make_real_flac(
        inbox / "messy_album" / "track_a.flac",
        {
            "artist": nfd_artist,
            "album": "LILAC",
            "date": "2021/03/25",
            "tracknumber": "1/2",
            "title": nfd_title_1,
        },
        amplitude=0.8,
        embed_picture=True,
    )
    _make_real_flac(
        inbox / "messy_album" / "track_b.flac",
        {
            "artist": nfd_artist,
            "album": "LILAC",
            "date": "2021.3.25",
            "tracknumber": "2/2",
            "title": "Flu",
        },
        amplitude=0.15,
    )
    # Track sidecar (.lrc) and album sidecar (cover.jpg)
    (inbox / "messy_album" / "track_a.lrc").write_text("[00:01.00]라일락", encoding="utf-8")
    (inbox / "messy_album" / "cover.jpg").write_bytes(b"FAKECOVER")

    cfg = OrganizerConfig(mode="copy")
    cfg.replaygain.backend = "rsgain"
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    album_dir = library / "아이유" / "[2021.03.25] LILAC"
    out1 = album_dir / "01. 라일락.flac"
    out2 = album_dir / "02. Flu.flac"
    assert out1.is_file()
    assert out2.is_file()
    # Originals preserved in copy mode
    assert t1.is_file()
    # Sidecars handled properly
    assert (album_dir / "01. 라일락.lrc").read_text(encoding="utf-8") == "[00:01.00]라일락"
    assert (album_dir / "cover.jpg").read_bytes() == b"FAKECOVER"

    # Verify normalized tags, embedded cover art preservation, and ReplayGain
    a1 = FLAC(out1)
    a2 = FLAC(out2)
    assert a1["TITLE"] == [unicodedata.normalize("NFC", "라일락")]
    assert a1["DATE"] == ["2021-03-25"]
    assert a1["TRACKNUMBER"] == ["01"]
    assert a1["TRACKTOTAL"] == ["02"]
    assert a1["ALBUMARTIST"] == ["아이유"]
    assert len(a1.pictures) == 1
    assert a1.pictures[0].data == b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"

    # Track gains must differ (0.8 vs 0.15 amplitude), Album gain must match identically!
    assert a1["REPLAYGAIN_TRACK_GAIN"][0] != a2["REPLAYGAIN_TRACK_GAIN"][0]
    assert a1["REPLAYGAIN_ALBUM_GAIN"][0] == a2["REPLAYGAIN_ALBUM_GAIN"][0]
    assert a1["REPLAYGAIN_ALBUM_PEAK"][0] == a2["REPLAYGAIN_ALBUM_PEAK"][0]
    assert float(a1["REPLAYGAIN_TRACK_GAIN"][0].split()[0]) < float(
        a2["REPLAYGAIN_TRACK_GAIN"][0].split()[0]
    )


def test_e2e_multidisc_merge_move_and_prune(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "CD1" / "01.flac",
        {
            "albumartist": "Daft Punk",
            "artist": "Daft Punk",
            "album": "Alive",
            "date": "2007-11-19",
            "discnumber": "1/2",
            "tracknumber": "1",
            "title": "Robot Rock",
        },
        amplitude=0.7,
    )
    _make_real_flac(
        inbox / "CD2" / "01.flac",
        {
            "albumartist": "Daft Punk",
            "artist": "Daft Punk",
            "album": "Alive",
            "date": "2007-11-19",
            "discnumber": "2/2",
            "tracknumber": "1",
            "title": "Encore",
        },
        amplitude=0.2,
    )

    cfg = OrganizerConfig(mode="move", prune_empty_dirs=True)
    cfg.replaygain.backend = "rsgain"
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    album_dir = library / "Daft Punk" / "[2007.11.19] Alive"
    d1 = album_dir / "101. Robot Rock.flac"
    d2 = album_dir / "201. Encore.flac"
    assert d1.is_file()
    assert d2.is_file()
    assert not (inbox / "CD1").exists()
    assert not (inbox / "CD2").exists()

    # Album gain must be unified across both discs
    a1, a2 = FLAC(d1), FLAC(d2)
    assert a1["REPLAYGAIN_ALBUM_GAIN"][0] == a2["REPLAYGAIN_ALBUM_GAIN"][0]
    assert a1["REPLAYGAIN_TRACK_GAIN"][0] != a2["REPLAYGAIN_TRACK_GAIN"][0]


def test_e2e_compilation_keeps_various_artists_together(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "ost" / "a.flac",
        {"artist": "Artist A", "album": "Summer OST", "date": "2022-08-15", "tracknumber": "1", "title": "Track 1"},
    )
    _make_real_flac(
        inbox / "ost" / "b.flac",
        {"artist": "Artist B", "album": "Summer OST", "date": "2022-08-15", "tracknumber": "2", "title": "Track 2"},
    )

    cfg = OrganizerConfig(mode="copy")
    cfg.replaygain.backend = "metaflac"
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    album_dir = library / "Various Artists" / "[2022.08.15] Summer OST"
    t1 = album_dir / "01. Track 1.flac"
    t2 = album_dir / "02. Track 2.flac"
    assert t1.is_file()
    assert t2.is_file()
    assert FLAC(t1)["ALBUMARTIST"] == ["Various Artists"]
    assert "REPLAYGAIN_ALBUM_GAIN" in FLAC(t1)
    assert FLAC(t1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(t2)["REPLAYGAIN_ALBUM_GAIN"]


def test_e2e_dry_run_idempotency_and_collision_safety(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "a.flac",
        {"artist": "Tester", "album": "Demo", "date": "2023-01-02", "tracknumber": "1", "title": "One"},
    )
    # Missing TRACKNUMBER -> should warn and skip
    _make_real_flac(
        inbox / "broken.flac",
        {"artist": "Tester", "album": "Demo", "date": "2023-01-02", "title": "No Track Num"},
    )

    # Dry run modifies nothing
    dry_cfg = OrganizerConfig(mode="copy", dry_run=True)
    dry_report = organize_library(inbox, library, dry_cfg)
    assert not library.exists()
    assert any(t.status == "planned" for t in dry_report.tracks)
    assert any(t.status == "skipped" for t in dry_report.tracks)
    assert any(r.status == "would_apply" for r in dry_report.replaygain)

    # Real run
    real_cfg = OrganizerConfig(mode="copy")
    real_report = organize_library(inbox, library, real_cfg)
    assert not real_report.errors
    assert (library / "Tester" / "[2023.01.02] Demo" / "01. One.flac").is_file()

    # In-place idempotent re-run skips ReplayGain & marks unchanged
    rerun_cfg = OrganizerConfig(mode="move")
    rerun_report = organize_library(library, library, rerun_cfg)
    assert not rerun_report.errors
    assert all(t.status == "unchanged" for t in rerun_report.tracks)
    assert all(r.status == "skipped" for r in rerun_report.replaygain)

    # Collision detection: two distinct files mapping to exact same target
    col_in = tmp_path / "col_in"
    col_out = tmp_path / "col_out"
    _make_real_flac(
        col_in / "dup1.flac",
        {"artist": "A", "album": "B", "date": "2024-01-01", "tracknumber": "1", "title": "Same"},
    )
    _make_real_flac(
        col_in / "dup2.flac",
        {"artist": "A", "album": "B", "date": "2024-01-01", "tracknumber": "1", "title": "Same"},
    )
    col_report = organize_library(col_in, col_out, OrganizerConfig(mode="copy"))
    assert len(col_report.errors) == 1
    assert not (col_out / "A" / "[2024.01.01] B" / "01. Same.flac").exists()


def test_cli_with_toml_config_and_json_report(tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    library = tmp_path / "out"
    report_path = tmp_path / "report.json"
    cfg_path = tmp_path / "custom.toml"

    cfg_path.write_text(
        """
[general]
mode = "copy"

[naming]
always_disc_prefix = true

[replaygain]
backend = "rsgain"
loudness = -18.0
""",
        encoding="utf-8",
    )

    _make_real_flac(
        inbox / "x.flac",
        {"artist": "Solo", "album": "Mini", "date": "2025-12-24", "tracknumber": "3", "title": "Song"},
    )

    rc = cli_main(
        [
            "-i",
            str(inbox),
            "-o",
            str(library),
            "-c",
            str(cfg_path),
            "--report",
            str(report_path),
            "-v",
        ]
    )
    assert rc == 0
    assert (library / "Solo" / "[2025.12.24] Mini" / "103. Song.flac").is_file()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["summary"]["tracks_processed"] == 1
    assert data["replaygain"][0]["status"] == "applied"
