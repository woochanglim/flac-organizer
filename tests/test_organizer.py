"""Unit and end-to-end integration tests across FLAC, ALAC, MP3, AAC, OGG, DSF, DFF, and SACD ISO."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
from typing import Any
import unicodedata
import wave

from mutagen.flac import FLAC, Picture

from flac_organizer.audio import (
    AudioSpec,
    format_album_quality_suffix,
    format_bitrate_k,
    format_dsd_label,
    format_sample_rate_khz,
    read_audio_info_and_tags,
    write_audio_tags,
)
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


def _make_wav(
    wav_path: Path,
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
    duration_s: float = 0.5,
    sample_rate: int = 44100,
    sample_width: int = 2,
) -> Path:
    """Synthesize a stereo PCM WAV file (16-bit or 24-bit)."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(sample_rate * duration_s)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        frames = bytearray()
        if sample_width == 2:
            for i in range(n_frames):
                val = int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
                frames.extend(struct.pack("<hh", val, val))
        elif sample_width == 3:
            for i in range(n_frames):
                val = int(8388607 * amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
                b = val.to_bytes(3, "little", signed=True)
                frames.extend(b)
                frames.extend(b)
        wf.writeframes(bytes(frames))
    return wav_path


def _make_real_flac(
    dest: Path,
    tags: dict[str, str | list[str]],
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
    duration_s: float = 0.5,
    sample_rate: int = 44100,
    sample_width: int = 2,
    embed_picture: bool = False,
) -> Path:
    """Synthesize a valid FLAC file (16-bit or 24-bit, any sample rate) with Vorbis tags."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    wav_path = dest.with_suffix(".tmp.wav")
    _make_wav(wav_path, amplitude, freq_hz, duration_s, sample_rate, sample_width)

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
        pic.type = 3
        pic.mime = "image/jpeg"
        pic.desc = "Front Cover"
        pic.data = b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"
        audio.add_picture(pic)
    audio.save()
    return dest


def _make_ffmpeg_audio(
    dest: Path,
    codec_args: list[str],
    tags: dict[str, str | list[str]],
    amplitude: float = 0.5,
    sample_rate: int = 44100,
    sample_width: int = 2,
) -> Path:
    """Synthesize real MP3, ALAC (.m4a), AAC (.m4a), or OGG via ffmpeg and write tags."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    wav_path = dest.with_suffix(".tmp.wav")
    _make_wav(wav_path, amplitude=amplitude, duration_s=0.6, sample_rate=sample_rate, sample_width=sample_width)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path), *codec_args, str(dest)],
        check=True,
        capture_output=True,
    )
    wav_path.unlink()
    if tags:
        canon = {k.upper(): ([v] if isinstance(v, str) else list(v)) for k, v in tags.items()}
        write_audio_tags(dest, canon)
    return dest


def _make_real_dsf(dest: Path, sample_rate: int, tags: dict[str, str | list[str]]) -> Path:
    """Build a minimal spec-compliant Sony DSF binary file with ID3v2 tag support."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # DSD chunk (28 bytes): 'DSD ' + chunk_size(28) + total_size + id3_offset(0)
    # fmt chunk (52 bytes): 'fmt ' + chunk_size(52) + version(1) + format_id(0) +
    #   channel_type(2) + channel_num(2) + sample_rate + bits(1) + sample_count + block_size(4096) + reserved(0)
    # data chunk (12 + 8192 bytes): 'data' + chunk_size(8204) + 8192 bytes of 0x69 (DSD silence)
    data_payload = b"\x69" * 8192
    data_chunk = b"data" + struct.pack("<Q", 12 + len(data_payload)) + data_payload
    fmt_chunk = b"fmt " + struct.pack(
        "<QIIIIIIQII",
        52,
        1,
        0,
        2,
        2,
        sample_rate,
        1,
        32768,
        4096,
        0,
    )
    total_size = 28 + len(fmt_chunk) + len(data_chunk)
    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, total_size, 0)
    dest.write_bytes(dsd_chunk + fmt_chunk + data_chunk)
    if tags:
        canon = {k.upper(): ([v] if isinstance(v, str) else list(v)) for k, v in tags.items()}
        write_audio_tags(dest, canon)
    return dest


def _make_real_dff(dest: Path, sample_rate: int, tags: dict[str, str | list[str]]) -> Path:
    """Build a minimal spec-compliant DSDIFF (.dff) binary file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fs_chunk = b"FS  " + struct.pack(">QI", 4, sample_rate)
    chnl_chunk = b"CHNL" + struct.pack(">QH4s4s", 10, 2, b"SLFT", b"SRGT")
    cmpr_chunk = b"CMPR" + struct.pack(">Q4sB", 5, b"DSD ", 0) + b"\x00"  # even padded
    prop_body = b"SND " + fs_chunk + chnl_chunk + cmpr_chunk
    prop_chunk = b"PROP" + struct.pack(">Q", len(prop_body)) + prop_body
    fver_chunk = b"FVER" + struct.pack(">QI", 4, 0x01050000)
    dsd_data = b"\x69" * 64
    dsd_chunk = b"DSD " + struct.pack(">Q", len(dsd_data)) + dsd_data
    frm8_body = b"DSD " + fver_chunk + prop_chunk + dsd_chunk
    frm8 = b"FRM8" + struct.pack(">Q", len(frm8_body)) + frm8_body
    dest.write_bytes(frm8)
    if tags:
        canon = {k.upper(): ([v] if isinstance(v, str) else list(v)) for k, v in tags.items()}
        write_audio_tags(dest, canon)
    return dest


def _make_real_sacd_iso(
    dest: Path,
    album_title: str,
    album_artist: str,
    year: int = 2017,
    month: int = 10,
    day: int = 10,
    disc_num: int = 1,
    disc_total: int = 1,
) -> Path:
    """Build a minimal spec-compliant SACD ISO with SACDMTOC (sector 510) and SACDText (sector 511)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    buf = bytearray(512 * 2048)

    # Sector 510: SACDMTOC
    s510 = 510 * 2048
    buf[s510 : s510 + 8] = b"SACDMTOC"
    buf[s510 + 16 : s510 + 20] = struct.pack(">HH", disc_total, disc_num)
    buf[s510 + 96 : s510 + 100] = struct.pack(">HBB", year, month, day)
    buf[s510 + 102] = 2  # charset (UTF-8 / ISO8859-1)

    # Sector 511: SACDText
    s511 = 511 * 2048
    buf[s511 : s511 + 8] = b"SACDText"
    title_bytes = album_title.encode("utf-8") + b"\x00"
    artist_bytes = album_artist.encode("utf-8") + b"\x00"
    p_title = 64
    p_artist = p_title + len(title_bytes)
    buf[s511 + 16 : s511 + 18] = struct.pack(">H", p_title)
    buf[s511 + 18 : s511 + 20] = struct.pack(">H", p_artist)
    buf[s511 + p_title : s511 + p_title + len(title_bytes)] = title_bytes
    buf[s511 + p_artist : s511 + p_artist + len(artist_bytes)] = artist_bytes

    dest.write_bytes(bytes(buf))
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


def test_audio_quality_badge_formatting() -> None:
    assert format_sample_rate_khz(44100) == "44.1kHz"
    assert format_sample_rate_khz(48000) == "48kHz"
    assert format_sample_rate_khz(88200) == "88.2kHz"
    assert format_sample_rate_khz(96000) == "96kHz"
    assert format_sample_rate_khz(192000) == "192kHz"

    assert format_bitrate_k(320000) == "320K"
    assert format_bitrate_k(318500) == "320K"
    assert format_bitrate_k(192000) == "192K"
    assert format_bitrate_k(256000) == "256K"
    assert format_bitrate_k(245000) == "245K"

    assert format_dsd_label(2822400) == "DSD64"
    assert format_dsd_label(5644800) == "DSD128"
    assert format_dsd_label(11289600) == "DSD256"
    assert format_dsd_label(22579200) == "DSD512"

    assert format_album_quality_suffix([AudioSpec("flac", ".flac", 16, 44100)]) == "[16Bit-44.1kHz]"
    assert format_album_quality_suffix([AudioSpec("flac", ".flac", 24, 96000)]) == "[24Bit-96kHz]"
    assert format_album_quality_suffix([AudioSpec("alac", ".m4a", 16, 44100)]) == "[16Bit-44.1kHz] [ALAC]"
    assert format_album_quality_suffix([AudioSpec("alac", ".m4a", 24, 96000)]) == "[24Bit-96kHz] [ALAC]"
    assert format_album_quality_suffix([AudioSpec("mp3", ".mp3", None, 44100, 320000)]) == "[320K]"
    assert format_album_quality_suffix([AudioSpec("mp3", ".mp3", None, 44100, 192000)]) == "[192K]"
    assert format_album_quality_suffix([AudioSpec("aac", ".m4a", None, 44100, 256000)]) == "[256K] [AAC]"
    assert format_album_quality_suffix([AudioSpec("ogg", ".ogg", None, 44100, 192000)]) == "[192K] [OGG]"
    assert format_album_quality_suffix([AudioSpec("dsd", ".dsf", 1, 2822400)]) == "[DSD64]"
    assert format_album_quality_suffix([AudioSpec("dsd", ".dff", 1, 5644800)]) == "[DSD128]"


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


def test_naming_single_multidisc_and_quality_suffix() -> None:
    cfg = NamingConfig()
    d = parse_date("2024-05-03")
    single = build_relative_target(
        "IU", "The Winning", d, 1, "Shopper", 1, False, cfg, quality_suffix="[24Bit-96kHz]"
    )
    assert single == Path("IU") / "[2024.05.03] The Winning [24Bit-96kHz]" / "01. Shopper.flac"

    multi_d1 = build_relative_target(
        "IU", "Anthology", d, 1, "Opening", 1, True, cfg, quality_suffix="[16Bit-44.1kHz] [ALAC]", ext=".m4a"
    )
    multi_d2 = build_relative_target(
        "IU", "Anthology", d, 12, "Finale", 2, True, cfg, quality_suffix="[16Bit-44.1kHz] [ALAC]", ext=".m4a"
    )
    assert multi_d1 == Path("IU") / "[2024.05.03] Anthology [16Bit-44.1kHz] [ALAC]" / "101. Opening.m4a"
    assert multi_d2 == Path("IU") / "[2024.05.03] Anthology [16Bit-44.1kHz] [ALAC]" / "212. Finale.m4a"

    no_date = build_relative_target("IU", "Singles", None, 3, "Blue", None, False, cfg, quality_suffix="[320K]", ext=".mp3")
    assert no_date == Path("IU") / "Singles [320K]" / "03. Blue.mp3"


def test_sanitize_component_illegal_chars() -> None:
    fw = NamingConfig(sanitize_style="fullwidth")
    us = NamingConfig(sanitize_style="underscore")
    assert sanitize_component("AC/DC: Live?", fw) == "AC／DC： Live？"
    assert sanitize_component("AC/DC: Live?", us) == "AC_DC_ Live_"
    assert sanitize_component("Album...", fw) == "Album"


def test_extract_hints_strips_quality_badges(tmp_path: Path) -> None:
    p1 = tmp_path / "Kenshi Yonezu - STRAY SHEEP (2020) [24Bit-96kHz] [ALAC]" / "01 - Campanella.m4a"
    h1 = extract_hints_from_path(p1, tmp_path, {})
    assert h1.albumartist == "Kenshi Yonezu"
    assert h1.album == "STRAY SHEEP"
    assert h1.date == "2020"
    assert h1.track_num == 1
    assert h1.title == "Campanella"

    p2 = tmp_path / "宇多田ヒカル" / "[2022.01.19] BADモード [DSD64]" / "CD2" / "03. 君に夢中.dsf"
    h2 = extract_hints_from_path(p2, tmp_path, {})
    assert h2.albumartist == "宇多田ヒカル"
    assert h2.album == "BADモード"
    assert h2.date == "2022-01-19"
    assert h2.disc_num == 2
    assert h2.track_num == 3
    assert h2.title == "君に夢中"


def test_japanese_artist_resolution_rules() -> None:
    yonezu = resolve_japanese_artist_from_mb(
        {
            "id": "mb-yonezu",
            "name": "米津玄師",
            "country": "JP",
            "sort-name": "Yonezu, Kenshi",
            "aliases": [
                {"name": "Kenshi Yonezu", "locale": "en", "primary": True, "type": "Artist name"},
            ],
        }
    )
    assert yonezu.is_japanese and yonezu.kanji_name == "米津玄師" and yonezu.english_name == "Kenshi Yonezu"

    sakamoto = resolve_japanese_artist_from_mb(
        {"id": "mb-sakamoto", "name": "坂本龍一", "country": "JP", "sort-name": "Sakamoto, Ryuichi", "aliases": []}
    )
    assert sakamoto.is_japanese and sakamoto.kanji_name == "坂本龍一" and sakamoto.english_name == "Ryuichi Sakamoto"

    iu = resolve_japanese_artist_from_mb(
        {"id": "mb-iu", "name": "아이유", "country": "KR", "aliases": [{"name": "IU", "locale": "en", "primary": True}]}
    )
    assert not iu.is_japanese

    daft = resolve_japanese_artist_from_mb({"id": "mb-daft", "name": "Daft Punk", "country": "FR", "aliases": []})
    assert not daft.is_japanese


# --- Multi-format real-audio end-to-end tests ---


def test_e2e_flac_16bit_and_24bit_coexist_without_collision(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "cd_rip" / "01.flac",
        {"artist": "Artist", "album": "Masterpiece", "date": "2024-05-01", "tracknumber": "1", "title": "Intro"},
        sample_rate=44100,
        sample_width=2,
    )
    _make_real_flac(
        inbox / "hires_rip" / "01.flac",
        {"artist": "Artist", "album": "Masterpiece", "date": "2024-05-01", "tracknumber": "1", "title": "Intro"},
        sample_rate=96000,
        sample_width=3,
    )

    report = organize_library(inbox, library, _offline_cfg(mode="copy"))
    assert not report.errors

    cd_out = library / "Artist" / "[2024.05.01] Masterpiece [16Bit-44.1kHz]" / "01. Intro.flac"
    hr_out = library / "Artist" / "[2024.05.01] Masterpiece [24Bit-96kHz]" / "01. Intro.flac"
    assert cd_out.is_file()
    assert hr_out.is_file()
    assert "REPLAYGAIN_TRACK_GAIN" in FLAC(cd_out)
    assert "REPLAYGAIN_TRACK_GAIN" in FLAC(hr_out)


def test_e2e_alac_mp3_aac_ogg_real_files_and_replaygain(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) ALAC 24Bit-96kHz (.m4a)
    _make_ffmpeg_audio(
        inbox / "alac_dir" / "01.m4a",
        ["-c:a", "alac"],
        {"artist": "ALAC Artist", "album": "Crystal", "date": "2023-07-10", "tracknumber": "1", "title": "Pure"},
        amplitude=0.7,
        sample_rate=96000,
        sample_width=3,
    )
    # 2) MP3 320K & 192K
    _make_ffmpeg_audio(
        inbox / "mp3_320" / "01.mp3",
        ["-c:a", "libmp3lame", "-b:a", "320k"],
        {"artist": "MP3 Artist", "album": "High", "date": "2022-03-15", "tracknumber": "1", "title": "Loud"},
        amplitude=0.7,
    )
    _make_ffmpeg_audio(
        inbox / "mp3_192" / "01.mp3",
        ["-c:a", "libmp3lame", "-b:a", "192k"],
        {"artist": "MP3 Artist", "album": "Mid", "date": "2022-03-15", "tracknumber": "1", "title": "Soft"},
        amplitude=0.2,
    )
    # 3) AAC 256K (.m4a)
    _make_ffmpeg_audio(
        inbox / "aac_dir" / "01.m4a",
        ["-c:a", "aac", "-b:a", "256k"],
        {"artist": "AAC Artist", "album": "Breeze", "date": "2021-11-01", "tracknumber": "1", "title": "Wind"},
        amplitude=0.5,
    )
    # 4) OGG Vorbis 192K (.ogg)
    _make_ffmpeg_audio(
        inbox / "ogg_dir" / "01.ogg",
        ["-c:a", "libvorbis", "-b:a", "192k"],
        {"artist": "OGG Artist", "album": "Forest", "date": "2020-09-20", "tracknumber": "1", "title": "Leaf"},
        amplitude=0.5,
    )

    cfg = _offline_cfg(mode="copy")
    cfg.replaygain.backend = "rsgain"
    report = organize_library(inbox, library, cfg)

    assert not report.errors

    alac_out = library / "ALAC Artist" / "[2023.07.10] Crystal [24Bit-96kHz] [ALAC]" / "01. Pure.m4a"
    mp3_320_out = library / "MP3 Artist" / "[2022.03.15] High [320K]" / "01. Loud.mp3"
    mp3_192_out = library / "MP3 Artist" / "[2022.03.15] Mid [192K]" / "01. Soft.mp3"
    ogg_out = library / "OGG Artist" / "[2020.09.20] Forest [192K] [OGG]" / "01. Leaf.ogg"
    aac_dirs = list((library / "AAC Artist").glob("[[]2021.11.01[]] Breeze [[]*K[]] [[]AAC[]]"))
    assert len(aac_dirs) == 1
    aac_out = aac_dirs[0] / "01. Wind.m4a"

    assert alac_out.is_file()
    assert mp3_320_out.is_file()
    assert mp3_192_out.is_file()
    assert aac_out.is_file()
    assert ogg_out.is_file()

    # Verify ReplayGain was actually written and readable across ALL 5 formats!
    for out_path in (alac_out, mp3_320_out, mp3_192_out, aac_out, ogg_out):
        _, tags = read_audio_info_and_tags(out_path)
        assert "REPLAYGAIN_TRACK_GAIN" in tags, f"Missing RG track gain in {out_path}"
        assert "REPLAYGAIN_ALBUM_GAIN" in tags, f"Missing RG album gain in {out_path}"

    # Verify idempotent re-run skips ReplayGain for all formats
    rerun = organize_library(library, library, _offline_cfg(mode="move"))
    assert not rerun.errors
    assert all(r.status == "skipped" for r in rerun.replaygain)


def test_e2e_dsd_dsf_dff_sacd_iso_and_non_sacd_iso_ignored(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) DSF DSD64 (2.8224 MHz)
    _make_real_dsf(
        inbox / "dsf64" / "01.dsf",
        2822400,
        {"artist": "DSD Artist", "album": "DSF64 Album", "date": "2019-04-12", "tracknumber": "1", "title": "Prelude"},
    )
    # 2) DSF DSD128 (5.6448 MHz)
    _make_real_dsf(
        inbox / "dsf128" / "01.dsf",
        5644800,
        {"artist": "DSD Artist", "album": "DSF128 Album", "date": "2019-04-12", "tracknumber": "1", "title": "Adagio"},
    )
    # 3) DFF DSD64
    _make_real_dff(
        inbox / "dff64" / "01.dff",
        2822400,
        {"artist": "DSD Artist", "album": "DFF64 Album", "date": "2018-06-01", "tracknumber": "1", "title": "Waltz"},
    )
    # 4) Valid SACD ISO with SACDMTOC + SACDText
    _make_real_sacd_iso(
        inbox / "sacd" / "disc.iso",
        album_title="Master SACD",
        album_artist="SACD Artist",
        year=2017,
        month=10,
        day=10,
    )
    # 5) Non-SACD data ISO (must be completely ignored!)
    (inbox / "ubuntu.iso").write_bytes(b"NOT_AN_SACD_IMAGE" * 100)

    report = organize_library(inbox, library, _offline_cfg(mode="copy"))

    assert not report.errors
    assert len(report.tracks) == 4  # ubuntu.iso excluded!
    assert (library / "DSD Artist" / "[2019.04.12] DSF64 Album [DSD64]" / "01. Prelude.dsf").is_file()
    assert (library / "DSD Artist" / "[2019.04.12] DSF128 Album [DSD128]" / "01. Adagio.dsf").is_file()
    assert (library / "DSD Artist" / "[2018.06.01] DFF64 Album [DSD64]" / "01. Waltz.dff").is_file()
    assert (library / "SACD Artist" / "[2017.10.10] Master SACD [DSD64]" / "Master SACD.iso").is_file()
    assert all(r.status == "unsupported" for r in report.replaygain)


# --- Existing FLAC, Synology, Online Lookup, Japanese Artist & Logging tests ---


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
    album_dir = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]"
    out1 = album_dir / "01. 라일락.flac"
    out2 = album_dir / "02. Flu.flac"
    assert out1.is_file()
    assert out2.is_file()
    assert t1.is_file()
    assert (album_dir / "01. 라일락.lrc").read_text(encoding="utf-8") == "[00:01.00]라일락"
    assert (album_dir / "cover.jpg").read_bytes() == b"FAKECOVER"

    a1, a2 = FLAC(out1), FLAC(out2)
    assert a1["TITLE"] == [unicodedata.normalize("NFC", "라일락")]
    assert len(a1.pictures) == 1
    assert a1["REPLAYGAIN_TRACK_GAIN"][0] != a2["REPLAYGAIN_TRACK_GAIN"][0]
    assert a1["REPLAYGAIN_ALBUM_GAIN"][0] == a2["REPLAYGAIN_ALBUM_GAIN"][0]


def test_e2e_multidisc_merge_move_and_prune(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "Alive" / "CD1" / "01.flac",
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
        inbox / "Alive" / "CD2" / "01.flac",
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
    report = organize_library(inbox, library, cfg)

    assert not report.errors
    album_dir = library / "Daft Punk" / "[2007.11.19] Alive [16Bit-44.1kHz]"
    d1 = album_dir / "101. Robot Rock.flac"
    d2 = album_dir / "201. Encore.flac"
    assert d1.is_file() and d2.is_file()
    assert not (inbox / "Alive").exists()
    assert FLAC(d1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(d2)["REPLAYGAIN_ALBUM_GAIN"]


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
    album_dir = library / "Various Artist" / "[2022.08.15] Summer OST [16Bit-44.1kHz]"
    t1, t2 = album_dir / "01. Track 1.flac", album_dir / "02. Track 2.flac"
    assert t1.is_file() and t2.is_file()
    assert FLAC(t1)["ALBUMARTIST"] == ["Various Artist"]
    assert FLAC(t1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(t2)["REPLAYGAIN_ALBUM_GAIN"]


def test_synology_recycle_and_eadir_auto_excluded(tmp_path: Path) -> None:
    inbox = tmp_path / "music"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "Valid" / "01.flac",
        {"artist": "아이유", "album": "Palette", "date": "2017-04-21", "tracknumber": "1", "title": "이 지금"},
    )
    recycle_track = _make_real_flac(
        inbox / "#recycle" / "deleted_song.flac",
        {"artist": "Ghost", "album": "Trash", "date": "2020-01-01", "tracknumber": "1", "title": "Deleted"},
    )
    eadir_track = _make_real_flac(
        inbox / "Valid" / "@eaDir" / "thumb.flac",
        {"artist": "Ghost", "album": "Meta", "date": "2020-01-01", "tracknumber": "1", "title": "Thumb"},
    )

    report = organize_library(inbox, library, _offline_cfg(mode="move", prune_empty_dirs=True))
    assert not report.errors
    assert len(report.tracks) == 1
    assert (library / "아이유" / "[2017.04.21] Palette [16Bit-44.1kHz]" / "01. 이 지금.flac").is_file()
    assert recycle_track.is_file() and eadir_track.is_file()
    assert {"#recycle", "@eaDir"} <= {p.name for p in report.ignored_dirs}


def test_e2e_untagged_musicbrainz_prefers_japanese_and_kanji_en_artist(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "Kenshi Yonezu - STRAY SHEEP (2020) [FLAC]" / "01 - Campanella.flac",
        {},
        amplitude=0.75,
        sample_rate=96000,
        sample_width=3,
    )
    _make_real_flac(
        inbox / "Kenshi Yonezu - STRAY SHEEP (2020) [FLAC]" / "02 - Flamingo.flac",
        {},
        amplitude=0.25,
        sample_rate=96000,
        sample_width=3,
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
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-yonezu", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 2,
                        "tracks": [
                            {"position": 1, "title": "カムパネルラ", "recording": {"id": "rec-1", "title": "カムパネルラ"}},
                            {"position": 2, "title": "Flamingo", "recording": {"id": "rec-2", "title": "Flamingo"}},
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
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup = LookupConfig(enabled=True, providers=["musicbrainz", "discogs"])
    client = MetadataLookupClient(cfg.lookup, http_get_json=fake_http)

    report = organize_library(inbox, library, cfg, lookup_client=client)
    assert not report.errors

    album_dir = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [24Bit-96kHz]"
    out1 = album_dir / "01. カムパネルラ.flac"
    out2 = album_dir / "02. Flamingo.flac"
    assert out1.is_file() and out2.is_file()
    assert FLAC(out1)["ALBUMARTIST"] == ["米津玄師"]
    assert FLAC(out1)["ARTIST"] == ["Kenshi Yonezu"]
    assert report.summary_counts()["tag_source_musicbrainz"] == 2
    assert report.summary_counts()["jp_artist_applied"] == 2


def test_e2e_untagged_not_found_applies_replaygain_only(tmp_path: Path) -> None:
    def empty_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        return {}

    inbox_c = tmp_path / "inbox_copy"
    lib_c = tmp_path / "lib_copy"
    orig1 = _make_real_flac(inbox_c / "mystery" / "raw_one.flac", {}, amplitude=0.8)
    _make_real_flac(inbox_c / "mystery" / "raw_two.flac", {}, amplitude=0.15)

    cfg_c = OrganizerConfig(mode="copy")
    rep_c = organize_library(inbox_c, lib_c, cfg_c, lookup_client=MetadataLookupClient(cfg_c.lookup, http_get_json=empty_http))
    assert not rep_c.errors
    assert rep_c.summary_counts()["action_replaygain_only"] == 2
    assert "REPLAYGAIN_TRACK_GAIN" not in FLAC(orig1)
    c1 = lib_c / "_untagged" / "mystery" / "raw_one.flac"
    c2 = lib_c / "_untagged" / "mystery" / "raw_two.flac"
    assert FLAC(c1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(c2)["REPLAYGAIN_ALBUM_GAIN"]
    assert FLAC(c1)["REPLAYGAIN_TRACK_GAIN"] != FLAC(c2)["REPLAYGAIN_TRACK_GAIN"]


def test_cli_no_quality_suffix_and_log_file_report(tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    library = tmp_path / "out"
    log_path = tmp_path / "run.log"
    report_path = tmp_path / "report.json"

    _make_real_flac(
        inbox / "x.flac",
        {"artist": "Solo", "album": "Mini", "date": "2025-12-24", "tracknumber": "3", "title": "Song"},
    )
    _make_real_flac(inbox / "#recycle" / "ignored.flac", {})

    rc = cli_main(
        [
            "-i",
            str(inbox),
            "-o",
            str(library),
            "--mode",
            "copy",
            "--no-online-lookup",
            "--no-quality-suffix",
            "--log-file",
            str(log_path),
            "--report",
            str(report_path),
            "-v",
        ]
    )
    assert rc == 0
    # Without quality suffix when --no-quality-suffix is passed
    assert (library / "Solo" / "[2025.12.24] Mini" / "03. Song.flac").is_file()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["summary"]["ignored_dirs"] == 1
    assert data["summary"]["action_full"] == 1
    assert "[IGNORE]" in log_path.read_text(encoding="utf-8")


def test_mixed_codec_and_quality_majority_with_v_suffix(tmp_path: Path) -> None:
    # Unit checks for majority + (v)
    assert (
        format_album_quality_suffix(
            [
                AudioSpec("flac", ".flac", 24, 96000),
                AudioSpec("flac", ".flac", 24, 96000),
                AudioSpec("flac", ".flac", 16, 44100),
            ]
        )
        == "[24Bit-96kHz] (v)"
    )
    assert (
        format_album_quality_suffix(
            [
                AudioSpec("alac", ".m4a", 16, 44100),
                AudioSpec("alac", ".m4a", 16, 44100),
                AudioSpec("mp3", ".mp3", None, 44100, 320000),
            ]
        )
        == "[16Bit-44.1kHz] [ALAC] (v)"
    )
    assert (
        format_album_quality_suffix(
            [
                AudioSpec("mp3", ".mp3", None, 44100, 320000),
                AudioSpec("mp3", ".mp3", None, 44100, 320000),
                AudioSpec("mp3", ".mp3", None, 44100, 192000),
            ]
        )
        == "[320K] (v)"
    )

    # E2E: same album folder has 2 tracks of 24Bit-96kHz FLAC + 1 bonus track of 320K MP3
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(
        inbox / "mixed_album" / "01.flac",
        {"artist": "MixArt", "album": "Deluxe", "date": "2024-06-01", "tracknumber": "1", "title": "One"},
        amplitude=0.7,
        sample_rate=96000,
        sample_width=3,
    )
    _make_real_flac(
        inbox / "mixed_album" / "02.flac",
        {"artist": "MixArt", "album": "Deluxe", "date": "2024-06-01", "tracknumber": "2", "title": "Two"},
        amplitude=0.3,
        sample_rate=96000,
        sample_width=3,
    )
    _make_ffmpeg_audio(
        inbox / "mixed_album" / "03.mp3",
        ["-c:a", "libmp3lame", "-b:a", "320k"],
        {"artist": "MixArt", "album": "Deluxe", "date": "2024-06-01", "tracknumber": "3", "title": "Bonus"},
        amplitude=0.5,
    )

    report = organize_library(inbox, library, _offline_cfg(mode="copy"))
    assert not report.errors
    album_dir = library / "MixArt" / "[2024.06.01] Deluxe [24Bit-96kHz] (v)"
    f1 = album_dir / "01. One.flac"
    f2 = album_dir / "02. Two.flac"
    f3 = album_dir / "03. Bonus.mp3"
    assert f1.is_file() and f2.is_file() and f3.is_file()

    # Unified ReplayGain across all 3 tracks (FLAC + MP3)
    _, t1 = read_audio_info_and_tags(f1)
    _, t3 = read_audio_info_and_tags(f3)
    assert t1["REPLAYGAIN_ALBUM_GAIN"] == t3["REPLAYGAIN_ALBUM_GAIN"]


def test_multidisc_conditional_disc_subdir_vs_flat(tmp_path: Path) -> None:
    # Case 1: --no-disc-prefix (filename has NO disc info -> DISC1/, DISC2/ with quality on parent only)
    in1 = tmp_path / "in_no_prefix"
    out1 = tmp_path / "out_no_prefix"
    _make_real_flac(
        in1 / "Album" / "CD1" / "01.flac",
        {
            "artist": "Band",
            "album": "Double",
            "date": "2021-05-05",
            "discnumber": "1/2",
            "tracknumber": "1",
            "title": "First",
        },
        amplitude=0.75,
    )
    _make_real_flac(
        in1 / "Album" / "CD2" / "01.flac",
        {
            "artist": "Band",
            "album": "Double",
            "date": "2021-05-05",
            "discnumber": "2/2",
            "tracknumber": "1",
            "title": "Second",
        },
        amplitude=0.2,
    )
    cfg1 = _offline_cfg(mode="copy")
    cfg1.naming.disc_prefix_in_filename = False
    rep1 = organize_library(in1, out1, cfg1)
    assert not rep1.errors

    parent1 = out1 / "Band" / "[2021.05.05] Double [16Bit-44.1kHz]"
    d1_f = parent1 / "DISC1" / "01. First.flac"
    d2_f = parent1 / "DISC2" / "01. Second.flac"
    assert d1_f.is_file() and d2_f.is_file()
    # Unified Album Gain across DISC1 and DISC2!
    assert FLAC(d1_f)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(d2_f)["REPLAYGAIN_ALBUM_GAIN"]
    assert FLAC(d1_f)["REPLAYGAIN_TRACK_GAIN"] != FLAC(d2_f)["REPLAYGAIN_TRACK_GAIN"]

    # Case 2: CD1/ and CD2/ subfolders with NO DISCNUMBER tag -> DISC1/01. Title, DISC2/01. Title (no collision!)
    in2 = tmp_path / "in_no_disc_tag"
    out2 = tmp_path / "out_no_disc_tag"
    _make_real_flac(
        in2 / "Live" / "CD1" / "01.flac",
        {"artist": "Band", "album": "Live", "date": "2022-01-01", "tracknumber": "1", "title": "Opening"},
        sample_rate=96000,
        sample_width=3,
    )
    _make_real_flac(
        in2 / "Live" / "CD2" / "01.flac",
        {"artist": "Band", "album": "Live", "date": "2022-01-01", "tracknumber": "1", "title": "Encore"},
        sample_rate=44100,
        sample_width=2,
    )
    rep2 = organize_library(in2, out2, _offline_cfg(mode="copy"))
    assert not rep2.errors
    # Mixed quality (1x 24Bit-96kHz + 1x 16Bit-44.1kHz -> tie-break prefers higher quality + (v)) on parent ONLY!
    parent2 = out2 / "Band" / "[2022.01.01] Live [24Bit-96kHz] (v)"
    assert (parent2 / "DISC1" / "01. Opening.flac").is_file()
    assert (parent2 / "DISC2" / "01. Encore.flac").is_file()

    # Case 3: Multi-disc SACD .iso -> DISC1/Album.iso, DISC2/Album.iso (quality [DSD64] on parent ONLY)
    in3 = tmp_path / "in_sacd_multi"
    out3 = tmp_path / "out_sacd_multi"
    _make_real_sacd_iso(in3 / "box" / "d1.iso", "Symphony", "Orchestra", 2018, 3, 15, disc_num=1, disc_total=2)
    _make_real_sacd_iso(in3 / "box" / "d2.iso", "Symphony", "Orchestra", 2018, 3, 15, disc_num=2, disc_total=2)
    rep3 = organize_library(in3, out3, _offline_cfg(mode="copy"))
    assert not rep3.errors
    parent3 = out3 / "Orchestra" / "[2018.03.15] Symphony [DSD64]"
    assert (parent3 / "DISC1" / "Symphony.iso").is_file()
    assert (parent3 / "DISC2" / "Symphony.iso").is_file()

    # Idempotent re-run on DISC1/DISC2 output preserves structure & skips ReplayGain
    rerun1 = organize_library(out1, out1, cfg1)
    assert not rerun1.errors
    assert all(t.status == "unchanged" for t in rerun1.tracks)
    assert all(r.status == "skipped" for r in rerun1.replaygain)


def test_itunes_jp_immediate_hit_and_us_artist_fallback(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(inbox / "Kenshi Yonezu - STRAY SHEEP" / "01 - Campanella.flac", {})

    called_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        called_urls.append(url)
        if "itunes.apple.com/search" in url and "entity=album" in url and "country=JP" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 1522949576,
                        "artistId": 506704894,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP - Single",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                        "primaryGenreName": "J-Pop",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=1522949576" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 1522949576},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "カムパネルラ",
                        "artistName": "米津玄師",
                        "artistId": 506704894,
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                        "primaryGenreName": "J-Pop",
                    },
                ],
            }
        # MusicBrainz has no artist record -> triggers iTunes US storefront fallback!
        if "musicbrainz.org/ws/2/artist" in url:
            return {"artists": []}
        if "itunes.apple.com/lookup" in url and "id=506704894" in url and "country=US" in url:
            return {"resultCount": 1, "results": [{"artistId": 506704894, "artistName": "Kenshi Yonezu"}]}
        raise AssertionError(f"Unexpected URL (should NOT call Discogs or MB release): {url}")

    cfg = OrganizerConfig(mode="copy")
    assert cfg.lookup.providers == ["itunes", "discogs", "musicbrainz"]
    report = organize_library(inbox, library, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http))

    assert not report.errors
    out = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    assert out.is_file()
    audio = FLAC(out)
    assert audio["ALBUM"] == ["STRAY SHEEP"]  # Apple Music " - Single" suffix stripped!
    assert audio["ALBUMARTIST"] == ["米津玄師"]
    assert audio["ARTIST"] == ["Kenshi Yonezu"]  # Resolved via iTunes US fallback!
    assert audio["GENRE"] == ["J-Pop"]
    assert report.summary_counts()["tag_source_itunes"] == 1
    assert report.summary_counts()["jp_artist_applied"] == 1
    assert not any("discogs.com" in u for u in called_urls)
    assert not any("musicbrainz.org/ws/2/release" in u for u in called_urls)


def test_non_jp_itunes_checks_through_musicbrainz_and_upgrades_to_jp_original(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(inbox / "Kenshi Yonezu - STRAY SHEEP" / "01 - Campanella.flac", {})

    called_providers: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "entity=album" in url:
            called_providers.append("itunes")
            # iTunes only returns romanized/English metadata (NO Japanese script!)
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 777,
                        "artistId": 888,
                        "artistName": "Kenshi Yonezu",
                        "collectionName": "STRAY SHEEP",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=777" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 777},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "Campanella",
                        "artistName": "Kenshi Yonezu",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "api.discogs.com" in url:
            called_providers.append("discogs")
            return {"results": []}
        if "musicbrainz.org/ws/2/release/?" in url:
            called_providers.append("musicbrainz")
            return {
                "releases": [
                    {
                        "id": "mb-rel-jp",
                        "score": 98,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 1,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-yonezu", "name": "米津玄師"}}],
                    }
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-rel-jp" in url:
            return {
                "id": "mb-rel-jp",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-yonezu", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 1,
                        "tracks": [{"position": 1, "title": "カムパネルラ", "recording": {"id": "rec-1", "title": "カムパネルラ"}}],
                    }
                ],
            }
        if "musicbrainz.org/ws/2/artist/art-yonezu" in url:
            return {
                "id": "art-yonezu",
                "name": "米津玄師",
                "country": "JP",
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
            }
        if "musicbrainz.org/ws/2/artist/?" in url:
            # During iTunes non-JP provisional pass, simulate artist not yet resolved so iTunes stays non-JP
            return {"artists": []}
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(inbox, library, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http))

    assert not report.errors
    assert "itunes" in called_providers
    assert "discogs" in called_providers
    assert "musicbrainz" in called_providers
    # Upgraded to MusicBrainz JP original!
    out = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    assert out.is_file()
    assert report.summary_counts()["tag_source_musicbrainz"] == 1
    assert "upgraded from itunes for JP original" in report.tracks[0].lookup_detail


def test_western_album_checks_all_providers_then_keeps_itunes_priority(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(inbox / "Daft Punk - Discovery" / "01. One More Time.flac", {})

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "entity=album" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 555,
                        "artistId": 666,
                        "artistName": "Daft Punk",
                        "collectionName": "Discovery",
                        "trackCount": 1,
                        "releaseDate": "2001-03-12T08:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=555" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 555},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "One More Time",
                        "artistName": "Daft Punk",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url:
            return {"artists": [{"id": "dp", "score": 100, "name": "Daft Punk", "country": "FR"}]}
        # Discogs & MusicBrainz release have no JP original
        return {}

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(inbox, library, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http))

    assert not report.errors
    out = library / "Daft Punk" / "[2001.03.12] Discovery [16Bit-44.1kHz]" / "01. One More Time.flac"
    assert out.is_file()
    assert report.summary_counts()["tag_source_itunes"] == 1
    assert "checked through musicbrainz, no JP original found" in report.tracks[0].lookup_detail


def test_korean_album_hits_itunes_kr_first_without_touching_discogs_or_mb(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(inbox / "아이유 - LILAC" / "01. 라일락.flac", {})

    called_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        called_urls.append(url)
        if "itunes.apple.com/search" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 9001,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 1,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=9001" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 9001},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(inbox, library, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http))

    assert not report.errors
    assert (library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac").is_file()
    assert report.summary_counts()["tag_source_itunes"] == 1
    assert "country=KR" in called_urls[0]
    assert len(called_urls) == 2  # Only KR search + KR lookup!


def test_force_lookup_refreshes_existing_tags_and_preserves_on_miss(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Track 1: Already has complete (romanized/incomplete-date) tags + custom LYRICS + embedded art
    _make_real_flac(
        inbox / "yonezu" / "01.flac",
        {
            "artist": "Kenshi Yonezu",
            "album": "STRAY SHEEP",
            "date": "2020",
            "tracknumber": "1",
            "title": "Campanella",
            "lyrics": "keep existing lyrics",
        },
        embed_picture=True,
    )
    # Track 2: Already has complete tags for a private recording NOT found in any online DB
    _make_real_flac(
        inbox / "private" / "01.flac",
        {
            "artist": "Home Band",
            "album": "Living Room Tape",
            "date": "2024-02-02",
            "tracknumber": "1",
            "title": "Jam Session",
        },
    )

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "STRAY" in url and "country=JP" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 1522949576,
                        "artistId": 506704894,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                        "primaryGenreName": "J-Pop",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=1522949576" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 1522949576},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "カムパネルラ",
                        "artistName": "米津玄師",
                        "artistId": 506704894,
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                        "primaryGenreName": "J-Pop",
                    },
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url and "506704894" not in url:
            if "%E7%B1%B3%E6%B4%A5" in url or "Yonezu" in url:
                return {
                    "artists": [
                        {
                            "id": "art-yonezu",
                            "score": 100,
                            "name": "米津玄師",
                            "country": "JP",
                            "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                        }
                    ]
                }
            return {"artists": []}
        # Everything else (including private Living Room Tape) returns no match
        return {}

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.force_update = True
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )

    assert not report.errors

    # Track 1 refreshed to JP original + Kanji/EN artist + exact date + genre, while preserving lyrics & cover!
    out1 = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    assert out1.is_file()
    a1 = FLAC(out1)
    assert a1["ALBUMARTIST"] == ["米津玄師"]
    assert a1["ARTIST"] == ["Kenshi Yonezu"]
    assert a1["TITLE"] == ["カムパネルラ"]
    assert a1["DATE"] == ["2020-08-05"]
    assert a1["GENRE"] == ["J-Pop"]
    assert a1["LYRICS"] == ["keep existing lyrics"]
    assert len(a1.pictures) == 1

    # Track 2 not found online -> safely kept existing tags & organized normally!
    out2 = library / "Home Band" / "[2024.02.02] Living Room Tape [16Bit-44.1kHz]" / "01. Jam Session.flac"
    assert out2.is_file()
    assert FLAC(out2)["TITLE"] == ["Jam Session"]

    c = report.summary_counts()
    assert c["tag_source_itunes"] == 1
    assert c["tag_source_existing"] == 1
    assert c["tag_source_not_found"] == 0
    assert any("[force-updated]" in t.lookup_detail for t in report.tracks)
    assert any("force-lookup miss (kept existing tags)" in t.lookup_detail for t in report.tracks)


def test_step_progress_percentage_reporting(tmp_path: Path) -> None:
    import io

    from flac_organizer.progress import ProgressReporter

    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    _make_real_flac(
        inbox / "alb" / "01.flac",
        {"artist": "Art", "album": "Alb", "date": "2024-01-01", "tracknumber": "1", "title": "One"},
    )
    _make_real_flac(
        inbox / "alb" / "02.flac",
        {"artist": "Art", "album": "Alb", "date": "2024-01-01", "tracknumber": "2", "title": "Two"},
    )
    (inbox / "alb" / "cover.jpg").write_bytes(b"IMG")

    # 1) Default inline=True: updates same line (\r\x1b[2K) within each step, exactly 1 newline per step (6 total!)
    inline_buf = io.StringIO()
    prog = ProgressReporter(stream=inline_buf, enabled=True, inline=True)
    report = organize_library(inbox, library, _offline_cfg(mode="copy"), progress=prog)
    assert not report.errors

    out = inline_buf.getvalue()
    assert out.count("\n") == 6
    for step_num in range(1, 7):
        assert f"[Step {step_num}/6]" in out
    assert "\r\x1b[2K[Step 1/6]" in out
    assert " 50.0% (1/2)" in out
    assert "100.0% (2/2" in out
    assert "100.0% (1/1" in out

    # 2) Plain line mode (--plain-progress) has no ANSI escape codes
    plain_buf = io.StringIO()
    plain_prog = ProgressReporter(stream=plain_buf, enabled=True, inline=False)
    plain_prog.start_step(1, 6, "테스트", 2)
    plain_prog.update(1, "a.flac")
    plain_prog.update(2, "b.flac")
    plain_prog.finish_step()
    assert "\r" not in plain_buf.getvalue()
    assert " 50.0% (1/2)" in plain_buf.getvalue()
    assert "100.0% (2/2" in plain_buf.getvalue()

    # 3) Disabled progress emits nothing
    silent_buf = io.StringIO()
    silent_prog = ProgressReporter(stream=silent_buf, enabled=False)
    silent_prog.start_step(1, 6, "테스트", 2)
    silent_prog.update(1)
    silent_prog.finish_step()
    assert silent_buf.getvalue() == ""


def test_tag_write_failure_prevents_filename_change(tmp_path: Path, monkeypatch: Any) -> None:
    import flac_organizer.organizer as org_mod

    def boom_write_tags(path: Path, tags: dict[str, list[str]]) -> None:
        raise OSError("simulated tag write failure")

    monkeypatch.setattr(org_mod, "write_audio_tags", boom_write_tags)

    # 1) Move mode: tag write fails -> file must stay at original path and NOT be renamed/moved
    in_m = tmp_path / "in_move"
    out_m = tmp_path / "out_move"
    src_m = _make_real_flac(
        in_m / "orig.flac",
        {"artist": "Art", "album": "Alb", "date": "2024/01/01", "tracknumber": "1", "title": "Song"},
    )
    rep_m = organize_library(in_m, out_m, _offline_cfg(mode="move"))
    assert len(rep_m.errors) == 1
    assert src_m.is_file()
    assert not (out_m / "Art" / "[2024.01.01] Alb [16Bit-44.1kHz]" / "01. Song.flac").exists()

    # 2) Copy mode: tag write fails on staging copy -> final destination must NOT exist & staging file cleaned up
    in_c = tmp_path / "in_copy"
    out_c = tmp_path / "out_copy"
    src_c = _make_real_flac(
        in_c / "orig.flac",
        {"artist": "Art", "album": "Alb", "date": "2024/01/01", "tracknumber": "1", "title": "Song"},
    )
    rep_c = organize_library(in_c, out_c, _offline_cfg(mode="copy"))
    assert len(rep_c.errors) == 1
    assert src_c.is_file()
    alb_dir_c = out_c / "Art" / "[2024.01.01] Alb [16Bit-44.1kHz]"
    assert not (alb_dir_c / "01. Song.flac").exists()
    assert not list(alb_dir_c.glob(".flac_org_stage_*")) if alb_dir_c.exists() else True


def test_native_existing_tags_preserved_over_non_native_online_lookup(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) Japanese native existing tags -> online only returns romanized/English
    _make_real_flac(
        inbox / "jp_orig" / "raw_01.flac",
        {
            "albumartist": "米津玄師",
            "artist": "Kenshi Yonezu",
            "album": "馬と鹿",
            "date": "2019-09-11",
            "tracknumber": "1",
            "title": "馬と鹿",
        },
    )
    # 2) Korean native existing tags -> online only returns English
    _make_real_flac(
        inbox / "kr_orig" / "raw_01.flac",
        {
            "artist": "아이유",
            "album": "꽃갈피",
            "date": "2014-05-16",
            "tracknumber": "1",
            "title": "나의 옛날 이야기",
        },
    )
    # 3) Per-field native protection: existing TITLE is Japanese, online has JP artist + English TITLE
    _make_real_flac(
        inbox / "jp_partial" / "raw_01.flac",
        {
            "albumartist": "米津玄師",
            "artist": "米津玄師",
            "album": "STRAY SHEEP",
            "date": "2020",
            "tracknumber": "1",
            "title": "カムパネルラ",
        },
    )

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        # Online only has English/romanized results for jp_orig and kr_orig
        if "itunes.apple.com/search" in url and "%E9%A6%AC" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 101,
                        "artistName": "Kenshi Yonezu",
                        "collectionName": "Uma to Shika",
                        "trackCount": 1,
                        "releaseDate": "2019-09-11T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=101" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 101},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "Uma to Shika",
                        "artistName": "Kenshi Yonezu",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "itunes.apple.com/search" in url and "%EA%BD%83" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 202,
                        "artistName": "IU",
                        "collectionName": "A Flower Bookmark",
                        "trackCount": 1,
                        "releaseDate": "2014-05-16T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=202" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 202},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "My Old Story",
                        "artistName": "IU",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        # For jp_partial: online has JP artist + English track title ("Campanella") + exact date
        if "itunes.apple.com/search" in url and "STRAY" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 303,
                        "artistId": 506704894,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=303" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 303},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "Campanella",
                        "artistName": "米津玄師",
                        "artistId": 506704894,
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    },
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url:
            if "%E7%B1%B3%E6%B4%A5" in url or "Yonezu" in url:
                return {
                    "artists": [
                        {
                            "id": "art-yonezu",
                            "score": 100,
                            "name": "米津玄師",
                            "country": "JP",
                            "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                        }
                    ]
                }
            return {"artists": []}
        return {}

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.force_update = True
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )

    assert not report.errors

    # 1) Japanese native tags kept & filename formatted using native Japanese tags!
    jp_out = library / "米津玄師" / "[2019.09.11] 馬と鹿 [16Bit-44.1kHz]" / "01. 馬と鹿.flac"
    assert jp_out.is_file()
    assert FLAC(jp_out)["ALBUM"] == ["馬と鹿"]
    assert FLAC(jp_out)["TITLE"] == ["馬と鹿"]
    assert FLAC(jp_out)["ALBUMARTIST"] == ["米津玄師"]

    # 2) Korean native tags kept & filename formatted using native Korean tags!
    kr_out = library / "아이유" / "[2014.05.16] 꽃갈피 [16Bit-44.1kHz]" / "01. 나의 옛날 이야기.flac"
    assert kr_out.is_file()
    assert FLAC(kr_out)["ALBUM"] == ["꽃갈피"]
    assert FLAC(kr_out)["TITLE"] == ["나의 옛날 이야기"]
    assert FLAC(kr_out)["ALBUMARTIST"] == ["아이유"]
    assert FLAC(kr_out)["ARTIST"] == ["아이유"]

    # 3) Per-field native protection: native Japanese TITLE preserved while DATE & JP artist rule updated!
    partial_out = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    assert partial_out.is_file()
    assert FLAC(partial_out)["TITLE"] == ["カムパネルラ"]
    assert FLAC(partial_out)["DATE"] == ["2020-08-05"]
    assert FLAC(partial_out)["ALBUMARTIST"] == ["米津玄師"]
    assert FLAC(partial_out)["ARTIST"] == ["Kenshi Yonezu"]


def test_single_folder_never_splits_and_multi_artist_uses_various_artist(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) Single folder with DIFFERENT explicit ALBUMARTIST, ALBUM, and DATE tags
    #    -> MUST stay in ONE folder under "Various Artist" (never split!)
    _make_real_flac(
        inbox / "drama_ost" / "01.flac",
        {
            "albumartist": "Singer One",
            "artist": "Singer One",
            "album": "Drama OST",
            "date": "2023-05-01",
            "tracknumber": "1",
            "title": "Opening",
        },
        amplitude=0.7,
    )
    _make_real_flac(
        inbox / "drama_ost" / "02.flac",
        {
            "albumartist": "Singer Two",
            "artist": "Singer Two",
            "album": "Drama OST",
            "date": "2023-05-01",
            "tracknumber": "2",
            "title": "Theme",
        },
        amplitude=0.3,
    )
    _make_real_flac(
        inbox / "drama_ost" / "03.flac",
        {
            "albumartist": "Singer Three",
            "artist": "Singer Three",
            "album": "Drama OST Part.2",
            "date": "2023-05-15",
            "tracknumber": "3",
            "title": "Ending",
        },
        amplitude=0.5,
    )

    # 2) Mix / playlist folder where every track has a different artist, album, and year
    #    -> MUST stay in ONE folder: Various Artist / Drive Mix [16Bit-44.1kHz]
    _make_real_flac(
        inbox / "Drive Mix" / "01.flac",
        {
            "albumartist": "Artist Alpha",
            "artist": "Artist Alpha",
            "album": "Alpha Album",
            "date": "2019-01-10",
            "tracknumber": "1",
            "title": "Track Alpha",
        },
    )
    _make_real_flac(
        inbox / "Drive Mix" / "02.flac",
        {
            "albumartist": "Artist Beta",
            "artist": "Artist Beta",
            "album": "Beta Album",
            "date": "2021-06-20",
            "tracknumber": "2",
            "title": "Track Beta",
        },
    )
    _make_real_flac(
        inbox / "Drive Mix" / "03.flac",
        {
            "albumartist": "Artist Gamma",
            "artist": "Artist Gamma",
            "album": "Gamma Album",
            "date": "2024-09-05",
            "tracknumber": "3",
            "title": "Track Gamma",
        },
    )

    # 3) Single-artist album with featuring guest -> MUST stay under single artist (NOT Various Artist!)
    _make_real_flac(
        inbox / "iu_palette" / "01.flac",
        {
            "albumartist": "아이유",
            "artist": "아이유",
            "album": "Palette",
            "date": "2017-04-21",
            "tracknumber": "1",
            "title": "이 지금",
        },
    )
    _make_real_flac(
        inbox / "iu_palette" / "02.flac",
        {
            "albumartist": "아이유",
            "artist": "아이유 feat. G-Dragon",
            "album": "Palette",
            "date": "2017-04-21",
            "tracknumber": "2",
            "title": "팔레트",
        },
    )

    report = organize_library(inbox, library, _offline_cfg(mode="copy"))
    assert not report.errors

    # Verify exactly 3 output album folders total (1 per source folder -> zero splitting!)
    va_root = library / "Various Artist"
    assert sorted(p.name for p in library.iterdir()) == ["Various Artist", "아이유"]
    assert sorted(p.name for p in va_root.iterdir()) == [
        "Drive Mix [16Bit-44.1kHz]",
        "[2023.05.01] Drama OST [16Bit-44.1kHz]",
    ]

    # Case 1 assertions
    ost_dir = va_root / "[2023.05.01] Drama OST [16Bit-44.1kHz]"
    o1, o2, o3 = ost_dir / "01. Opening.flac", ost_dir / "02. Theme.flac", ost_dir / "03. Ending.flac"
    assert o1.is_file() and o2.is_file() and o3.is_file()
    for p, expected_artist in [(o1, "Singer One"), (o2, "Singer Two"), (o3, "Singer Three")]:
        a = FLAC(p)
        assert a["ALBUMARTIST"] == ["Various Artist"]
        assert a["ARTIST"] == [expected_artist]
    assert FLAC(o1)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(o2)["REPLAYGAIN_ALBUM_GAIN"] == FLAC(o3)["REPLAYGAIN_ALBUM_GAIN"]

    # Case 2 assertions
    mix_dir = va_root / "Drive Mix [16Bit-44.1kHz]"
    assert (mix_dir / "01. Track Alpha.flac").is_file()
    assert (mix_dir / "02. Track Beta.flac").is_file()
    assert (mix_dir / "03. Track Gamma.flac").is_file()
    assert FLAC(mix_dir / "01. Track Alpha.flac")["ALBUMARTIST"] == ["Various Artist"]
    assert FLAC(mix_dir / "02. Track Beta.flac")["ARTIST"] == ["Artist Beta"]

    # Case 3 assertions: single artist with feat. stays under 아이유
    iu_dir = library / "아이유" / "[2017.04.21] Palette [16Bit-44.1kHz]"
    assert (iu_dir / "01. 이 지금.flac").is_file()
    assert (iu_dir / "02. 팔레트.flac").is_file()
    assert FLAC(iu_dir / "02. 팔레트.flac")["ALBUMARTIST"] == ["아이유"]
    assert FLAC(iu_dir / "02. 팔레트.flac")["ARTIST"] == ["아이유 feat. G-Dragon"]

    # 4) Multi-artist Japanese compilation: ALBUMARTIST stays "Various Artist" while track ARTIST becomes English
    in_jp = tmp_path / "in_jp_va"
    out_jp = tmp_path / "out_jp_va"
    _make_real_flac(
        in_jp / "jpop_best" / "01.flac",
        {
            "albumartist": "米津玄師",
            "artist": "米津玄師",
            "album": "J-POP BEST",
            "date": "2022-01-01",
            "tracknumber": "1",
            "title": "Lemon",
        },
    )
    _make_real_flac(
        in_jp / "jpop_best" / "02.flac",
        {
            "albumartist": "宇多田ヒカル",
            "artist": "宇多田ヒカル",
            "album": "J-POP BEST",
            "date": "2022-01-01",
            "tracknumber": "2",
            "title": "First Love",
        },
    )

    def fake_jp_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "musicbrainz.org/ws/2/artist" in url:
            if "%E7%B1%B3%E6%B4%A5" in url:
                return {
                    "artists": [
                        {
                            "id": "a1",
                            "score": 100,
                            "name": "米津玄師",
                            "country": "JP",
                            "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                        }
                    ]
                }
            if "%E5%AE%87%E5%A4%9A%E7%94%B0" in url:
                return {
                    "artists": [
                        {
                            "id": "a2",
                            "score": 100,
                            "name": "宇多田ヒカル",
                            "country": "JP",
                            "aliases": [{"name": "Hikaru Utada", "locale": "en", "primary": True}],
                        }
                    ]
                }
        return {}

    cfg_jp = OrganizerConfig(mode="copy")
    rep_jp = organize_library(
        in_jp,
        out_jp,
        cfg_jp,
        lookup_client=MetadataLookupClient(cfg_jp.lookup, http_get_json=fake_jp_http),
    )
    assert not rep_jp.errors
    jp_dir = out_jp / "Various Artist" / "[2022.01.01] J-POP BEST [16Bit-44.1kHz]"
    j1, j2 = jp_dir / "01. Lemon.flac", jp_dir / "02. First Love.flac"
    assert j1.is_file() and j2.is_file()
    assert FLAC(j1)["ALBUMARTIST"] == ["Various Artist"]
    assert FLAC(j1)["ARTIST"] == ["Kenshi Yonezu"]
    assert FLAC(j2)["ALBUMARTIST"] == ["Various Artist"]
    assert FLAC(j2)["ARTIST"] == ["Hikaru Utada"]


def test_garbled_mojibake_detection_precision() -> None:
    from flac_organizer.tags import is_garbled_text

    # Real mojibake / broken encodings MUST be detected
    assert is_garbled_text("아이유".encode("cp949").decode("latin-1"))  # ¾ÆÀÌÀ¯
    assert is_garbled_text("라일락".encode("cp949").decode("latin-1"))  # ¶óÀÏ¶ô
    assert is_garbled_text("사랑해".encode("cp949").decode("latin-1"))  # »ç¶ûÇØ
    assert is_garbled_text("米津玄師".encode("cp932").decode("latin-1"))
    assert is_garbled_text("カムパネルラ".encode("cp932").decode("cp1252"))
    assert is_garbled_text("아이유".encode("utf-8").decode("latin-1"))
    assert is_garbled_text("カムパネルラ".encode("utf-8").decode("cp932"))
    assert is_garbled_text("Track \ufffd Title")
    assert is_garbled_text("ï¿½ï¿½ï¿½")
    assert is_garbled_text("占쏙옙占쏙옙")
    assert is_garbled_text("???")
    assert is_garbled_text("?? - ????")

    # Valid multilingual & accented text MUST NOT trigger false positives
    for valid in (
        "Beyoncé",
        "Björk",
        "Sigur Rós",
        "Röyksopp",
        "Motörhead",
        "Café del Mar",
        "Édith Piaf",
        "Ångström",
        "Crème Brûlée",
        "Mötley Crüe",
        "아이유",
        "라일락",
        "나의 옛날 이야기",
        "米津玄師",
        "宇多田ヒカル",
        "カムパネルラ",
        "周杰倫",
        "What?",
        "Why??",
        "Daft Punk",
    ):
        assert not is_garbled_text(valid), f"False positive on valid text: {valid!r}"


def test_garbled_tags_trigger_folder_filename_lookup_and_repair(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) Korean CP949-as-Latin1 garbled tags in cleanly named folder/filename (WITHOUT --force-lookup!)
    _make_real_flac(
        inbox / "아이유 - LILAC" / "01. 라일락.flac",
        {
            "artist": "아이유".encode("cp949").decode("latin-1"),
            "albumartist": "아이유".encode("cp949").decode("latin-1"),
            "album": "라일락".encode("cp949").decode("latin-1"),
            "title": "???",
            "tracknumber": "1",
            "date": "2021",
        },
    )
    # 2) Japanese UTF-8-as-CP932 garbled tags in cleanly named folder/filename
    _make_real_flac(
        inbox / "JPOP" / "Kenshi Yonezu - STRAY SHEEP" / "01_Campanella.flac",
        {
            "artist": "米津玄師".encode("cp932").decode("latin-1"),
            "albumartist": "米津玄師".encode("cp932").decode("latin-1"),
            "album": "STRAY SHEEP",
            "title": "カムパネルラ".encode("utf-8").decode("cp932"),
            "tracknumber": "1",
        },
    )
    # 3) Garbled tags with NO online match -> MUST fall back to ReplayGain-only (never create mojibake folders!)
    _make_real_flac(
        inbox / "unknown_garbled" / "raw_mystery.flac",
        {
            "artist": "아이유".encode("cp949").decode("latin-1"),
            "album": "라일락".encode("cp949").decode("latin-1"),
            "title": "???",
            "tracknumber": "1",
        },
    )

    queried_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        queried_urls.append(url)
        # Ensure mojibake strings were NEVER sent in search queries!
        assert "%BE%C6" not in url and "%B6%F3" not in url
        if "itunes.apple.com/search" in url and "LILAC" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 5001,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 1,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=5001" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 5001},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "itunes.apple.com/search" in url and "STRAY" in url and "country=JP" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 5002,
                        "artistId": 506704894,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=5002" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 5002},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "カムパネルラ",
                        "artistName": "米津玄師",
                        "artistId": 506704894,
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url and "%E7%B1%B3%E6%B4%A5" in url:
            return {
                "artists": [
                    {
                        "id": "art-yonezu",
                        "score": 100,
                        "name": "米津玄師",
                        "country": "JP",
                        "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                    }
                ]
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.force_update = False  # Must trigger automatically on garbled tags!
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )

    assert not report.errors
    kr_out = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac"
    jp_out = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    rg_out = library / "_untagged" / "unknown_garbled" / "raw_mystery.flac"
    assert kr_out.is_file()
    assert jp_out.is_file()
    assert rg_out.is_file()

    assert FLAC(kr_out)["ARTIST"] == ["아이유"]
    assert FLAC(kr_out)["ALBUM"] == ["LILAC"]
    assert FLAC(kr_out)["TITLE"] == ["라일락"]
    assert FLAC(jp_out)["ALBUMARTIST"] == ["米津玄師"]
    assert FLAC(jp_out)["ARTIST"] == ["Kenshi Yonezu"]
    assert FLAC(jp_out)["TITLE"] == ["カムパネルラ"]

    c = report.summary_counts()
    assert c["tag_issue_garbled"] == 3
    assert c["tag_source_itunes"] == 2
    assert c["action_replaygain_only"] == 1
    assert any("[repaired garbled tags]" in t.lookup_detail for t in report.tracks)


def test_unreadable_corrupt_tags_recovered_from_folder_filename_lookup(tmp_path: Path) -> None:
    import pytest

    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # 1) Create a real FLAC file and corrupt its VORBIS_COMMENT block structure so FLAC() raises
    corrupt_flac = _make_real_flac(
        inbox / "아이유 - LILAC" / "01. 라일락.flac",
        {"title": "PLACEHOLDER"},
    )
    flac_bytes = bytearray(corrupt_flac.read_bytes())
    # Walk FLAC metadata blocks starting at offset 4 to locate VORBIS_COMMENT (type 4)
    pos = 4
    vc_payload_pos = None
    while pos + 4 <= len(flac_bytes):
        hdr = flac_bytes[pos]
        is_last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(flac_bytes[pos + 1 : pos + 4], "big")
        if btype == 4:
            vc_payload_pos = pos + 4
            break
        pos += 4 + blen
        if is_last:
            break
    assert vc_payload_pos is not None
    # Overwrite vendor_length (uint32 LE) with an out-of-bounds value -> unreadable VORBIS_COMMENT
    flac_bytes[vc_payload_pos : vc_payload_pos + 4] = b"\xff\xff\x00\x00"
    corrupt_flac.write_bytes(bytes(flac_bytes))

    # Confirm mutagen.flac.FLAC genuinely cannot read tags from corrupt_flac!
    with pytest.raises(Exception):
        FLAC(corrupt_flac)

    # 2) Create a real MP3 file and prepend a malformed ID3v2 header before valid MPEG frames
    corrupt_mp3 = _make_ffmpeg_audio(
        inbox / "Daft Punk - Discovery" / "01. One More Time.mp3",
        ["-c:a", "libmp3lame", "-b:a", "192k"],
        {},
    )
    mp3_orig = corrupt_mp3.read_bytes()
    # Corrupt ID3v2 header with invalid version 0xFF 0xFF and garbage frame bytes
    bad_id3 = b"ID3\xff\xff\x00\x00\x00\x00\x10" + (b"\xde\xad\xbe\xef" * 4)
    corrupt_mp3.write_bytes(bad_id3 + mp3_orig)

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "LILAC" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 6001,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 1,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=6001" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 6001},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "itunes.apple.com/search" in url and "Discovery" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 6002,
                        "artistName": "Daft Punk",
                        "collectionName": "Discovery",
                        "trackCount": 1,
                        "releaseDate": "2001-03-12T08:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=6002" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 6002},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "One More Time",
                        "artistName": "Daft Punk",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )

    assert not report.errors
    out_flac = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac"
    out_mp3 = library / "Daft Punk" / "[2001.03.12] Discovery [192K]" / "01. One More Time.mp3"
    assert out_flac.is_file()
    assert out_mp3.is_file()

    # Repaired output files MUST now be cleanly readable with valid UTF-8 tags!
    assert FLAC(out_flac)["TITLE"] == ["라일락"]
    assert FLAC(out_flac)["ALBUM"] == ["LILAC"]
    _, mp3_tags = read_audio_info_and_tags(out_mp3)
    assert mp3_tags["TITLE"] == ["One More Time"]
    assert mp3_tags["ALBUM"] == ["Discovery"]
    assert mp3_tags["ARTIST"] == ["Daft Punk"]
    assert report.summary_counts()["tag_issue_unreadable"] >= 1
    assert any("[repaired unreadable tags]" in t.lookup_detail for t in report.tracks)


def test_filename_only_album_and_track_discovery_across_providers(tmp_path: Path) -> None:
    # 1) iTunes: generic folder 'Downloads' (no album name!) -> discovers album from filenames
    in_it = tmp_path / "in_itunes"
    out_it = tmp_path / "out_itunes"
    _make_real_flac(in_it / "Downloads" / "01. 아이유 - 라일락.flac", {})
    _make_real_flac(in_it / "Downloads" / "02. 아이유 - Flu.flac", {})

    def fake_itunes(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "entity=song" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "collectionId": 7001,
                        "collectionName": "LILAC",
                        "artistName": "아이유",
                        "trackName": "라일락",
                        "trackNumber": 1,
                        "trackCount": 2,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=7001" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 7001},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 2,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "Flu",
                        "artistName": "아이유",
                        "trackNumber": 2,
                        "trackCount": 2,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        return {}

    cfg_it = OrganizerConfig(mode="copy")
    cfg_it.lookup.providers = ["itunes"]
    rep_it = organize_library(
        in_it, out_it, cfg_it, lookup_client=MetadataLookupClient(cfg_it.lookup, http_get_json=fake_itunes)
    )
    assert not rep_it.errors
    assert (out_it / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac").is_file()
    assert (out_it / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "02. Flu.flac").is_file()

    # 2) Discogs: generic folder 'New Folder' (no album name!) -> discovers release via track= filename search
    in_dg = tmp_path / "in_discogs"
    out_dg = tmp_path / "out_discogs"
    _make_real_flac(in_dg / "New Folder" / "01. Daft Punk - One More Time.flac", {})
    _make_real_flac(in_dg / "New Folder" / "02. Daft Punk - Aerodynamic.flac", {})

    def fake_discogs(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "api.discogs.com/database/search" in url and "track=One+More+Time" in url:
            return {"results": [{"id": 8801, "title": "Daft Punk - Discovery", "country": "France"}]}
        if "api.discogs.com/releases/8801" in url:
            return {
                "id": 8801,
                "title": "Discovery",
                "released": "2001-03-12",
                "artists": [{"name": "Daft Punk"}],
                "tracklist": [
                    {"type_": "track", "position": "1", "title": "One More Time"},
                    {"type_": "track", "position": "2", "title": "Aerodynamic"},
                ],
            }
        return {}

    cfg_dg = OrganizerConfig(mode="copy")
    cfg_dg.lookup.providers = ["discogs"]
    rep_dg = organize_library(
        in_dg, out_dg, cfg_dg, lookup_client=MetadataLookupClient(cfg_dg.lookup, http_get_json=fake_discogs)
    )
    assert not rep_dg.errors
    assert (out_dg / "Daft Punk" / "[2001.03.12] Discovery [16Bit-44.1kHz]" / "01. One More Time.flac").is_file()
    assert (out_dg / "Daft Punk" / "[2001.03.12] Discovery [16Bit-44.1kHz]" / "02. Aerodynamic.flac").is_file()

    # 3) MusicBrainz: noisy custom folder 'my_random_rip' -> drops noisy release filter & expands release across folder
    in_mb = tmp_path / "in_mb"
    out_mb = tmp_path / "out_mb"
    _make_real_flac(in_mb / "my_random_rip" / "01. Kenshi Yonezu - Campanella.flac", {})
    _make_real_flac(in_mb / "my_random_rip" / "02. Kenshi Yonezu - Flamingo.flac", {})

    def fake_mb(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "/ws/2/release/?" in url:
            return {"releases": []}
        if "/ws/2/recording/?" in url:
            # Fail when noisy folder 'my_random_rip' is included; succeed on retry without release filter!
            if "my_random_rip" in url:
                return {"recordings": []}
            return {
                "recordings": [
                    {
                        "id": "rec-1",
                        "score": 98,
                        "title": "カムパネルラ",
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                        "releases": [
                            {
                                "id": "rel-jp-99",
                                "title": "STRAY SHEEP",
                                "country": "JP",
                                "date": "2020-08-05",
                                "media": [{"position": 1, "track-count": 2, "track": [{"number": "1"}]}],
                            }
                        ],
                    }
                ]
            }
        if "/ws/2/release/rel-jp-99" in url:
            return {
                "id": "rel-jp-99",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 2,
                        "tracks": [
                            {"position": 1, "title": "カムパネルラ", "recording": {"id": "rec-1", "title": "カムパネルラ"}},
                            {"position": 2, "title": "Flamingo", "recording": {"id": "rec-2", "title": "Flamingo"}},
                        ],
                    }
                ],
            }
        if "/ws/2/artist/art-y" in url:
            return {
                "id": "art-y",
                "name": "米津玄師",
                "country": "JP",
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
            }
        return {}

    cfg_mb = OrganizerConfig(mode="copy")
    cfg_mb.lookup.providers = ["musicbrainz"]
    rep_mb = organize_library(
        in_mb, out_mb, cfg_mb, lookup_client=MetadataLookupClient(cfg_mb.lookup, http_get_json=fake_mb)
    )
    assert not rep_mb.errors
    assert (out_mb / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac").is_file()
    assert (out_mb / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "02. Flamingo.flac").is_file()


def test_default_config_searches_online_for_normal_tags(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Normal, complete tags (with romanized JP title & year-only date) — NO --force-lookup needed!
    _make_real_flac(
        inbox / "OldMusic" / "random_file.flac",
        {
            "artist": "Kenshi Yonezu",
            "album": "STRAY SHEEP",
            "date": "2020",
            "tracknumber": "1",
            "title": "Campanella",
        },
    )

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        # Must search using clean TAG artist ('Kenshi Yonezu'), NOT parent folder 'OldMusic'!
        assert "OldMusic" not in url
        if "itunes.apple.com/search" in url and "STRAY" in url and "country=JP" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 9901,
                        "artistId": 506704894,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=9901" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 9901},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "カムパネルラ",
                        "artistName": "米津玄師",
                        "artistId": 506704894,
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url and "%E7%B1%B3%E6%B4%A5" in url:
            return {
                "artists": [
                    {
                        "id": "art-yonezu",
                        "score": 100,
                        "name": "米津玄師",
                        "country": "JP",
                        "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                    }
                ]
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    assert cfg.lookup.force_update is True
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )

    assert not report.errors
    out = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "01. カムパネルラ.flac"
    assert out.is_file()
    a = FLAC(out)
    assert a["ALBUMARTIST"] == ["米津玄師"]
    assert a["ARTIST"] == ["Kenshi Yonezu"]
    assert a["TITLE"] == ["カムパネルラ"]
    assert a["DATE"] == ["2020-08-05"]
    assert report.summary_counts()["tag_source_itunes"] == 1


def test_parse_filename_segments_mixed_patterns() -> None:
    from flac_organizer.lookup import parse_filename_segments

    segs, d, t, dt = parse_filename_segments("Kenshi Yonezu - STRAY SHEEP - 01 - Campanella")
    assert segs == ["Kenshi Yonezu", "STRAY SHEEP", "Campanella"] and d is None and t == 1 and dt is None

    segs, d, t, dt = parse_filename_segments("[2020.08.05] 米津玄師 - STRAY SHEEP - 01. カムパネルラ [24Bit-96kHz]")
    assert segs == ["米津玄師", "STRAY SHEEP", "カムパネルラ"] and t == 1 and dt == "2020-08-05"

    segs, d, t, dt = parse_filename_segments("아이유_LILAC_01_라일락")
    assert segs == ["아이유", "LILAC", "라일락"] and t == 1

    segs, d, t, dt = parse_filename_segments("Kenshi Yonezu_STRAY SHEEP_01_Campanella")
    assert segs == ["Kenshi Yonezu", "STRAY SHEEP", "Campanella"] and t == 1

    segs, d, t, dt = parse_filename_segments("[아이유] 01. 라일락")
    assert segs == ["아이유", "라일락"] and t == 1

    segs, d, t, dt = parse_filename_segments("01.One More Time-Daft Punk")
    assert segs == ["One More Time", "Daft Punk"] and t == 1

    segs, d, t, dt = parse_filename_segments("아이유 - LILAC [2021] 01. 라일락")
    assert segs == ["아이유", "LILAC", "라일락"] and t == 1 and dt == "2021"

    segs, d, t, dt = parse_filename_segments("01. 라일락 (아이유)")
    assert segs == ["라일락", "아이유"] and t == 1

    # Hyphenated genre words like J-Pop must NOT be split erroneously
    segs, d, t, dt = parse_filename_segments("01. J-Pop Song")
    assert segs == ["J-Pop Song"] and t == 1


def test_mixed_filename_splitting_with_garbled_tags_and_miss_keeps_original(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    bad_artist = "아이유".encode("cp949").decode("latin-1")
    bad_album = "라일락".encode("cp949").decode("latin-1")

    # 1) Mixed underscore filename '아이유_LILAC_01_라일락.flac' with garbled tags inside generic folder
    _make_real_flac(
        inbox / "Downloads" / "아이유_LILAC_01_라일락.flac",
        {"artist": bad_artist, "album": bad_album, "title": "???", "tracknumber": "1"},
    )

    # 2) Reversed 'Title - Artist' filenames in one folder with garbled tags -> folder consensus swaps automatically!
    _make_real_flac(
        inbox / "mix_reversed" / "01. 라일락 - 아이유.flac",
        {"artist": bad_artist, "album": bad_album, "title": "???", "tracknumber": "1"},
    )
    _make_real_flac(
        inbox / "mix_reversed" / "02. Flu - 아이유.flac",
        {"artist": bad_artist, "album": bad_album, "title": "???", "tracknumber": "2"},
    )

    # 3) Tight-hyphen reversed single file '01.One More Time-Daft Punk.flac' with garbled tags
    _make_real_flac(
        inbox / "single_tight" / "01.One More Time-Daft Punk.flac",
        {"artist": "???", "album": "???", "title": "???", "tracknumber": "1"},
    )

    # 4) Unresolvable garbled-tag file -> MUST keep original filename AND original TAG (ReplayGain only!)
    orig_miss_tags = {"artist": bad_artist, "album": bad_album, "title": "???", "tracknumber": "99"}
    _make_real_flac(
        inbox / "unmatched_dir" / "Unknown_Artist_99_Totally_Nonexistent_Track.flac",
        orig_miss_tags,
    )

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        # Case 1: album search for LILAC
        if "itunes.apple.com/search" in url and "entity=album" in url and "LILAC" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 8101,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 2,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        # Case 2: song discovery for reversed folder ('01. 라일락 - 아이유')
        if "itunes.apple.com/search" in url and "entity=song" in url and "%EB%9D%BC%EC%9D%BC%EB%9D%BD" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "collectionId": 8101,
                        "collectionName": "LILAC",
                        "artistName": "아이유",
                        "trackName": "라일락",
                        "trackNumber": 1,
                        "trackCount": 2,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=8101" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 8101},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 2,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "Flu",
                        "artistName": "아이유",
                        "trackNumber": 2,
                        "trackCount": 2,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        # Case 3: tight-hyphen '01.One More Time-Daft Punk' via iTunes song search
        if "itunes.apple.com/search" in url and "entity=song" in url and "One+More+Time" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackId": 999,
                        "collectionId": 8102,
                        "collectionName": "Discovery",
                        "artistName": "Daft Punk",
                        "trackName": "One More Time",
                        "trackNumber": 1,
                        "trackCount": 14,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2001-03-12T08:00:00Z",
                    }
                ],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    # Note: Case 1 & Case 2 both resolve to 아이유 / [2021.03.25] LILAC / 01. 라일락.flac if run together,
    # so run Case 1 separately from Case 2+3+4 to avoid intentional destination collision on track 01.
    in_a = tmp_path / "in_a"
    out_a = tmp_path / "out_a"
    _make_real_flac(
        in_a / "Downloads" / "아이유_LILAC_01_라일락.flac",
        {"artist": bad_artist, "album": bad_album, "title": "???", "tracknumber": "1"},
    )
    rep_a = organize_library(
        in_a, out_a, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http)
    )
    assert not rep_a.errors
    assert (out_a / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac").is_file()

    # Remove Downloads from inbox before running Case 2, 3, 4 together
    (inbox / "Downloads" / "아이유_LILAC_01_라일락.flac").unlink()
    rep_b = organize_library(
        inbox, library, cfg, lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http)
    )
    assert not rep_b.errors
    assert (library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac").is_file()
    assert (library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "02. Flu.flac").is_file()
    assert (library / "Daft Punk" / "[2001.03.12] Discovery [16Bit-44.1kHz]" / "01. One More Time.flac").is_file()

    # Case 4: Unmatched garbled file kept exact original filename & original TAGs untouched (ReplayGain only!)
    kept = library / "_untagged" / "unmatched_dir" / "Unknown_Artist_99_Totally_Nonexistent_Track.flac"
    assert kept.is_file()
    kept_audio = FLAC(kept)
    assert kept_audio["ARTIST"] == [bad_artist]
    assert kept_audio["TITLE"] == ["???"]
    assert "REPLAYGAIN_TRACK_GAIN" in kept_audio


def test_step2_granular_substep_progress_reporting(tmp_path: Path) -> None:
    import io

    from flac_organizer.progress import ProgressReporter

    inbox = tmp_path / "inbox"
    library = tmp_path / "library"

    # Album 1: Korean album resolved immediately in iTunes (KR)
    _make_real_flac(inbox / "아이유 - LILAC" / "01. 라일락.flac", {})
    # Album 2: Track not in iTunes/Discogs, resolved in MusicBrainz
    _make_real_flac(inbox / "Kenshi Yonezu - STRAY SHEEP" / "01. Campanella.flac", {})

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "LILAC" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 4001,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 1,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=4001" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 4001},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "라일락",
                        "artistName": "아이유",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        if "musicbrainz.org/ws/2/release/?" in url and "STRAY" in url:
            return {
                "releases": [
                    {
                        "id": "mb-ss-1",
                        "score": 98,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 1,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                    }
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-ss-1" in url:
            return {
                "id": "mb-ss-1",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 1,
                        "tracks": [{"position": 1, "title": "カムパネルラ", "recording": {"id": "rec-1", "title": "カムパネルラ"}}],
                    }
                ],
            }
        if "musicbrainz.org/ws/2/artist/art-y" in url:
            return {
                "id": "art-y",
                "name": "米津玄師",
                "country": "JP",
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    buf = io.StringIO()
    prog = ProgressReporter(stream=buf, enabled=True, inline=True)
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
        progress=prog,
    )
    assert not report.errors

    out = buf.getvalue()
    # 5 main steps (1, 3, 4, 5, 6) + 5 Step-2 substeps (2-1..2-5) = exactly 10 lines!
    assert out.count("\n") == 10
    assert "[Step 1/6]" in out
    assert "[Step 2-1/5] 힌트 추출 (태그/폴더/파일명)" in out
    assert "[Step 2-2/5] iTunes 조회" in out
    assert "[Step 2-3/5] Discogs 조회" in out
    assert "[Step 2-4/5] MusicBrainz 조회" in out
    assert "[Step 2-5/5] 온라인 태그 병합 & 검증" in out
    assert "매칭 1곡" in out
    assert "반영 2곡, 유지 0곡, 미발견 0곡" in out
    assert "조회 중:" in out
    # Discogs & MusicBrainz only queried the 1 remaining track (1/1), NOT the already-resolved Korean track!
    assert "[Step 2-3/5] Discogs 조회: [####################] 100.0% (1/1," in out
    assert "[Step 2-4/5] MusicBrainz 조회: [####################] 100.0% (1/1," in out

    # Also test case where iTunes resolves 100% of tracks -> Discogs & MusicBrainz immediately show '이전 단계에서 완료'
    in_kr = tmp_path / "in_kr_only"
    out_kr = tmp_path / "out_kr_only"
    _make_real_flac(in_kr / "아이유 - LILAC" / "01. 라일락.flac", {})
    buf_kr = io.StringIO()
    rep_kr = organize_library(
        in_kr,
        out_kr,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
        progress=ProgressReporter(stream=buf_kr, enabled=True, inline=True),
    )
    assert not rep_kr.errors
    kr_out = buf_kr.getvalue()
    assert "[Step 2-3/5] Discogs 조회: 100.0% (0/0 - 이전 단계에서 완료)" in kr_out
    assert "[Step 2-4/5] MusicBrainz 조회: 100.0% (0/0 - 이전 단계에서 완료)" in kr_out


def test_track_count_proximity_score_ordering() -> None:
    from flac_organizer.lookup import track_count_proximity_score

    # For a 10-track folder: exact 10 > deluxe 11 > deluxe 12 > undersized 8 > bloated 25 > 1-track single
    exact = track_count_proximity_score(10, 10)
    deluxe_1 = track_count_proximity_score(11, 10)
    deluxe_2 = track_count_proximity_score(12, 10)
    under_8 = track_count_proximity_score(8, 10)
    bloated_25 = track_count_proximity_score(25, 10)
    single_1 = track_count_proximity_score(1, 10)

    assert exact == 1.0
    assert exact > deluxe_1 > deluxe_2 > bloated_25 > single_1
    assert exact > under_8 > single_1
    assert single_1 <= 0.05


def test_whole_album_track_count_first_matching_across_all_providers(tmp_path: Path) -> None:
    # 1) iTunes: 3-track folder must pick 3-track Full Album over 1-track Single and 15-track Best Of
    in_it = tmp_path / "in_it"
    out_it = tmp_path / "out_it"
    for n, title in [(1, "라일락"), (2, "Flu"), (3, "Coin")]:
        _make_real_flac(in_it / "아이유 - LILAC" / f"{n:02d}. {title}.flac", {})

    def fake_itunes(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "entity=album" in url:
            return {
                "resultCount": 3,
                "results": [
                    # Appears first: 1-track single
                    {
                        "wrapperType": "collection",
                        "collectionId": 1001,
                        "artistName": "아이유",
                        "collectionName": "LILAC - Single",
                        "trackCount": 1,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    },
                    # Appears second: 15-track compilation
                    {
                        "wrapperType": "collection",
                        "collectionId": 1002,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 15,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    },
                    # Appears third: exact 3-track edition
                    {
                        "wrapperType": "collection",
                        "collectionId": 1003,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "trackCount": 3,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    },
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=1003" in url:
            return {
                "resultCount": 4,
                "results": [
                    {"wrapperType": "collection", "collectionId": 1003},
                    {"wrapperType": "track", "kind": "song", "trackName": "라일락", "artistName": "아이유", "trackNumber": 1, "trackCount": 3, "discNumber": 1, "discCount": 1},
                    {"wrapperType": "track", "kind": "song", "trackName": "Flu", "artistName": "아이유", "trackNumber": 2, "trackCount": 3, "discNumber": 1, "discCount": 1},
                    {"wrapperType": "track", "kind": "song", "trackName": "Coin", "artistName": "아이유", "trackNumber": 3, "trackCount": 3, "discNumber": 1, "discCount": 1},
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=1001" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 1001},
                    {"wrapperType": "track", "kind": "song", "trackName": "라일락", "artistName": "아이유", "trackNumber": 1, "trackCount": 1, "discNumber": 1, "discCount": 1},
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=1002" in url:
            return {
                "resultCount": 16,
                "results": [{"wrapperType": "collection", "collectionId": 1002}]
                + [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": tname,
                        "artistName": "아이유",
                        "trackNumber": idx,
                        "trackCount": 15,
                        "discNumber": 1,
                        "discCount": 1,
                    }
                    for idx, tname in enumerate(
                        ["라일락", "Flu", "Coin"] + [f"Bonus {i}" for i in range(4, 16)], start=1
                    )
                ],
            }
        return {}

    cfg_it = OrganizerConfig(mode="copy")
    cfg_it.lookup.providers = ["itunes"]
    rep_it = organize_library(
        in_it, out_it, cfg_it, lookup_client=MetadataLookupClient(cfg_it.lookup, http_get_json=fake_itunes)
    )
    assert not rep_it.errors
    f1 = FLAC(out_it / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac")
    f3 = FLAC(out_it / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "03. Coin.flac")
    assert f1["TRACKTOTAL"] == ["03"]
    assert f3["TRACKTOTAL"] == ["03"]

    # 2) Discogs: inspects top candidate release tracklists and picks exact 3-track Album over 1-track Single & 10-track Comp
    in_dc = tmp_path / "in_dc"
    out_dc = tmp_path / "out_dc"
    for n, title in [(1, "Alpha"), (2, "Beta"), (3, "Gamma")]:
        _make_real_flac(in_dc / "Test Band - Trilogy" / f"{n:02d}. {title}.flac", {})

    def fake_discogs(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "api.discogs.com/database/search" in url:
            return {
                "results": [
                    {"id": 501, "title": "Test Band - Trilogy", "country": "US", "format": ["CD", "Single"]},
                    {"id": 502, "title": "Test Band - Trilogy", "country": "US", "format": ["CD", "Compilation"]},
                    {"id": 503, "title": "Test Band - Trilogy", "country": "US", "format": ["CD", "Album"]},
                ]
            }
        if "api.discogs.com/releases/501" in url:
            return {
                "id": 501,
                "title": "Trilogy (Single)",
                "released": "2022-05-01",
                "artists": [{"name": "Test Band"}],
                "tracklist": [{"position": "1", "title": "Alpha", "type_": "track"}],
            }
        if "api.discogs.com/releases/502" in url:
            return {
                "id": 502,
                "title": "Trilogy (Best Of)",
                "released": "2022-05-01",
                "artists": [{"name": "Test Band"}],
                "tracklist": [
                    {"position": str(i), "title": t, "type_": "track"}
                    for i, t in enumerate(["Alpha", "Beta", "Gamma"] + [f"Extra {k}" for k in range(4, 11)], 1)
                ],
            }
        if "api.discogs.com/releases/503" in url:
            return {
                "id": 503,
                "title": "Trilogy",
                "released": "2022-05-01",
                "artists": [{"name": "Test Band"}],
                "tracklist": [
                    {"position": "1", "title": "Alpha", "type_": "track"},
                    {"position": "2", "title": "Beta", "type_": "track"},
                    {"position": "3", "title": "Gamma", "type_": "track"},
                ],
            }
        return {}

    cfg_dc = OrganizerConfig(mode="copy")
    cfg_dc.lookup.providers = ["discogs"]
    cfg_dc.lookup.normalize_japanese_artist = False
    rep_dc = organize_library(
        in_dc, out_dc, cfg_dc, lookup_client=MetadataLookupClient(cfg_dc.lookup, http_get_json=fake_discogs)
    )
    assert not rep_dc.errors
    d3 = FLAC(out_dc / "Test Band" / "[2022.05.01] Trilogy [16Bit-44.1kHz]" / "03. Gamma.flac")
    assert d3["TRACKTOTAL"] == ["03"]
    assert d3["ALBUM"] == ["Trilogy"]

    # 3) MusicBrainz: 3-track folder picks 3-track Full Album (score=95) over 1-track Single (score=100)
    in_mb = tmp_path / "in_mb"
    out_mb = tmp_path / "out_mb"
    for n, title in [(1, "カムパネルラ"), (2, "Flamingo"), (3, "感電")]:
        _make_real_flac(in_mb / "STRAY SHEEP" / f"{n:02d}. {title}.flac", {})

    def fake_mb(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "/ws/2/release/?" in url:
            return {
                "releases": [
                    {
                        "id": "mb-single-1",
                        "score": 100,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 1,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                    },
                    {
                        "id": "mb-full-3",
                        "score": 95,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 3,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                    },
                ]
            }
        if "/ws/2/release/mb-single-1" in url:
            return {
                "id": "mb-single-1",
                "title": "STRAY SHEEP (Single)",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                "media": [{"position": 1, "track-count": 1, "tracks": [{"position": 1, "title": "カムパネルラ", "recording": {"id": "r1", "title": "カムパネルラ"}}]}],
            }
        if "/ws/2/release/mb-full-3" in url:
            return {
                "id": "mb-full-3",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 3,
                        "tracks": [
                            {"position": 1, "title": "カムパネルラ", "recording": {"id": "r1", "title": "カムパネルラ"}},
                            {"position": 2, "title": "Flamingo", "recording": {"id": "r2", "title": "Flamingo"}},
                            {"position": 3, "title": "感電", "recording": {"id": "r3", "title": "感電"}},
                        ],
                    }
                ],
            }
        if "/ws/2/artist/art-y" in url:
            return {
                "id": "art-y",
                "name": "米津玄師",
                "country": "JP",
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
            }
        return {}

    cfg_mb = OrganizerConfig(mode="copy")
    cfg_mb.lookup.providers = ["musicbrainz"]
    rep_mb = organize_library(
        in_mb, out_mb, cfg_mb, lookup_client=MetadataLookupClient(cfg_mb.lookup, http_get_json=fake_mb)
    )
    assert not rep_mb.errors
    m3 = FLAC(out_mb / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / "03. 感電.flac")
    assert m3["TRACKTOTAL"] == ["03"]
    assert m3["MUSICBRAINZ_ALBUMID"] == ["mb-full-3"]


def test_whole_folder_no_piecemeal_splitting_across_providers(tmp_path: Path) -> None:
    """When iTunes only matches 1/3 tracks (a 1-track single), ALL 3 tracks (not just 2 leftovers)
    must be passed to Discogs and MusicBrainz, and MusicBrainz's cohesive 3-track album wins for the whole folder.
    """
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    for n, title in [(1, "カムパネルラ"), (2, "Flamingo"), (3, "感電")]:
        _make_real_flac(inbox / "米津玄師 - STRAY SHEEP" / f"{n:02d}. {title}.flac", {})

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        # iTunes only has a 1-track single (matches only track 1 of 3)
        if "itunes.apple.com/search" in url and "entity=album" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 7771,
                        "artistName": "米津玄師",
                        "collectionName": "STRAY SHEEP - Single",
                        "trackCount": 1,
                        "releaseDate": "2020-08-05T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=7771" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 7771},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "カムパネルラ",
                        "artistName": "米津玄師",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                    },
                ],
            }
        # Discogs returns no results
        if "api.discogs.com" in url:
            return {"results": []}
        # MusicBrainz has the cohesive 3-track album
        if "musicbrainz.org/ws/2/release/?" in url:
            return {
                "releases": [
                    {
                        "id": "mb-cohesive-3",
                        "score": 98,
                        "title": "STRAY SHEEP",
                        "country": "JP",
                        "date": "2020-08-05",
                        "track-count": 3,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                    }
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-cohesive-3" in url:
            return {
                "id": "mb-cohesive-3",
                "title": "STRAY SHEEP",
                "date": "2020-08-05",
                "artist-credit": [{"name": "米津玄師", "artist": {"id": "art-y", "name": "米津玄師"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 3,
                        "tracks": [
                            {"position": 1, "title": "カムパネルラ", "recording": {"id": "r1", "title": "カムパネルラ"}},
                            {"position": 2, "title": "Flamingo", "recording": {"id": "r2", "title": "Flamingo"}},
                            {"position": 3, "title": "感電", "recording": {"id": "r3", "title": "感電"}},
                        ],
                    }
                ],
            }
        if "musicbrainz.org/ws/2/artist" in url:
            return {
                "id": "art-y",
                "name": "米津玄師",
                "country": "JP",
                "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                "artists": [
                    {
                        "id": "art-y",
                        "score": 100,
                        "name": "米津玄師",
                        "country": "JP",
                        "aliases": [{"name": "Kenshi Yonezu", "locale": "en", "primary": True}],
                    }
                ],
            }
        return {}

    import io
    from flac_organizer.progress import ProgressReporter

    cfg = OrganizerConfig(mode="copy")
    buf = io.StringIO()
    prog = ProgressReporter(stream=buf, enabled=True, inline=True)
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
        progress=prog,
    )
    assert not report.errors

    # ALL 3 tracks (including track 1!) must adopt MusicBrainz's cohesive 3-track album — NO split between iTunes and MB!
    assert len(report.tracks) == 3
    assert all(rec.tag_source == "musicbrainz" for rec in report.tracks)
    assert report.summary_counts()["tag_source_musicbrainz"] == 3
    assert report.summary_counts()["tag_source_itunes"] == 0
    for fn in ("01. カムパネルラ.flac", "02. Flamingo.flac", "03. 感電.flac"):
        p = library / "米津玄師" / "[2020.08.05] STRAY SHEEP [16Bit-44.1kHz]" / fn
        assert p.is_file()
        a = FLAC(p)
        assert a["TRACKTOTAL"] == ["03"]
        assert a["MUSICBRAINZ_ALBUMID"] == ["mb-cohesive-3"]

    # Step 2 progress must show ALL 3 tracks (3/3) sent to Discogs and MusicBrainz, NOT (2/2) leftovers!
    out = buf.getvalue()
    assert "[Step 2-3/5] Discogs 조회: [####################] 100.0% (3/3," in out
    assert "[Step 2-4/5] MusicBrainz 조회: [####################] 100.0% (3/3," in out


def test_korean_album_never_hits_itunes_jp_and_upgrades_english_itunes_kr_to_mb_hangul(tmp_path: Path) -> None:
    """Korean Hangul folder must NEVER query iTunes JP; if iTunes KR returns English artist/album,
    it must continue to MusicBrainz, reject JP editions, resolve Korean artist alias, and upgrade to Hangul.
    """
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(inbox / "성시경 - 여기 내 맘속에" / "01. 여기 내 맘속에.flac", {})
    _make_real_flac(inbox / "성시경 - 여기 내 맘속에" / "02. 안녕 나의 사랑.flac", {})

    seen_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        seen_urls.append(url)
        # MUST NEVER query iTunes JP storefront for a Korean Hangul folder!
        assert not ("itunes.apple.com" in url and "country=JP" in url), f"Unexpected JP query: {url}"

        # iTunes KR returns English artist & album (simulating iTunes Search API ignoring lang=ko_kr)
        if "itunes.apple.com/search" in url and "country=KR" in url and "entity=album" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 8801,
                        "artistName": "Sung Si-kyung",
                        "collectionName": "Here in My Heart",
                        "primaryGenreName": "K-Pop",
                        "trackCount": 2,
                        "releaseDate": "2008-06-12T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=8801" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 8801},
                    {"wrapperType": "track", "kind": "song", "trackName": "여기 내 맘속에", "artistName": "Sung Si-kyung", "trackNumber": 1, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                    {"wrapperType": "track", "kind": "song", "trackName": "안녕 나의 사랑", "artistName": "Sung Si-kyung", "trackNumber": 2, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                ],
            }
        if "api.discogs.com" in url:
            return {"results": []}
        # MusicBrainz returns BOTH a Japanese edition (higher raw score!) and the Korean original release
        if "musicbrainz.org/ws/2/release/?" in url:
            return {
                "releases": [
                    {
                        "id": "mb-jp-hijack",
                        "score": 100,
                        "title": "ここに、僕の心の中に",
                        "country": "JP",
                        "date": "2008-09-01",
                        "track-count": 2,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "ソン・シギョン", "artist": {"id": "art-ssk", "name": "Sung Si-kyung"}}],
                    },
                    {
                        "id": "mb-kr-orig",
                        "score": 95,
                        "title": "여기, 내 맘속에",
                        "country": "KR",
                        "date": "2008-06-12",
                        "track-count": 2,
                        "text-representation": {"script": "Kore"},
                        "artist-credit": [{"name": "Sung Si-kyung", "artist": {"id": "art-ssk", "name": "Sung Si-kyung"}}],
                    },
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-kr-orig" in url:
            return {
                "id": "mb-kr-orig",
                "title": "여기, 내 맘속에",
                "country": "KR",
                "date": "2008-06-12",
                "artist-credit": [{"name": "Sung Si-kyung", "artist": {"id": "art-ssk", "name": "Sung Si-kyung"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 2,
                        "tracks": [
                            {"position": 1, "title": "여기 내 맘속에", "recording": {"id": "r1", "title": "여기 내 맘속에"}},
                            {"position": 2, "title": "안녕 나의 사랑", "recording": {"id": "r2", "title": "안녕 나의 사랑"}},
                        ],
                    }
                ],
            }
        # Note: country is intentionally blank, only area.iso-3166-1-codes=['KR'] + both ko & ja aliases!
        if "musicbrainz.org/ws/2/artist/art-ssk" in url:
            return {
                "id": "art-ssk",
                "name": "Sung Si-kyung",
                "country": "",
                "area": {"name": "South Korea", "iso-3166-1-codes": ["KR"]},
                "aliases": [
                    {"name": "성시경", "locale": "ko", "primary": True},
                    {"name": "ソン・シギョン", "locale": "ja", "primary": True},
                ],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )
    assert not report.errors
    out1 = library / "성시경" / "[2008.06.12] 여기, 내 맘속에 [16Bit-44.1kHz]" / "01. 여기 내 맘속에.flac"
    out2 = library / "성시경" / "[2008.06.12] 여기, 내 맘속에 [16Bit-44.1kHz]" / "02. 안녕 나의 사랑.flac"
    assert out1.is_file()
    assert out2.is_file()
    a1 = FLAC(out1)
    assert a1["ALBUMARTIST"] == ["성시경"]
    assert a1["ARTIST"] == ["성시경"]
    assert a1["ALBUM"] == ["여기, 내 맘속에"]


def test_korean_existing_tags_without_albumartist_protected_from_english_and_japanese(tmp_path: Path) -> None:
    # Case A: Existing Hangul ARTIST & ALBUM (with NO ALBUMARTIST tag) vs English iTunes KR artist/album
    in_a = tmp_path / "in_a"
    out_a = tmp_path / "out_a"
    _make_real_flac(
        in_a / "김동률" / "01. 답장.flac",
        {"artist": "김동률", "album": "답장", "title": "답장", "tracknumber": "1"},
    )

    def fake_en_only(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "country=KR" in url and "entity=song" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackId": 91011,
                        "collectionId": 9101,
                        "trackName": "답장",
                        "artistName": "Kim Dong Ryul",
                        "collectionName": "Reply",
                        "primaryGenreName": "K-Pop",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2018-01-11T07:00:00Z",
                    }
                ],
            }
        return {}

    cfg_a = OrganizerConfig(mode="copy")
    cfg_a.lookup.providers = ["itunes"]
    rep_a = organize_library(
        in_a, out_a, cfg_a, lookup_client=MetadataLookupClient(cfg_a.lookup, http_get_json=fake_en_only)
    )
    assert not rep_a.errors
    fa = out_a / "김동률" / "[2018.01.11] 답장 [16Bit-44.1kHz]" / "01. 답장.flac"
    assert fa.is_file()
    tags_a = FLAC(fa)
    assert tags_a["ALBUMARTIST"] == ["김동률"]
    assert tags_a["ARTIST"] == ["김동률"]
    assert tags_a["ALBUM"] == ["답장"]

    # Case B: Existing Hangul tags vs Japanese-localized release -> MUST reject JP Kana overwrite!
    in_b = tmp_path / "in_b"
    out_b = tmp_path / "out_b"
    _make_real_flac(
        in_b / "김동률" / "01. 답장.flac",
        {"artist": "김동률", "album": "답장", "title": "답장", "tracknumber": "1", "date": "2018-01-11"},
    )

    def fake_jp_release(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "musicbrainz.org/ws/2/release/?" in url:
            return {
                "releases": [
                    {
                        "id": "mb-jp-only",
                        "score": 95,
                        "title": "返事 (Japanese Edition)",
                        "country": "JP",
                        "date": "2018-03-01",
                        "track-count": 1,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "キム・ドンリュル", "artist": {"id": "art-kdr", "name": "キム・ドンリュル"}}],
                    }
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-jp-only" in url:
            return {
                "id": "mb-jp-only",
                "title": "返事",
                "date": "2018-03-01",
                "artist-credit": [{"name": "キム・ドンリュル", "artist": {"id": "art-kdr", "name": "キム・ドンリュル"}}],
                "media": [{"position": 1, "track-count": 1, "tracks": [{"position": 1, "title": "답장", "recording": {"id": "r1", "title": "답장"}}]}],
            }
        return {}

    cfg_b = OrganizerConfig(mode="copy")
    cfg_b.lookup.providers = ["musicbrainz"]
    rep_b = organize_library(
        in_b, out_b, cfg_b, lookup_client=MetadataLookupClient(cfg_b.lookup, http_get_json=fake_jp_release)
    )
    assert not rep_b.errors
    fb = out_b / "김동률" / "[2018.01.11] 답장 [16Bit-44.1kHz]" / "01. 답장.flac"
    assert fb.is_file()
    tags_b = FLAC(fb)
    assert tags_b["ALBUMARTIST"] == ["김동률"]
    assert tags_b["ALBUM"] == ["답장"]


def test_english_named_kpop_album_prefers_kr_over_itunes_jp_katakana(tmp_path: Path) -> None:
    """An English-named K-Pop folder (no Hangul in hints) must NOT stop on iTunes JP Katakana
    when primaryGenreName is K-Pop — it must check KR and pick the clean Korean release.
    """
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(inbox / "IU - LILAC" / "01. LILAC.flac", {})
    _make_real_flac(inbox / "IU - LILAC" / "02. Flu.flac", {})

    def fake_itunes(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "country=JP" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 3001,
                        "artistName": "アイユー",
                        "collectionName": "LILAC",
                        "primaryGenreName": "K-Pop",
                        "trackCount": 2,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=3001" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 3001},
                    {"wrapperType": "track", "kind": "song", "trackName": "LILAC", "artistName": "アイユー", "trackNumber": 1, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                    {"wrapperType": "track", "kind": "song", "trackName": "Flu", "artistName": "アイユー", "trackNumber": 2, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                ],
            }
        if "itunes.apple.com/search" in url and "country=KR" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 3002,
                        "artistName": "아이유",
                        "collectionName": "LILAC",
                        "primaryGenreName": "K-Pop",
                        "trackCount": 2,
                        "releaseDate": "2021-03-25T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=3002" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 3002},
                    {"wrapperType": "track", "kind": "song", "trackName": "라일락", "artistName": "아이유", "trackNumber": 1, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                    {"wrapperType": "track", "kind": "song", "trackName": "Flu", "artistName": "아이유", "trackNumber": 2, "trackCount": 2, "discNumber": 1, "discCount": 1, "primaryGenreName": "K-Pop"},
                ],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.providers = ["itunes"]
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_itunes),
    )
    assert not report.errors
    p1 = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac"
    p2 = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "02. Flu.flac"
    assert p1.is_file()
    assert p2.is_file()
    assert FLAC(p1)["ALBUMARTIST"] == ["아이유"]


def test_wrong_artist_wrong_era_kanji_jp_rejected_and_existing_tags_kept(tmp_path: Path) -> None:
    """When online providers only return a DIFFERENT artist from a DIFFERENT era (including a pure-Kanji
    Japanese artist like 福山雅治 with no Katakana, or another Korean singer) sharing the same album title
    and track count, ALL mismatches MUST be rejected and existing clean Korean tags MUST be kept intact.
    """
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(
        inbox / "[1998.05.01] 이승철 - Memories" / "01. 기억.flac",
        {"artist": "이승철", "album": "Memories", "date": "1998-05-01", "tracknumber": "1", "title": "기억"},
    )
    _make_real_flac(
        inbox / "[1998.05.01] 이승철 - Memories" / "02. 사랑.flac",
        {"artist": "이승철", "album": "Memories", "date": "1998-05-01", "tracknumber": "2", "title": "사랑"},
    )

    def fake_wrong_artists(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        # iTunes KR album-only fallback returns a pure-Kanji Japanese artist (2021) + different Korean artist (2019)
        if "itunes.apple.com/search" in url and "entity=album" in url:
            if "%EC%9D%B4%EC%8A%B9%EC%B2%A0" in url:
                return {"resultCount": 0, "results": []}
            return {
                "resultCount": 2,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 5501,
                        "artistName": "福山雅治",
                        "collectionName": "Memories",
                        "trackCount": 2,
                        "releaseDate": "2021-07-01T07:00:00Z",
                    },
                    {
                        "wrapperType": "collection",
                        "collectionId": 5502,
                        "artistName": "김종국",
                        "collectionName": "Memories",
                        "trackCount": 2,
                        "releaseDate": "2019-03-10T07:00:00Z",
                    },
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=5501" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 5501},
                    {"wrapperType": "track", "kind": "song", "trackName": "記憶", "artistName": "福山雅治", "trackNumber": 1, "trackCount": 2, "discNumber": 1, "discCount": 1},
                    {"wrapperType": "track", "kind": "song", "trackName": "愛", "artistName": "福山雅治", "trackNumber": 2, "trackCount": 2, "discNumber": 1, "discCount": 1},
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=5502" in url:
            return {
                "resultCount": 3,
                "results": [
                    {"wrapperType": "collection", "collectionId": 5502},
                    {"wrapperType": "track", "kind": "song", "trackName": "다른노래1", "artistName": "김종국", "trackNumber": 1, "trackCount": 2, "discNumber": 1, "discCount": 1},
                    {"wrapperType": "track", "kind": "song", "trackName": "다른노래2", "artistName": "김종국", "trackNumber": 2, "trackCount": 2, "discNumber": 1, "discCount": 1},
                ],
            }
        # MusicBrainz release-only fallback returns a same-year (1998) pure-Kanji JP artist AND a same-year different KR artist!
        if "musicbrainz.org/ws/2/release/?" in url:
            if "artist" in url:
                return {"releases": []}
            return {
                "releases": [
                    {
                        "id": "mb-kanji-1998",
                        "score": 100,
                        "title": "Memories",
                        "country": "JP",
                        "date": "1998-05-01",
                        "track-count": 2,
                        "text-representation": {"script": "Jpan"},
                        "artist-credit": [{"name": "福山雅治", "artist": {"id": "art-fukuyama", "name": "福山雅治"}}],
                    },
                    {
                        "id": "mb-other-kr-1998",
                        "score": 100,
                        "title": "Memories",
                        "country": "KR",
                        "date": "1998-05-01",
                        "track-count": 2,
                        "text-representation": {"script": "Kore"},
                        "artist-credit": [{"name": "김종국", "artist": {"id": "art-kjk", "name": "김종국"}}],
                    },
                ]
            }
        if "musicbrainz.org/ws/2/release/mb-other-kr-1998" in url:
            return {
                "id": "mb-other-kr-1998",
                "title": "Memories",
                "country": "KR",
                "date": "1998-05-01",
                "artist-credit": [{"name": "김종국", "artist": {"id": "art-kjk", "name": "김종국"}}],
                "media": [
                    {
                        "position": 1,
                        "track-count": 2,
                        "tracks": [
                            {"position": 1, "title": "기억", "recording": {"id": "r1", "title": "기억"}},
                            {"position": 2, "title": "사랑", "recording": {"id": "r2", "title": "사랑"}},
                        ],
                    }
                ],
            }
        if "musicbrainz.org/ws/2/artist/art-kjk" in url:
            return {"id": "art-kjk", "name": "김종국", "country": "KR", "aliases": []}
        return {}

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_wrong_artists),
    )
    assert not report.errors
    assert all(rec.tag_source == "existing" for rec in report.tracks)
    p1 = library / "이승철" / "[1998.05.01] Memories [16Bit-44.1kHz]" / "01. 기억.flac"
    p2 = library / "이승철" / "[1998.05.01] Memories [16Bit-44.1kHz]" / "02. 사랑.flac"
    assert p1.is_file()
    assert p2.is_file()
    a1 = FLAC(p1)
    assert a1["ALBUMARTIST"] == ["이승철"]
    assert a1["ARTIST"] == ["이승철"]
    assert a1["ALBUM"] == ["Memories"]
    assert a1["DATE"] == ["1998-05-01"]


def test_folder_korean_date_artist_album_prioritized_over_english_tags(tmp_path: Path) -> None:
    """When folder name has Korean artist, album, and exact date ('성시경 - [2008.06.12] 여기 내 맘속에')
    while existing tags are in English, search MUST prioritize the Korean folder hints (never hitting iTunes JP)
    and match the Korean Hangul release.
    """
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(
        inbox / "성시경 - [2008.06.12] 여기 내 맘속에" / "01. 안녕 나의 사랑.flac",
        {
            "artist": "Sung Si-kyung",
            "album": "Here in My Heart",
            "date": "2008",
            "tracknumber": "1",
            "title": "Hello My Love",
        },
    )

    queried_urls: list[str] = []

    def fake_http(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        queried_urls.append(url)
        assert not ("itunes.apple.com" in url and "country=JP" in url), f"Unexpected JP query: {url}"
        if "itunes.apple.com/search" in url and "country=KR" in url and "entity=album" in url:
            # Must search using Korean folder artist '성시경' & album '여기 내 맘속에'!
            assert "%EC%84%B1%EC%8B%9C%EA%B2%BD" in url or "%EC%97%AC%EA%B8%B0" in url
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 6601,
                        "artistName": "성시경",
                        "collectionName": "여기, 내 맘속에",
                        "primaryGenreName": "K-Pop",
                        "trackCount": 1,
                        "releaseDate": "2008-06-12T07:00:00Z",
                    }
                ],
            }
        if "itunes.apple.com/lookup" in url and "id=6601" in url:
            return {
                "resultCount": 2,
                "results": [
                    {"wrapperType": "collection", "collectionId": 6601},
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackName": "안녕 나의 사랑",
                        "artistName": "성시경",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "primaryGenreName": "K-Pop",
                    },
                ],
            }
        return {}

    cfg = OrganizerConfig(mode="copy")
    report = organize_library(
        inbox,
        library,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_http),
    )
    assert not report.errors
    out = library / "성시경" / "[2008.06.12] 여기, 내 맘속에 [16Bit-44.1kHz]" / "01. 안녕 나의 사랑.flac"
    assert out.is_file()
    a = FLAC(out)
    assert a["ALBUMARTIST"] == ["성시경"]
    assert a["ARTIST"] == ["성시경"]
    assert a["ALBUM"] == ["여기, 내 맘속에"]
    assert a["TITLE"] == ["안녕 나의 사랑"]
    assert a["DATE"] == ["2008-06-12"]


def test_english_tags_in_korean_folder_upgraded_from_folder_and_filename(tmp_path: Path) -> None:
    """When Korean songs have English-only TAGs inside a Korean-named folder/filename and online lookup
    misses (or returns English-only iTunes KR), clean Hangul folder/filename info MUST be reflected in TAGs,
    while respecting Korean category buckets ('가요') and multi-artist ('Various Artist') OST compilations.
    """
    # 1) Single-artist Korean album inside Korean bucket folder '가요', online misses completely
    in1 = tmp_path / "in1"
    out1 = tmp_path / "out1"
    _make_real_flac(
        in1 / "가요" / "[2008.06.12] 성시경 - 여기, 내 맘속에" / "01. 안녕 나의 사랑.flac",
        {
            "artist": "Sung Si-kyung",
            "album": "Here in My Heart",
            "date": "2008",
            "tracknumber": "1",
            "title": "Hello My Love",
        },
    )

    cfg = OrganizerConfig(mode="copy")
    rep1 = organize_library(
        in1,
        out1,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=lambda u, h, t: {}),
    )
    assert not rep1.errors
    p1 = out1 / "성시경" / "[2008.06.12] 여기, 내 맘속에 [16Bit-44.1kHz]" / "01. 안녕 나의 사랑.flac"
    assert p1.is_file()
    a1 = FLAC(p1)
    assert a1["ALBUMARTIST"] == ["성시경"]
    assert a1["ARTIST"] == ["성시경"]
    assert a1["ALBUM"] == ["여기, 내 맘속에"]
    assert a1["TITLE"] == ["안녕 나의 사랑"]
    assert a1["DATE"] == ["2008-06-12"]

    # 2) Multi-artist Korean OST compilation: ALBUM & Hangul filename TITLE upgrade, Various Artist preserved!
    in2 = tmp_path / "in2"
    out2 = tmp_path / "out2"
    _make_real_flac(
        in2 / "[2017.01.25] 도깨비 OST" / "01. Stay With Me.flac",
        {
            "artist": "Chanyeol & Punch",
            "album": "Goblin OST",
            "date": "2017",
            "tracknumber": "1",
            "title": "Stay With Me",
        },
    )
    _make_real_flac(
        in2 / "[2017.01.25] 도깨비 OST" / "02. 첫눈처럼 너에게 가겠다.flac",
        {
            "artist": "Ailee",
            "album": "Goblin OST",
            "date": "2017",
            "tracknumber": "2",
            "title": "I Will Go to You Like the First Snow",
        },
    )
    rep2 = organize_library(
        in2,
        out2,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=lambda u, h, t: {}),
    )
    assert not rep2.errors
    ost1 = out2 / "Various Artist" / "[2017.01.25] 도깨비 OST [16Bit-44.1kHz]" / "01. Stay With Me.flac"
    ost2 = out2 / "Various Artist" / "[2017.01.25] 도깨비 OST [16Bit-44.1kHz]" / "02. 첫눈처럼 너에게 가겠다.flac"
    assert ost1.is_file()
    assert ost2.is_file()
    assert FLAC(ost1)["ALBUMARTIST"] == ["Various Artist"]
    assert FLAC(ost1)["ARTIST"] == ["Chanyeol & Punch"]
    assert FLAC(ost2)["ARTIST"] == ["Ailee"]
    assert FLAC(ost2)["ALBUM"] == ["도깨비 OST"]
    assert FLAC(ost2)["TITLE"] == ["첫눈처럼 너에게 가겠다"]

    # 3) Nested 'Artist / Artist - Album' with iTunes KR returning English artist/album only -> folder Hangul upgrades tags!
    in3 = tmp_path / "in3"
    out3 = tmp_path / "out3"
    _make_real_flac(
        in3 / "성시경" / "성시경 - 여기, 내 맘속에" / "01. 안녕 나의 사랑.flac",
        {
            "artist": "Sung Si-kyung",
            "album": "Here in My Heart",
            "date": "2008",
            "tracknumber": "1",
            "title": "Hello My Love",
        },
    )

    def fake_itunes_en_only(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        if "itunes.apple.com/search" in url and "country=KR" in url and "entity=song" in url:
            return {
                "resultCount": 1,
                "results": [
                    {
                        "wrapperType": "track",
                        "kind": "song",
                        "trackId": 7101,
                        "collectionId": 7100,
                        "trackName": "안녕 나의 사랑",
                        "artistName": "Sung Si-kyung",
                        "collectionName": "Here in My Heart",
                        "primaryGenreName": "K-Pop",
                        "trackNumber": 1,
                        "trackCount": 1,
                        "discNumber": 1,
                        "discCount": 1,
                        "releaseDate": "2008-06-12T07:00:00Z",
                    }
                ],
            }
        return {}

    rep3 = organize_library(
        in3,
        out3,
        cfg,
        lookup_client=MetadataLookupClient(cfg.lookup, http_get_json=fake_itunes_en_only),
    )
    assert not rep3.errors
    p3 = out3 / "성시경" / "[2008.06.12] 여기, 내 맘속에 [16Bit-44.1kHz]" / "01. 안녕 나의 사랑.flac"
    assert p3.is_file()
    a3 = FLAC(p3)
    assert a3["ALBUMARTIST"] == ["성시경"]
    assert a3["ARTIST"] == ["성시경"]
    assert a3["ALBUM"] == ["여기, 내 맘속에"]
    assert a3["TITLE"] == ["안녕 나의 사랑"]
    assert a3["DATE"] == ["2008-06-12"]


def test_strip_album_release_type_unit_and_e2e(tmp_path: Path) -> None:
    from flac_organizer.tags import strip_album_release_type

    # 1) Unit tests: strip dash & bracket/paren release types
    assert strip_album_release_type("Dynamite - Single") == "Dynamite"
    assert strip_album_release_type("LILAC - Album") == "LILAC"
    assert strip_album_release_type("Get Up - EP") == "Get Up"
    assert strip_album_release_type("Love Dive - Digital Single") == "Love Dive"
    assert strip_album_release_type("Palette - 4th Album") == "Palette"
    assert strip_album_release_type("Butter (Single)") == "Butter"
    assert strip_album_release_type("Ditto [EP]") == "Ditto"
    assert strip_album_release_type("좋은 날 - 싱글") == "좋은 날"
    assert strip_album_release_type("밤양갱 (디지털 싱글)") == "밤양갱"
    assert strip_album_release_type("여기, 내 맘속에 - 정규앨범") == "여기, 내 맘속에"

    # Safety: NEVER strip genuine album titles or empty the album name
    assert strip_album_release_type("The Album") == "The Album"
    assert strip_album_release_type("DSF64 Album") == "DSF64 Album"
    assert strip_album_release_type("Single") == "Single"
    assert strip_album_release_type("도깨비 OST") == "도깨비 OST"
    assert strip_album_release_type("Discovery - Deluxe Edition") == "Discovery - Deluxe Edition"

    # 2) Folder parsing: '좋은 날 - Single' must NOT split as artist='좋은 날', album='Single'
    h1 = extract_hints_from_path(
        tmp_path / "좋은 날 - Single" / "01. 좋은 날.flac",
        tmp_path,
        {},
    )
    assert h1.folder_artist is None
    assert h1.folder_album == "좋은 날"

    h2 = extract_hints_from_path(
        tmp_path / "아이유 - 좋은 날 - Single" / "01. 좋은 날.flac",
        tmp_path,
        {},
    )
    assert h2.folder_artist == "아이유"
    assert h2.folder_album == "좋은 날"

    # 3) E2E: tags & folder names with ' - Album' / ' - Single' / '(EP)' are cleaned in BOTH tags and target paths
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    _make_real_flac(
        inbox / "[2021.03.25] 아이유 - LILAC - Album" / "01. 라일락.flac",
        {
            "artist": "아이유",
            "album": "LILAC - Album",
            "date": "2021-03-25",
            "tracknumber": "1",
            "title": "라일락",
        },
    )
    _make_real_flac(
        inbox / "방탄소년단 - Dynamite - Single" / "01. Dynamite.flac",
        {
            "artist": "방탄소년단",
            "album": "Dynamite - Single",
            "date": "2020-08-21",
            "tracknumber": "1",
            "title": "Dynamite",
        },
    )
    _make_real_flac(
        inbox / "NewJeans - Get Up (EP)" / "01. Super Shy.flac",
        {
            "artist": "NewJeans",
            "album": "Get Up (EP)",
            "date": "2023-07-21",
            "tracknumber": "1",
            "title": "Super Shy",
        },
    )

    cfg = OrganizerConfig(mode="copy")
    cfg.lookup.enabled = False
    report = organize_library(inbox, library, cfg)
    assert not report.errors

    p_alb = library / "아이유" / "[2021.03.25] LILAC [16Bit-44.1kHz]" / "01. 라일락.flac"
    p_sng = library / "방탄소년단" / "[2020.08.21] Dynamite [16Bit-44.1kHz]" / "01. Dynamite.flac"
    p_ep = library / "NewJeans" / "[2023.07.21] Get Up [16Bit-44.1kHz]" / "01. Super Shy.flac"
    assert p_alb.is_file()
    assert p_sng.is_file()
    assert p_ep.is_file()
    assert FLAC(p_alb)["ALBUM"] == ["LILAC"]
    assert FLAC(p_sng)["ALBUM"] == ["Dynamite"]
    assert FLAC(p_ep)["ALBUM"] == ["Get Up"]








