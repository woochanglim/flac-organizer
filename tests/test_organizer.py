"""Unit and end-to-end integration tests with real FLAC audio files."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
from typing import Any
import unicodedata
import urllib.parse
import wave

from mutagen.flac import FLAC, Picture

from flac_organizer.cli import main as cli_main
from flac_organizer.config import LookupConfig, NamingConfig, OrganizerConfig, TagConfig
from flac_organizer.lookup import (
    MetadataLookupClient,
    extract_hints_from_path,
    resolve_japanese_artist_from_mb,
)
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


def _offline_cfg(**kwargs: Any) -> OrganizerConfig:
    cfg = OrganizerConfig(**kwargs)
    cfg.lookup.enabled = False
    return cfg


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


def test_extract_hints_from_path_variants(tmp_path: Path) -> None:
    p1 = tmp_path / "Kenshi Yonezu - STRAY SHEEP (2020) [FLAC]" / "01 - Campanella.flac"
    h1 = extract_hints_from_path(p1, tmp_path, {})
    assert h1.albumartist == "Kenshi Yonezu"
    assert h1.album == "STRAY SHEEP"
    assert h1.date == "2020"
    assert h1.track_num == 1
    assert h1.title == "Campanella"

    p2 = tmp_path / "宇多田ヒカル" / "[2022.01.19] BADモード [24bit-96kHz]" / "CD2" / "03. 君に夢中.flac"
    h2 = extract_hints_from_path(p2, tmp_path, {})
    assert h2.albumartist == "宇多田ヒカル"
    assert h2.album == "BADモード"
    assert h2.date == "2022-01-19"
    assert h2.disc_num == 2
    assert h2.track_num == 3
    assert h2.title == "君に夢中"

    p3 = tmp_path / "Anthology" / "205. Encore.flac"
    h3 = extract_hints_from_path(p3, tmp_path, {})
    assert h3.disc_num == 2
    assert h3.track_num == 5
    assert h3.title == "Encore"


def test_japanese_artist_resolution_rules() -> None:
    # 1. Pure Kanji Japanese artist with English alias
    yonezu = resolve_japanese_artist_from_mb(
        {
            "id": "mb-yonezu",
            "name": "米津玄師",
            "country": "JP",
            "sort-name": "Yonezu, Kenshi",
            "aliases": [
                {"name": "Kenshi Yonezu", "locale": "en", "primary": True, "type": "Artist name"},
                {"name": "よねづ けんし", "locale": "ja", "primary": False},
            ],
        }
    )
    assert yonezu.is_japanese
    assert yonezu.kanji_name == "米津玄師"
    assert yonezu.english_name == "Kenshi Yonezu"
    assert yonezu.status == "applied"

    # 2. Japanese artist resolved via sort-name flip when no explicit English alias exists
    sakamoto = resolve_japanese_artist_from_mb(
        {
            "id": "mb-sakamoto",
            "name": "坂本龍一",
            "country": "JP",
            "sort-name": "Sakamoto, Ryuichi",
            "aliases": [],
        }
    )
    assert sakamoto.is_japanese
    assert sakamoto.kanji_name == "坂本龍一"
    assert sakamoto.english_name == "Ryuichi Sakamoto"

    # 3. Korean artist must NEVER be classified as Japanese
    iu = resolve_japanese_artist_from_mb(
        {
            "id": "mb-iu",
            "name": "아이유",
            "country": "KR",
            "aliases": [{"name": "IU", "locale": "en", "primary": True}],
        }
    )
    assert not iu.is_japanese
    assert iu.status == "not_applicable"

    # 4. Western artist must NOT be classified as Japanese
    daft = resolve_japanese_artist_from_mb(
        {"id": "mb-daft", "name": "Daft Punk", "country": "FR", "aliases": []}
    )
    assert not daft.is_japanese
    assert daft.status == "not_applicable"


# --- End-to-end offline tests ---


def test_e2e_single_disc_copy_sidecars_cover_and_rsgain(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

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
    (inbox / "messy_album" / "track_a.lrc").write_text("[00:01.00]라일락", encoding="utf-8")
    (inbox / "messy_album" / "cover.jpg").write_bytes(b"FAKECOVER")

    cfg = _offline_cfg(mode="copy")
    cfg.replaygain.backend = "rsgain"
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    album_dir = library / "아이유" / "[2021.03.25] LILAC"
    out1 = album_dir / "01. 라일락.flac"
    out2 = album_dir / "02. Flu.flac"
    assert out1.is_file()
    assert out2.is_file()
    assert t1.is_file()
    assert (album_dir / "01. 라일락.lrc").read_text(encoding="utf-8") == "[00:01.00]라일락"
    assert (album_dir / "cover.jpg").read_bytes() == b"FAKECOVER"

    a1 = FLAC(out1)
    a2 = FLAC(out2)
    assert a1["TITLE"] == [unicodedata.normalize("NFC", "라일락")]
    assert a1["DATE"] == ["2021-03-25"]
    assert a1["TRACKNUMBER"] == ["01"]
    assert a1["TRACKTOTAL"] == ["02"]
    assert a1["ALBUMARTIST"] == ["아이유"]
    assert len(a1.pictures) == 1
    assert a1.pictures[0].data == b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"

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

    cfg = _offline_cfg(mode="move", prune_empty_dirs=True)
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

    cfg = _offline_cfg(mode="copy")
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
    _make_real_flac(
        inbox / "broken.flac",
        {"artist": "Tester", "album": "Demo", "date": "2023-01-02", "title": "No Track Num"},
    )

    # Dry run with fallback_on_missing_tags=False skips broken track and modifies nothing
    dry_cfg = _offline_cfg(mode="copy", dry_run=True)
    dry_cfg.replaygain.fallback_on_missing_tags = False
    dry_report = organize_library(inbox, library, dry_cfg)
    assert not library.exists()
    assert any(t.status == "planned" for t in dry_report.tracks)
    assert any(t.status == "skipped" for t in dry_report.tracks)
    assert any(r.status == "would_apply" for r in dry_report.replaygain)

    # Real run
    real_cfg = _offline_cfg(mode="copy")
    real_cfg.replaygain.fallback_on_missing_tags = False
    real_report = organize_library(inbox, library, real_cfg)
    assert not real_report.errors
    assert (library / "Tester" / "[2023.01.02] Demo" / "01. One.flac").is_file()

    # In-place idempotent re-run skips ReplayGain & marks unchanged
    rerun_cfg = _offline_cfg(mode="move")
    rerun_report = organize_library(library, library, rerun_cfg)
    assert not rerun_report.errors
    assert all(t.status == "unchanged" for t in rerun_report.tracks)
    assert all(r.status == "skipped" for r in rerun_report.replaygain)

    # Collision detection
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
    col_report = organize_library(col_in, col_out, _offline_cfg(mode="copy"))
    assert len(col_report.errors) == 1
    assert not (col_out / "A" / "[2024.01.01] B" / "01. Same.flac").exists()


# --- Synology exclusions, online lookup, Japanese artist rule, ReplayGain-only fallback & logging ---


def test_synology_recycle_and_eadir_auto_excluded(tmp_path: Path) -> None:
    inbox = tmp_path / "music"
    library = tmp_path / "library"

    # Valid track
    _make_real_flac(
        inbox / "Valid" / "01.flac",
        {"artist": "아이유", "album": "Palette", "date": "2017-04-21", "tracknumber": "1", "title": "이 지금"},
    )
    # Synology #recycle, @eaDir, #snapshot, @tmp tracks that MUST be ignored
    recycle_track = _make_real_flac(
        inbox / "#recycle" / "deleted_song.flac",
        {"artist": "Ghost", "album": "Trash", "date": "2020-01-01", "tracknumber": "1", "title": "Deleted"},
    )
    eadir_track = _make_real_flac(
        inbox / "Valid" / "@eaDir" / "thumb.flac",
        {"artist": "Ghost", "album": "Meta", "date": "2020-01-01", "tracknumber": "1", "title": "Thumb"},
    )
    (inbox / "#snapshot").mkdir(parents=True, exist_ok=True)
    (inbox / "@tmp").mkdir(parents=True, exist_ok=True)

    cfg = _offline_cfg(mode="move", prune_empty_dirs=True)
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    assert len(report.tracks) == 1
    assert (library / "아이유" / "[2017.04.21] Palette" / "01. 이 지금.flac").is_file()
    # Ignored Synology dirs & files must remain completely untouched
    assert recycle_track.is_file()
    assert eadir_track.is_file()
    assert (inbox / "#snapshot").is_dir()
    assert (inbox / "@tmp").is_dir()
    ignored_names = {p.name for p in report.ignored_dirs}
    assert {"#recycle", "@eaDir", "#snapshot", "@tmp"} <= ignored_names


def test_e2e_untagged_musicbrainz_prefers_japanese_and_kanji_en_artist(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Completely untagged files named in English/romanized form
    _make_real_flac(
        inbox / "Kenshi Yonezu - STRAY SHEEP (2020) [FLAC]" / "01 - Campanella.flac",
        {},
        amplitude=0.75,
    )
    _make_real_flac(
        inbox / "Kenshi Yonezu - STRAY SHEEP (2020) [FLAC]" / "02 - Flamingo.flac",
        {},
        amplitude=0.25,
    )

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "/ws/2/release/?" in url:
            return {
                "releases": [
                    {
                        "id": "rel-us-latn",
                        "score": 98,
                        "title": "STRAY SHEEP (International)",
                        "country": "US",
                        "date": "2020-08-05",
                        "track-count": 2,
                        "text-representation": {"script": "Latn"},
                        "artist-credit": [{"name": "Kenshi Yonezu"}],
                    },
                    {
                        "id": "rel-jp-jpan",
                        "score": 95,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 2,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-yonezu", "name": "米津玄師"}}],
                    },
                ]
            }
        if "/ws/2/release/rel-jp-jpan" in url:
            return {
                "id": "rel-jp-jpan",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [
                    {"name": "米津玄師", "artist": {"id": "art-yonezu", "name": "米津玄師"}}
                ],
                "media": [
                    {
                        "position": 1,
                        "track-count": 2,
                        "tracks": [
                            {
                                "position": 1,
                                "title": "カムパネルラ",
                                "recording": {"id": "rec-1", "title": "カムパネルラ"},
                            },
                            {
                                "position": 2,
                                "title": "Flamingo",
                                "recording": {"id": "rec-2", "title": "Flamingo"},
                            },
                        ],
                    }
                ],
            }
        if "/ws/2/artist/art-yonezu" in url:
            return {
                "id": "art-yonezu",
                "name": "米津玄師",
                "country": "JP",
                "sort-name": "Yonezu, Kenshi",
                "aliases": [
                    {"name": "Kenshi Yonezu", "locale": "en", "primary": True, "type": "Artist name"},
                ],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup = LookupConfig(enabled=True, providers=["musicbrainz", "discogs"])
    client = MetadataLookupClient(cfg.lookup, http_get_json=fake_http)

    report = organize_library(inbox, library, cfg, lookup_client=client)

    assert not report.errors
    album_dir = library / "米津玄師" / "[2020.08.05] STRAY SHEEP"
    out1 = album_dir / "01. カムパネルラ.flac"
    out2 = album_dir / "02. Flamingo.flac"
    assert out1.is_file()
    assert out2.is_file()

    a1, a2 = FLAC(out1), FLAC(out2)
    assert a1["ALBUMARTIST"] == ["米津玄師"]
    assert a1["ARTIST"] == ["Kenshi Yonezu"]
    assert a1["ALBUM"] == ["STRAY SHEEP"]
    assert a1["TITLE"] == ["カムパネルラ"]
    assert a1["DATE"] == ["2020-08-05"]
    assert a1["REPLAYGAIN_ALBUM_GAIN"] == a2["REPLAYGAIN_ALBUM_GAIN"]
    assert a1["REPLAYGAIN_TRACK_GAIN"] != a2["REPLAYGAIN_TRACK_GAIN"]

    counts = report.summary_counts()
    assert counts["action_full"] == 2
    assert counts["tag_source_musicbrainz"] == 2
    assert counts["jp_artist_applied"] == 2


def test_e2e_existing_tags_japanese_artist_normalization(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Track 1: Japanese artist with both tags in Kanji (needs ARTIST -> English)
    _make_real_flac(
        inbox / "a.flac",
        {
            "artist": "米津玄師",
            "album": "STRAY SHEEP",
            "date": "2020-08-05",
            "tracknumber": "3",
            "title": "感電",
        },
    )
    # Track 2: Already compliant (ALBUMARTIST=Kanji/JP, ARTIST=English) -> 0 HTTP calls!
    _make_real_flac(
        inbox / "b.flac",
        {
            "albumartist": "宇多田ヒカル",
            "artist": "Hikaru Utada",
            "album": "First Love",
            "date": "1999-03-10",
            "tracknumber": "1",
            "title": "Automatic",
        },
    )

    called_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        called_urls.append(url)
        if "/ws/2/artist/?" in url:
            return {
                "artists": [
                    {
                        "id": "art-yonezu",
                        "score": 100,
                        "name": "米津玄師",
                        "country": "JP",
                        "sort-name": "Yonezu, Kenshi",
                        "aliases": [
                            {"name": "Kenshi Yonezu", "locale": "en", "primary": True},
                        ],
                    }
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    client = MetadataLookupClient(cfg.lookup, http_get_json=fake_http)
    report = organize_library(inbox, library, cfg, lookup_client=client)

    assert not report.errors
    assert len(called_urls) == 1  # Utada skipped HTTP via fast compliant path!
    out_y = library / "米津玄師" / "[2020.08.05] STRAY SHEEP" / "03. 感電.flac"
    out_u = library / "宇多田ヒカル" / "[1999.03.10] First Love" / "01. Automatic.flac"
    assert out_y.is_file()
    assert out_u.is_file()
    assert FLAC(out_y)["ALBUMARTIST"] == ["米津玄師"]
    assert FLAC(out_y)["ARTIST"] == ["Kenshi Yonezu"]
    assert FLAC(out_u)["ALBUMARTIST"] == ["宇多田ヒカル"]
    assert FLAC(out_u)["ARTIST"] == ["Hikaru Utada"]

    c = report.summary_counts()
    assert c["jp_artist_applied"] == 1
    assert c["jp_artist_already_compliant"] == 1


def test_e2e_discogs_fallback_when_musicbrainz_misses(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(inbox / "椎名林檎 - 無罪モラトリアム" / "01. 正しい街.flac", {})

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "musicbrainz.org/ws/2/release" in url:
            return {"releases": []}
        if "musicbrainz.org/ws/2/recording" in url:
            return {"recordings": []}
        if "api.discogs.com/database/search" in url:
            return {
                "results": [
                    {"id": 99901, "title": "椎名林檎 - 無罪モラトリアム", "country": "Japan"}
                ]
            }
        if "api.discogs.com/releases/99901" in url:
            return {
                "id": 99901,
                "title": "無罪モラトリアム",
                "released": "1999-02-24",
                "artists": [{"name": "椎名林檎"}],
                "tracklist": [{"position": "1", "title": "正しい街", "type_": "track"}],
            }
        if "musicbrainz.org/ws/2/artist" in url:
            return {
                "artists": [
                    {
                        "id": "art-ringo",
                        "score": 100,
                        "name": "椎名林檎",
                        "country": "JP",
                        "aliases": [{"name": "Sheena Ringo", "locale": "en", "primary": True}],
                    }
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.discogs_token = "dummy-token"
    client = MetadataLookupClient(cfg.lookup, http_get_json=fake_http)
    report = organize_library(inbox, library, cfg, lookup_client=client)

    assert not report.errors
    out = library / "椎名林檎" / "[1999.02.24] 無罪モラトリアム" / "01. 正しい街.flac"
    assert out.is_file()
    audio = FLAC(out)
    assert audio["ALBUMARTIST"] == ["椎名林檎"]
    assert audio["ARTIST"] == ["Sheena Ringo"]
    assert "REPLAYGAIN_TRACK_GAIN" in audio
    assert report.summary_counts()["tag_source_discogs"] == 1
    assert report.summary_counts()["jp_artist_applied"] == 1


def test_e2e_untagged_not_found_applies_replaygain_only(tmp_path: Path) -> None:
    def empty_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        return {}

    # 1) Copy mode: untagged files copied under _untagged/ preserving original path & ReplayGain only
    inbox_c = tmp_path / "inbox_copy"
    lib_c = tmp_path / "lib_copy"
    orig1 = _make_real_flac(inbox_c / "mystery" / "raw_one.flac", {}, amplitude=0.8)
    _make_real_flac(inbox_c / "mystery" / "raw_two.flac", {}, amplitude=0.15)

    cfg_c = OrganizerConfig(mode="copy")
    client_c = MetadataLookupClient(cfg_c.lookup, http_get_json=empty_http)
    rep_c = organize_library(inbox_c, lib_c, cfg_c, lookup_client=client_c)

    assert not rep_c.errors
    assert rep_c.summary_counts()["action_replaygain_only"] == 2
    assert rep_c.summary_counts()["tag_source_not_found"] == 2
    # Originals in inbox remain untouched (no ReplayGain written to :ro inbox)
    assert "REPLAYGAIN_TRACK_GAIN" not in FLAC(orig1)
    copied1 = lib_c / "_untagged" / "mystery" / "raw_one.flac"
    copied2 = lib_c / "_untagged" / "mystery" / "raw_two.flac"
    assert copied1.is_file() and copied2.is_file()
    a1, a2 = FLAC(copied1), FLAC(copied2)
    assert "TITLE" not in a1  # Tags were NOT fabricated
    assert a1["REPLAYGAIN_ALBUM_GAIN"] == a2["REPLAYGAIN_ALBUM_GAIN"]
    assert a1["REPLAYGAIN_TRACK_GAIN"] != a2["REPLAYGAIN_TRACK_GAIN"]

    # 2) Move / in-place mode: stays in place with original filename & ReplayGain only applied
    inbox_m = tmp_path / "inbox_move"
    m1 = _make_real_flac(inbox_m / "raw_album" / "unknown_a.flac", {}, amplitude=0.7)
    m2 = _make_real_flac(inbox_m / "raw_album" / "unknown_b.flac", {}, amplitude=0.2)

    cfg_m = OrganizerConfig(mode="move")
    client_m = MetadataLookupClient(cfg_m.lookup, http_get_json=empty_http)
    rep_m = organize_library(inbox_m, inbox_m, cfg_m, lookup_client=client_m)

    assert not rep_m.errors
    assert m1.is_file() and m2.is_file()
    assert rep_m.summary_counts()["action_replaygain_only"] == 2
    assert FLAC(m1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(m2)["REPLAYGAIN_ALBUM_GAIN"]
    assert FLAC(m1)["REPLAYGAIN_TRACK_GAIN"] != FLAC(m2)["REPLAYGAIN_TRACK_GAIN"]


def test_cli_log_file_toml_config_and_json_report(tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    library = tmp_path / "out"
    log_path = tmp_path / "run.log"
    report_path = tmp_path / "report.json"
    cfg_path = tmp_path / "custom.toml"

    cfg_path.write_text(
        """
[general]
mode = "copy"

[lookup]
enabled = false

[naming]
always_disc_prefix = true

[replaygain]
backend = "rsgain"
loudness = -18.0
fallback_on_missing_tags = true
""",
        encoding="utf-8",
    )

    _make_real_flac(
        inbox / "x.flac",
        {"artist": "Solo", "album": "Mini", "date": "2025-12-24", "tracknumber": "3", "title": "Song"},
    )
    _make_real_flac(inbox / "untagged_dir" / "no_tags.flac", {})
    _make_real_flac(inbox / "#recycle" / "ignored.flac", {})

    rc = cli_main(
        [
            "-i",
            str(inbox),
            "-o",
            str(library),
            "-c",
            str(cfg_path),
            "--log-file",
            str(log_path),
            "--report",
            str(report_path),
            "-v",
        ]
    )
    assert rc == 0
    assert (library / "Solo" / "[2025.12.24] Mini" / "103. Song.flac").is_file()
    assert (library / "_untagged" / "untagged_dir" / "no_tags.flac").is_file()
    assert "REPLAYGAIN_TRACK_GAIN" in FLAC(library / "_untagged" / "untagged_dir" / "no_tags.flac")

    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["summary"]["ignored_dirs"] == 1
    assert data["summary"]["action_full"] == 1
    assert data["summary"]["action_replaygain_only"] == 1

    log_text = log_path.read_text(encoding="utf-8")
    assert "[IGNORE]" in log_text
    assert "#recycle" in log_text
    assert "level=full" in log_text
    assert "level=replaygain_only" in log_text
    assert "Completed:" in log_text
