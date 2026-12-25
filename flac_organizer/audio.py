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
import struct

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
from mutagen.mp3 import MP3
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


# --- Public unified read/write API ---


def read_audio_info_and_tags(path: Path) -> tuple[AudioSpec, dict[str, list[str]]]:
    """Read technical AudioSpec and canonical uppercase tag dict for any supported audio file."""
    ext = path.suffix.lower()

    if ext == ".flac":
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

    if ext in (".ogg", ".oga"):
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

    if ext == ".mp3":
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

    if ext == ".m4a":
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

    if ext == ".aac":
        audio = AAC(path)
        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            id3 = None
        tags = _id3_to_canonical(id3)
        spec = AudioSpec(
            codec="aac",
            ext=ext,
            sample_rate=getattr(audio.info, "sample_rate", None),
            bitrate=getattr(audio.info, "bitrate", None),
            is_tag_writable=False,
            replaygain_supported=False,
        )
        return spec, tags

    if ext == ".dsf":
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

    if ext == ".dff":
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

    if ext == ".iso":
        return _read_sacd_iso(path)

    raise ValueError(f"Unsupported audio format: {path}")


def write_audio_tags(path: Path, tags: dict[str, list[str]]) -> None:
    """Write normalized canonical tags to a supported writable audio file while preserving artwork."""
    ext = path.suffix.lower()

    if ext == ".flac":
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
