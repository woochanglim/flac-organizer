"""Unified multi-format audio inspection, quality badge formatting, and tag read/write.

Supported formats:
- FLAC (.flac): [16Bit-44.1kHz], [24Bit-96kHz]
- ALAC (.m4a with ALAC codec): [16Bit-44.1kHz] [ALAC], [24Bit-96kHz] [ALAC]
- MP3 (.mp3): [320K], [192K]
- AAC (.m4a with AAC codec, .aac): [256K] [AAC], [320K] [AAC]
- OGG (.ogg, .oga): [320K] [OGG], [192K] [OGG]
- DSD (.dsf, .dff, SACD .iso): [DSD64], [DSD128], [DSD256], [DSD512]
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import shutil
import struct
import subprocess

from mutagen.aac import AAC
from mutagen.dsdiff import DSDIFF
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import (
    ID3,
    ID3NoHeaderError,
    TALB,
    TCMP,
    TCOM,
    TCON,
    TDOR,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TPUB,
    TRCK,
    TSRC,
    TXXX,
    USLT,
)
from mutagen.mp3 import MP3, MPEGInfo
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggvorbis import OggVorbis


SUPPORTED_AUDIO_EXTS = frozenset(
    {".flac", ".m4a", ".mp3", ".aac", ".ogg", ".oga", ".dsf", ".dff", ".iso"}
)
RSGAIN_SUPPORTED_EXTS = frozenset({".flac", ".m4a", ".mp3", ".ogg", ".oga"})
METAFLAC_SUPPORTED_EXTS = frozenset({".flac"})
DSD_EXTS = frozenset({".dsf", ".dff", ".iso"})

_STANDARD_LOSSY_KBPS = (320, 256, 224, 192, 160, 128, 112, 96, 80, 64, 48, 32)
_STANDARD_DSD_MULTS = (64, 128, 256, 512, 1024)


@dataclass(frozen=True)
class AudioSpec:
    """Technical audio stream properties used for album folder badges and capabilities."""

    codec: str  # "flac" | "alac" | "mp3" | "aac" | "ogg" | "dsd"
    ext: str  # lowercase extension including dot
    bits_per_sample: int | None = None
    sample_rate: int | None = None  # Hz
    bitrate: int | None = None  # bps
    is_disc_image: bool = False  # True for SACD .iso
    is_tag_writable: bool = True
    replaygain_supported: bool = True
    tag_read_error: str | None = None


def format_sample_rate_khz(sample_rate: int) -> str:
    """Format Hz to kHz without redundant trailing zero (44100 -> '44.1kHz', 96000 -> '96kHz')."""
    khz = sample_rate / 1000.0
    text = f"{khz:.1f}".rstrip("0").rstrip(".")
    return f"{text}kHz"


def format_bitrate_k(bitrate_bps: int) -> str:
    """Format bps to kbps badge string, snapping within ±4% of standard CBR bitrates."""
    kbps = bitrate_bps / 1000.0
    if kbps <= 0:
        return "0K"
    for std in _STANDARD_LOSSY_KBPS:
        if abs(kbps - std) / std <= 0.04:
            return f"{std}K"
    return f"{max(1, round(kbps))}K"


def format_dsd_label(sample_rate: int | None) -> str:
    """Format DSD sampling rate (2822400 -> 'DSD64', 5644800 -> 'DSD128', etc.)."""
    if sample_rate is None or sample_rate <= 0:
        return "DSD64"
    mult_44 = sample_rate / 44100.0
    for std in _STANDARD_DSD_MULTS:
        if abs(mult_44 - std) / std <= 0.12:
            return f"DSD{std}"
    return f"DSD{max(64, round(mult_44))}"


_CODEC_PRIORITY = {
    "dsd": 6,
    "flac": 5,
    "alac": 4,
    "ogg": 3,
    "aac": 2,
    "mp3": 1,
}


def format_track_quality_badge(spec: AudioSpec) -> str:
    """Build the quality/codec badge for a single audio track."""
    if spec.codec in ("flac", "alac"):
        bits = spec.bits_per_sample or 16
        sr = spec.sample_rate or 44100
        base = f"[{bits}Bit-{format_sample_rate_khz(sr)}]"
        return f"{base} [ALAC]" if spec.codec == "alac" else base

    if spec.codec in ("mp3", "aac", "ogg"):
        rate_badge = f"[{format_bitrate_k(spec.bitrate)}]" if (spec.bitrate and spec.bitrate > 0) else ""
        if spec.codec == "mp3":
            return rate_badge
        codec_badge = f"[{spec.codec.upper()}]"
        return f"{rate_badge} {codec_badge}".strip()

    if spec.codec == "dsd":
        return f"[{format_dsd_label(spec.sample_rate)}]"

    return ""


def _spec_tiebreak_key(spec: AudioSpec) -> tuple[int, int, int, int]:
    """Tie-break preference when two codec/quality groups have equal track counts."""
    return (
        _CODEC_PRIORITY.get(spec.codec, 0),
        spec.bits_per_sample or 0,
        spec.sample_rate or 0,
        spec.bitrate or 0,
    )


def format_album_quality_suffix(specs: list[AudioSpec]) -> str:
    """Build the album folder suffix badge(s) for a group of tracks.

    If tracks within the same album have mixed codecs or audio qualities, selects
    the majority (highest-proportion) codec/quality badge and appends '(v)'.

    Examples:
    - Homogeneous FLAC   : '[16Bit-44.1kHz]', '[24Bit-96kHz]'
    - Homogeneous ALAC   : '[16Bit-44.1kHz] [ALAC]', '[24Bit-96kHz] [ALAC]'
    - Homogeneous MP3    : '[320K]', '[192K]'
    - Homogeneous AAC    : '[256K] [AAC]'
    - Homogeneous OGG    : '[320K] [OGG]'
    - Homogeneous DSD    : '[DSD64]', '[DSD128]'
    - Mixed quality/codec: '[24Bit-96kHz] (v)', '[16Bit-44.1kHz] [ALAC] (v)', '[320K] (v)'
    """
    if not specs:
        return ""

    badge_counts: Counter[str] = Counter()
    badge_best_spec: dict[str, tuple[int, int, int, int]] = {}

    for spec in specs:
        badge = format_track_quality_badge(spec)
        if not badge:
            continue
        badge_counts[badge] += 1
        tk = _spec_tiebreak_key(spec)
        if badge not in badge_best_spec or tk > badge_best_spec[badge]:
            badge_best_spec[badge] = tk

    if not badge_counts:
        return ""

    dominant_badge = max(
        badge_counts.keys(),
        key=lambda b: (badge_counts[b], badge_best_spec[b]),
    )
    is_mixed = len(badge_counts) > 1
    return f"{dominant_badge} (v)" if is_mixed else dominant_badge


# --- SACD ISO binary inspection ---


def is_sacd_iso(path: Path) -> bool:
    """Return True only if the .iso file contains a valid Scarlet Book SACDMTOC signature."""
    return _detect_sacd_sector_layout(path) is not None


def _detect_sacd_sector_layout(path: Path) -> tuple[int, int] | None:
    """Return (sector_size, header_offset) for a valid SACD ISO, or None."""
    try:
        size = path.stat().st_size
    except OSError:
        return None

    for sector_size, header_offset in ((2048, 0), (2064, 12)):
        offset = 510 * sector_size + header_offset
        if size < offset + 8:
            continue
        try:
            with path.open("rb") as f:
                f.seek(offset)
                sig = f.read(8)
                if sig == b"SACDMTOC":
                    return sector_size, header_offset
        except OSError:
            return None
    return None


def _decode_sacd_text(raw: bytes, charset_code: int) -> str:
    # Scarlet Book character set codes: 1=ISO646/ASCII, 2=ISO8859-1, 3=RIS506/Shift-JIS, 4=KSC5601, 5=GB, 6=Big5, 7=ISO8859-1
    encoding_order = {
        3: ("cp932", "utf-8", "latin-1"),
        4: ("cp949", "utf-8", "latin-1"),
        5: ("gb18030", "utf-8", "latin-1"),
        6: ("big5", "utf-8", "latin-1"),
    }.get(charset_code, ("utf-8", "cp932", "latin-1"))
    stripped = raw.split(b"\x00", 1)[0].strip()
    if not stripped:
        return ""
    for enc in encoding_order:
        try:
            return stripped.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return stripped.decode("latin-1", errors="replace").strip()


def _read_sacd_iso(path: Path) -> tuple[AudioSpec, dict[str, list[str]]]:
    layout = _detect_sacd_sector_layout(path)
    if layout is None:
        raise ValueError(f"Not a valid SACD ISO (missing SACDMTOC signature): {path}")

    sector_size, header_offset = layout
    tags: dict[str, list[str]] = {}

    try:
        with path.open("rb") as f:
            # Read Master TOC sector (510)
            f.seek(510 * sector_size + header_offset)
            mtoc = f.read(2048)

            if len(mtoc) >= 120:
                album_set_size, album_seq = struct.unpack(">HH", mtoc[16:20])
                if album_seq > 0:
                    tags["DISCNUMBER"] = [str(album_seq)]
                if album_set_size > 0:
                    tags["DISCTOTAL"] = [str(album_set_size)]

                year, month, day = struct.unpack(">HBB", mtoc[96:100])
                if 1900 <= year <= 2100:
                    if 1 <= month <= 12 and 1 <= day <= 31:
                        tags["DATE"] = [f"{year:04d}-{month:02d}-{day:02d}"]
                    elif 1 <= month <= 12:
                        tags["DATE"] = [f"{year:04d}-{month:02d}"]
                    else:
                        tags["DATE"] = [f"{year:04d}"]

                # First text channel charset code is at mtoc[102]
                charset_code = mtoc[102] if len(mtoc) > 102 else 2

                # Read Master Text sector (511)
                f.seek(511 * sector_size + header_offset)
                mtext = f.read(2048)
                if len(mtext) >= 48 and mtext[:8] == b"SACDText":
                    # Pointers (uint16 BE from start of SACDText):
                    # 16: album_title, 18: album_artist, 20: album_publisher, 22: album_copyright
                    # 32: disc_title, 34: disc_artist
                    def _read_ptr(pos: int) -> str:
                        ptr = struct.unpack(">H", mtext[pos : pos + 2])[0]
                        if 48 <= ptr < len(mtext):
                            return _decode_sacd_text(mtext[ptr:], charset_code)
                        return ""

                    album_title = _read_ptr(16) or _read_ptr(32)
                    album_artist = _read_ptr(18) or _read_ptr(34)
                    if album_title:
                        tags["ALBUM"] = [album_title]
                    if album_artist:
                        tags["ALBUMARTIST"] = [album_artist]
                        tags["ARTIST"] = [album_artist]
    except OSError:
        pass

    spec = AudioSpec(
        codec="dsd",
        ext=".iso",
        bits_per_sample=1,
        sample_rate=2822400,  # Scarlet Book SACD standard = DSD64
        is_disc_image=True,
        is_tag_writable=False,
        replaygain_supported=False,
    )
    return spec, tags


# --- ID3v2 <-> Canonical tag mapping (MP3, DSF, DFF, raw AAC) ---


def _id3_to_canonical(id3: ID3 | None) -> dict[str, list[str]]:
    if id3 is None:
        return {}
    out: dict[str, list[str]] = {}

    def _add(key: str, values: list[str]) -> None:
        cleaned = [str(v) for v in values if str(v)]
        if cleaned:
            out.setdefault(key, []).extend(cleaned)

    frame_map = {
        "TIT2": "TITLE",
        "TPE1": "ARTIST",
        "TPE2": "ALBUMARTIST",
        "TALB": "ALBUM",
        "TDRC": "DATE",
        "TYER": "YEAR",
        "TDOR": "ORIGINALDATE",
        "TCON": "GENRE",
        "TCOM": "COMPOSER",
        "TPUB": "LABEL",
        "TSRC": "ISRC",
        "TCMP": "COMPILATION",
    }

    for frame_id, canon_key in frame_map.items():
        frames = id3.getall(frame_id)
        for fr in frames:
            _add(canon_key, [str(t) for t in getattr(fr, "text", [])])

    # TRCK / TPOS may hold "01/12"
    for fr in id3.getall("TRCK"):
        for val in getattr(fr, "text", []):
            s = str(val).strip()
            if "/" in s:
                num, tot = s.split("/", 1)
                if num.strip():
                    _add("TRACKNUMBER", [num.strip()])
                if tot.strip():
                    _add("TRACKTOTAL", [tot.strip()])
            elif s:
                _add("TRACKNUMBER", [s])

    for fr in id3.getall("TPOS"):
        for val in getattr(fr, "text", []):
            s = str(val).strip()
            if "/" in s:
                num, tot = s.split("/", 1)
                if num.strip():
                    _add("DISCNUMBER", [num.strip()])
                if tot.strip():
                    _add("DISCTOTAL", [tot.strip()])
            elif s:
                _add("DISCNUMBER", [s])

    for fr in id3.getall("USLT"):
        if getattr(fr, "text", ""):
            _add("LYRICS", [str(fr.text)])

    for fr in id3.getall("TXXX"):
        desc = str(getattr(fr, "desc", "") or "").strip().upper()
        if desc:
            _add(desc, [str(t) for t in getattr(fr, "text", [])])

    return out


def _apply_canonical_to_id3(id3: ID3, tags: dict[str, list[str]]) -> None:
    """Update ID3v2 frames from canonical tags while preserving APIC (cover art) and unknown frames."""
    simple_frames = {
        "TITLE": (TIT2, "TIT2"),
        "ARTIST": (TPE1, "TPE1"),
        "ALBUMARTIST": (TPE2, "TPE2"),
        "ALBUM": (TALB, "TALB"),
        "DATE": (TDRC, "TDRC"),
        "ORIGINALDATE": (TDOR, "TDOR"),
        "GENRE": (TCON, "TCON"),
        "COMPOSER": (TCOM, "TCOM"),
        "LABEL": (TPUB, "TPUB"),
        "ISRC": (TSRC, "TSRC"),
        "COMPILATION": (TCMP, "TCMP"),
    }

    for key, (cls, frame_id) in simple_frames.items():
        id3.delall(frame_id)
        if key == "DATE":
            id3.delall("TYER")
        vals = tags.get(key)
        if vals:
            id3.add(cls(encoding=3, text=list(vals)))

    # TRCK
    id3.delall("TRCK")
    tr_num = (tags.get("TRACKNUMBER") or [""])[0]
    tr_tot = (tags.get("TRACKTOTAL") or [""])[0]
    if tr_num:
        trck_val = f"{tr_num}/{tr_tot}" if tr_tot else tr_num
        id3.add(TRCK(encoding=3, text=[trck_val]))

    # TPOS
    id3.delall("TPOS")
    d_num = (tags.get("DISCNUMBER") or [""])[0]
    d_tot = (tags.get("DISCTOTAL") or [""])[0]
    if d_num:
        tpos_val = f"{d_num}/{d_tot}" if d_tot else d_num
        id3.add(TPOS(encoding=3, text=[tpos_val]))

    # LYRICS
    if "LYRICS" in tags:
        id3.delall("USLT")
        id3.add(USLT(encoding=3, lang="eng", desc="", text="\n".join(tags["LYRICS"])))

    # TXXX for ReplayGain, MusicBrainz, and custom text tags
    handled_keys = set(simple_frames.keys()) | {
        "TRACKNUMBER",
        "TRACKTOTAL",
        "DISCNUMBER",
        "DISCTOTAL",
        "YEAR",
        "LYRICS",
    }
    # Remove existing TXXX entries for keys we manage, then write current ones
    existing_txxx_descs = {
        str(getattr(fr, "desc", "") or "").strip().upper() for fr in id3.getall("TXXX")
    }
    txxx_keys = {k for k in tags.keys() if k not in handled_keys}
    for desc in existing_txxx_descs:
        if desc not in txxx_keys and desc not in handled_keys:
            id3.delall(f"TXXX:{desc}")
    for key in sorted(txxx_keys):
        id3.delall(f"TXXX:{key}")
        id3.delall(f"TXXX:{key.lower()}")
        id3.add(TXXX(encoding=3, desc=key, text=list(tags[key])))


# --- MP4 / M4A (ALAC & AAC) <-> Canonical tag mapping ---


def _mp4_to_canonical(mp4: MP4) -> dict[str, list[str]]:
    if mp4.tags is None:
        return {}
    out: dict[str, list[str]] = {}
    atom_map = {
        "\xa9nam": "TITLE",
        "\xa9ART": "ARTIST",
        "aART": "ALBUMARTIST",
        "\xa9alb": "ALBUM",
        "\xa9day": "DATE",
        "\xa9gen": "GENRE",
        "\xa9wrt": "COMPOSER",
        "\xa9lyr": "LYRICS",
    }
    for atom, key in atom_map.items():
        vals = mp4.tags.get(atom)
        if vals:
            out[key] = [str(v) for v in vals if str(v)]

    if mp4.tags.get("cpil"):
        out["COMPILATION"] = ["1"]

    trkn = mp4.tags.get("trkn")
    if trkn and isinstance(trkn[0], tuple):
        num, tot = trkn[0]
        if num:
            out["TRACKNUMBER"] = [str(num)]
        if tot:
            out["TRACKTOTAL"] = [str(tot)]

    disk = mp4.tags.get("disk")
    if disk and isinstance(disk[0], tuple):
        num, tot = disk[0]
        if num:
            out["DISCNUMBER"] = [str(num)]
        if tot:
            out["DISCTOTAL"] = [str(tot)]

    for atom_key, vals in mp4.tags.items():
        if atom_key.startswith("----:com.apple.iTunes:"):
            canon = atom_key.split(":", 2)[2].strip().upper()
            decoded = [
                v.decode("utf-8", errors="replace") if isinstance(v, (bytes, bytearray)) else str(v)
                for v in vals
            ]
            decoded = [s for s in decoded if s]
            if canon and decoded:
                out[canon] = decoded

    return out


def _apply_canonical_to_mp4(mp4: MP4, tags: dict[str, list[str]]) -> None:
    """Update MP4 atoms from canonical tags while preserving covr (embedded artwork)."""
    if mp4.tags is None:
        mp4.add_tags()

    atom_map = {
        "TITLE": "\xa9nam",
        "ARTIST": "\xa9ART",
        "ALBUMARTIST": "aART",
        "ALBUM": "\xa9alb",
        "DATE": "\xa9day",
        "GENRE": "\xa9gen",
        "COMPOSER": "\xa9wrt",
        "LYRICS": "\xa9lyr",
    }
    for key, atom in atom_map.items():
        vals = tags.get(key)
        if vals:
            mp4.tags[atom] = list(vals)
        elif atom in mp4.tags:
            del mp4.tags[atom]

    comp = (tags.get("COMPILATION") or [""])[0].lower()
    if comp in ("1", "true", "yes"):
        mp4.tags["cpil"] = True
    elif "cpil" in mp4.tags:
        del mp4.tags["cpil"]

    tr_num = int(tags["TRACKNUMBER"][0]) if tags.get("TRACKNUMBER") and tags["TRACKNUMBER"][0].isdigit() else 0
    tr_tot = int(tags["TRACKTOTAL"][0]) if tags.get("TRACKTOTAL") and tags["TRACKTOTAL"][0].isdigit() else 0
    if tr_num or tr_tot:
        mp4.tags["trkn"] = [(tr_num, tr_tot)]
    elif "trkn" in mp4.tags:
        del mp4.tags["trkn"]

    d_num = int(tags["DISCNUMBER"][0]) if tags.get("DISCNUMBER") and tags["DISCNUMBER"][0].isdigit() else 0
    d_tot = int(tags["DISCTOTAL"][0]) if tags.get("DISCTOTAL") and tags["DISCTOTAL"][0].isdigit() else 0
    if d_num or d_tot:
        mp4.tags["disk"] = [(d_num, d_tot)]
    elif "disk" in mp4.tags:
        del mp4.tags["disk"]

    handled = set(atom_map.keys()) | {
        "TRACKNUMBER",
        "TRACKTOTAL",
        "DISCNUMBER",
        "DISCTOTAL",
        "COMPILATION",
        "YEAR",
    }
    freeform_keys = {k for k in tags.keys() if k not in handled}
    for existing in list(mp4.tags.keys()):
        if existing.startswith("----:com.apple.iTunes:"):
            sub = existing.split(":", 2)[2].strip().upper()
            if sub not in freeform_keys:
                del mp4.tags[existing]
    for key in sorted(freeform_keys):
        atom_name = f"----:com.apple.iTunes:{key}"
        # Keep lowercase replaygain_* atoms if already written by rsgain to avoid duplicates
        lower_name = f"----:com.apple.iTunes:{key.lower()}"
        if lower_name in mp4.tags and lower_name != atom_name:
            del mp4.tags[lower_name]
        mp4.tags[atom_name] = [MP4FreeForm(v.encode("utf-8")) for v in tags[key]]


# --- Fallback stream-only readers when tag headers/blocks are unreadable ---


def _fallback_read_flac_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            header = f.read(42)
    except OSError:
        return None
    if len(header) < 42 or header[:4] != b"fLaC":
        return None
    block_type = header[4] & 0x7F
    block_len = int.from_bytes(header[5:8], "big")
    if block_type != 0 or block_len < 34:
        return None
    # STREAMINFO bytes 10..17 (offset 18..26 in file) pack:
    # 20-bit sample_rate | 3-bit (channels-1) | 5-bit (bps-1) | 36-bit total_samples
    packed = int.from_bytes(header[18:26], "big")
    sample_rate = (packed >> 44) & 0xFFFFF
    bits_per_sample = ((packed >> 36) & 0x1F) + 1
    if sample_rate <= 0 or bits_per_sample <= 0:
        return None
    return AudioSpec(
        codec="flac",
        ext=".flac",
        bits_per_sample=bits_per_sample,
        sample_rate=sample_rate,
        is_tag_writable=True,
        replaygain_supported=True,
        tag_read_error=err,
    )


def _find_mpeg_sync_offset(data: bytes) -> int | None:
    """Locate the first plausible MPEG Layer III sync frame offset in raw bytes."""
    n = len(data)
    for i in range(max(0, n - 4)):
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            # Verify non-reserved MPEG version (bits 4-3 != 01) and layer (bits 2-1 != 00)
            ver = (data[i + 1] >> 3) & 0x03
            layer = (data[i + 1] >> 1) & 0x03
            br_idx = (data[i + 2] >> 4) & 0x0F
            sr_idx = (data[i + 2] >> 2) & 0x03
            if ver != 1 and layer != 0 and br_idx not in (0, 15) and sr_idx != 3:
                return i
    return None


def _fallback_read_mp3_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(65536)
            if not head:
                return None
            offset = 0
            if head[:3] == b"ID3" and len(head) >= 10:
                size_bytes = head[6:10]
                if all(b < 0x80 for b in size_bytes):
                    id3_size = (
                        (size_bytes[0] << 21)
                        | (size_bytes[1] << 14)
                        | (size_bytes[2] << 7)
                        | size_bytes[3]
                    )
                    cand = 10 + id3_size
                    f.seek(0, 2)
                    if cand < f.tell():
                        offset = cand
            # Try mutagen MPEGInfo from declared audio offset, or scan for first sync frame
            for try_off in (offset, _find_mpeg_sync_offset(head)):
                if try_off is None:
                    continue
                try:
                    f.seek(try_off)
                    info = MPEGInfo(f, try_off)
                    return AudioSpec(
                        codec="mp3",
                        ext=".mp3",
                        sample_rate=getattr(info, "sample_rate", None),
                        bitrate=getattr(info, "bitrate", None),
                        is_tag_writable=True,
                        replaygain_supported=True,
                        tag_read_error=err,
                    )
                except Exception:
                    continue
            if head[:3] == b"ID3" or _find_mpeg_sync_offset(head) is not None:
                return AudioSpec(
                    codec="mp3",
                    ext=".mp3",
                    is_tag_writable=True,
                    replaygain_supported=True,
                    tag_read_error=err,
                )
    except OSError:
        return None
    return None


def _fallback_read_ogg_spec(path: Path, ext: str, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if len(head) < 32 or head[:4] != b"OggS":
        return None
    sample_rate: int | None = None
    bitrate: int | None = None
    idx = head.find(b"\x01vorbis")
    if idx != -1 and idx + 28 <= len(head):
        sample_rate = struct.unpack_from("<I", head, idx + 12)[0] or None
        br_nom = struct.unpack_from("<i", head, idx + 20)[0]
        if br_nom > 0:
            bitrate = br_nom
    return AudioSpec(
        codec="ogg",
        ext=ext,
        sample_rate=sample_rate,
        bitrate=bitrate,
        is_tag_writable=True,
        replaygain_supported=True,
        tag_read_error=err,
    )


def _fallback_read_m4a_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(131072)
    except OSError:
        return None
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None
    is_alac = b"alac" in head
    return AudioSpec(
        codec="alac" if is_alac else "aac",
        ext=".m4a",
        bits_per_sample=16 if is_alac else None,
        sample_rate=44100 if is_alac else None,
        is_tag_writable=True,
        replaygain_supported=True,
        tag_read_error=err,
    )


def _fallback_read_dsf_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(96)
    except OSError:
        return None
    if len(head) < 64 or head[:4] != b"DSD ":
        return None
    fmt_idx = head.find(b"fmt ")
    sample_rate: int | None = None
    if fmt_idx != -1 and fmt_idx + 32 <= len(head):
        sample_rate = struct.unpack_from("<I", head, fmt_idx + 28)[0] or None
    return AudioSpec(
        codec="dsd",
        ext=".dsf",
        bits_per_sample=1,
        sample_rate=sample_rate,
        is_tag_writable=True,
        replaygain_supported=False,
        tag_read_error=err,
    )


def _fallback_read_dff_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(256)
    except OSError:
        return None
    if len(head) < 32 or head[:4] != b"FRM8":
        return None
    fs_idx = head.find(b"FS  ")
    sample_rate: int | None = None
    if fs_idx != -1 and fs_idx + 16 <= len(head):
        sample_rate = struct.unpack_from(">I", head, fs_idx + 12)[0] or None
    return AudioSpec(
        codec="dsd",
        ext=".dff",
        bits_per_sample=1,
        sample_rate=sample_rate,
        is_tag_writable=True,
        replaygain_supported=False,
        tag_read_error=err,
    )


def _fallback_read_aac_spec(path: Path, err: str) -> AudioSpec | None:
    try:
        with path.open("rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if len(head) < 4:
        return None
    has_adts = any(
        head[i] == 0xFF and (head[i + 1] & 0xF6) == 0xF0 for i in range(len(head) - 2)
    )
    if not (head[:3] == b"ID3" or has_adts):
        return None
    return AudioSpec(
        codec="aac",
        ext=".aac",
        is_tag_writable=False,
        replaygain_supported=False,
        tag_read_error=err,
    )


def _strip_corrupt_mp3_id3_header(path: Path) -> bool:
    """Remove a corrupt leading ID3v2 header from an MP3 file so fresh ID3 tags can be written."""
    try:
        ID3.delete(path)
        return True
    except Exception:
        pass
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if raw[:3] != b"ID3" or len(raw) < 12:
        return False
    sync_off = _find_mpeg_sync_offset(raw[:65536])
    if sync_off is None or sync_off < 10:
        size_bytes = raw[6:10]
        if all(b < 0x80 for b in size_bytes):
            cand = 10 + (
                (size_bytes[0] << 21)
                | (size_bytes[1] << 14)
                | (size_bytes[2] << 7)
                | size_bytes[3]
            )
            if 10 < cand < len(raw):
                sync_off = cand
    if sync_off is None or sync_off >= len(raw):
        return False
    path.write_bytes(raw[sync_off:])
    return True


def _repair_corrupt_flac_vorbis_comment(path: Path) -> bool:
    """Neutralize a corrupt VORBIS_COMMENT metadata block (type 4 -> PADDING type 1) in pure Python.

    Converting the corrupt VORBIS_COMMENT block into a zeroed PADDING block preserves
    STREAMINFO, PICTURE (cover art), SEEKTABLE, and all audio frames byte-for-byte,
    allowing mutagen.flac.FLAC to open the file and write clean UTF-8 tags into the padding.
    """
    try:
        data = bytearray(path.read_bytes())
    except OSError:
        return False
    if len(data) < 42 or data[:4] != b"fLaC":
        return False

    pos = 4
    repaired = False
    while pos + 4 <= len(data):
        hdr = data[pos]
        is_last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(data[pos + 1 : pos + 4], "big")
        if pos + 4 + blen > len(data):
            break
        if btype == 4:  # VORBIS_COMMENT -> convert to PADDING (type 1)
            data[pos] = (0x80 if is_last else 0x00) | 1
            data[pos + 4 : pos + 4 + blen] = b"\x00" * blen
            repaired = True
        pos += 4 + blen
        if is_last:
            break

    if repaired:
        try:
            path.write_bytes(bytes(data))
            return True
        except OSError:
            return False

    exe = shutil.which("metaflac")
    if not exe:
        return False
    proc = subprocess.run(
        [exe, "--remove", "--block-type=VORBIS_COMMENT", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


# --- Public unified read/write API ---


def read_audio_info_and_tags(path: Path) -> tuple[AudioSpec, dict[str, list[str]]]:
    """Read technical AudioSpec and canonical uppercase tag dict for any supported audio file.

    If the audio stream is valid but the tag container is corrupted or unreadable, returns
    an AudioSpec with `tag_read_error` populated and an empty tag dict so callers can recover
    metadata from folder/filename online lookup instead of failing immediately.
    """
    ext = path.suffix.lower()

    if ext == ".flac":
        try:
            audio = FLAC(path)
            tags = {k.upper(): list(v) for k, v in (audio.tags.items() if audio.tags else [])}
            spec = AudioSpec(
                codec="flac",
                ext=ext,
                bits_per_sample=getattr(audio.info, "bits_per_sample", None),
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=True,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_flac_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext in (".ogg", ".oga"):
        try:
            audio = OggVorbis(path)
            tags = {k.upper(): list(v) for k, v in (audio.tags.items() if audio.tags else [])}
            spec = AudioSpec(
                codec="ogg",
                ext=ext,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=True,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_ogg_spec(path, ext, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".mp3":
        try:
            audio = MP3(path)
            tags = _id3_to_canonical(audio.tags)
            spec = AudioSpec(
                codec="mp3",
                ext=ext,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=True,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_mp3_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".m4a":
        try:
            audio = MP4(path)
            tags = _mp4_to_canonical(audio)
            codec_str = str(getattr(audio.info, "codec", "") or "").lower()
            is_alac = "alac" in codec_str
            spec = AudioSpec(
                codec="alac" if is_alac else "aac",
                ext=ext,
                bits_per_sample=getattr(audio.info, "bits_per_sample", None) if is_alac else None,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=True,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_m4a_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".aac":
        try:
            audio = AAC(path)
            tag_err: str | None = None
            try:
                id3 = ID3(path)
            except ID3NoHeaderError:
                id3 = None
            except Exception as id3_exc:
                id3 = None
                tag_err = str(id3_exc)
            tags = _id3_to_canonical(id3)
            spec = AudioSpec(
                codec="aac",
                ext=ext,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=False,
                replaygain_supported=False,
                tag_read_error=tag_err,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_aac_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".dsf":
        try:
            audio = DSF(path)
            tags = _id3_to_canonical(audio.tags)
            spec = AudioSpec(
                codec="dsd",
                ext=ext,
                bits_per_sample=1,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=False,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_dsf_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".dff":
        try:
            audio = DSDIFF(path)
            tags = _id3_to_canonical(audio.tags)
            spec = AudioSpec(
                codec="dsd",
                ext=ext,
                bits_per_sample=1,
                sample_rate=getattr(audio.info, "sample_rate", None),
                bitrate=getattr(audio.info, "bitrate", None),
                is_tag_writable=True,
                replaygain_supported=False,
            )
            return spec, tags
        except Exception as exc:
            fb = _fallback_read_dff_spec(path, str(exc))
            if fb is not None:
                return fb, {}
            raise

    if ext == ".iso":
        return _read_sacd_iso(path)

    raise ValueError(f"Unsupported audio format: {path}")


def write_audio_tags(path: Path, tags: dict[str, list[str]]) -> None:
    """Write normalized canonical tags to a supported writable audio file while preserving artwork."""
    ext = path.suffix.lower()

    if ext == ".flac":
        try:
            audio = FLAC(path)
        except Exception:
            if not _repair_corrupt_flac_vorbis_comment(path):
                raise
            audio = FLAC(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.clear()
        for key in sorted(tags.keys()):
            audio.tags[key] = list(tags[key])
        audio.save()
        return

    if ext in (".ogg", ".oga"):
        audio = OggVorbis(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.clear()
        for key in sorted(tags.keys()):
            audio.tags[key] = list(tags[key])
        audio.save()
        return

    if ext == ".mp3":
        try:
            audio = MP3(path)
        except Exception:
            if not _strip_corrupt_mp3_id3_header(path):
                raise
            audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        _apply_canonical_to_id3(audio.tags, tags)
        audio.save()
        return

    if ext == ".m4a":
        audio = MP4(path)
        _apply_canonical_to_mp4(audio, tags)
        audio.save()
        return

    if ext == ".dsf":
        audio = DSF(path)
        if audio.tags is None:
            audio.add_tags()
        _apply_canonical_to_id3(audio.tags, tags)
        audio.save()
        return

    if ext == ".dff":
        audio = DSDIFF(path)
        if audio.tags is None:
            audio.add_tags()
        _apply_canonical_to_id3(audio.tags, tags)
        audio.save()
        return

    # .iso and raw .aac are intentionally read-only
    return
