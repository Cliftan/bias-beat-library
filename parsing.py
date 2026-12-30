"""Beatmap upload validation + metadata parsing.

Supported: .biasbeatset / .osz / .qp packages (zip), single charts
.biasbeat / .osu / .qua. Parsing is defensive: size caps, zip entry
limits, path-traversal and executable rejection.
"""
import io
import json
import os
import re
import zipfile
from collections import Counter

MAX_UPLOAD_BYTES = 25 * 1024 * 1024          # 25 MB stored file cap
MAX_ZIP_ENTRIES = 200
MAX_UNCOMPRESSED = 100 * 1024 * 1024         # 100 MB total extracted
PACKAGE_EXTS = {".biasbeatset", ".osz", ".qp"}
CHART_EXTS = {".biasbeat", ".osu", ".qua"}
ALLOWED_EXTS = PACKAGE_EXTS | CHART_EXTS
EXECUTABLE_EXTS = {".exe", ".dll", ".bat", ".cmd", ".sh", ".ps1", ".msi",
                   ".com", ".scr", ".js", ".vbs", ".jar", ".app", ".dmg"}
CONTENT_TYPES = {
    ".biasbeatset": "application/zip",
    ".osz": "application/zip",
    ".qp": "application/zip",
    ".biasbeat": "application/json",
    ".osu": "text/plain; charset=utf-8",
    ".qua": "text/yaml; charset=utf-8",
}
# Audio entries inside a package that can power the library's song
# preview player. Only these extensions are ever extracted/served.
AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
}
# Background/cover image entries inside a package. Only these
# extensions are ever extracted, and the bytes must match the magic
# for the claimed type (see process_cover_image).
IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_COVER_SOURCE_BYTES = 15 * 1024 * 1024   # largest image entry read
MAX_COVER_STORED_BYTES = 2 * 1024 * 1024    # stored cover cap
MAX_COVER_PIXELS = 40_000_000               # decompression-bomb guard
MAX_COVER_DIMENSION = 1600                  # stored cover max w/h


class UploadError(ValueError):
    pass


def _rating(notes):
    """STANDARDIZED difficulty formula, identical to the game's
    logic.js difficulty(). Keep in sync; fixture tests on both sides
    assert the same outputs.
        rating = 0.90*avgNPS + 0.20*peak10sNPS + 1.00*chordRatio
               + 0.30*holdRatio + 0.60*fastRatio + 1.50*jackRatio
    Span is first-to-last note on both sides. notes: list of
    (time_ms, end_ms_or_None, lane_or_None)."""
    if not notes:
        return 0.0
    notes = sorted(notes, key=lambda n: n[0])
    span = max(1000, notes[-1][0] - notes[0][0])
    nps = len(notes) / (span / 1000)
    peak = 0
    j = 0
    for i, n in enumerate(notes):
        while n[0] - notes[j][0] >= 10000:
            j += 1
        peak = max(peak, i - j + 1)
    peak_nps = peak / 10
    counts = Counter(n[0] for n in notes)
    chord_notes = sum(c - 1 for c in counts.values() if c > 1)
    holds = sum(1 for n in notes if len(n) > 1 and n[1])
    jacks = 0
    last_in_lane = {}
    for n in notes:
        lane = n[2] if len(n) > 2 else None
        if lane is None:
            continue
        if lane in last_in_lane and n[0] - last_in_lane[lane] < 200:
            jacks += 1
        last_in_lane[lane] = n[0]
    hit_times = sorted(counts)
    fast = sum(1 for a, b in zip(hit_times, hit_times[1:]) if b - a <= 160)
    rating = (nps * 0.90 + peak_nps * 0.20
              + (chord_notes / len(notes)) * 1.00
              + (holds / len(notes)) * 0.30
              + (fast / max(1, len(hit_times) - 1)) * 0.60
              + (jacks / len(notes)) * 1.50)
    return round(max(0.0, min(12.0, rating)), 2)


def _clean(text, limit=200):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _score_bounds(notes):
    """(max_score, hold_count) theoretical score ceiling for a chart.

    Mirrors the game's scoring (renderer/game.js): a non-Bad/Miss
    judgement scores round(weight * 1000 * (1 + min(combo, 500)/500))
    with combo incremented first; a completed hold adds +500 and
    combo+1; holding adds +30 per 120 ms tick. The all-Marvelous
    ceiling therefore bounds the combo at the i-th judgement by
    i + hold_count (every hold already completed — generous, never
    reachable in a real play, so a legit score can never exceed it):
        sum_i round(1000 * (1 + min(i + hold_count, 500) / 500))
        + 500 * hold_count
        + 30 * sum(floor((end - start) / 120) for each hold)
    notes: list of (time_ms, end_ms_or_None, lane_or_None). A note is
    a hold only when end > start (a .osu tap's extras parse to end 0).
    """
    holds = [(t, e) for t, e, *_ in notes
             if isinstance(t, (int, float)) and isinstance(e, (int, float))
             and e > t]
    hold_count = len(holds)
    judgement = sum(
        round(1000 * (1 + min(i + hold_count, 500) / 500))
        for i in range(1, len(notes) + 1))
    ticks = sum(int((e - t) // 120) for t, e in holds)
    return judgement + 500 * hold_count + 30 * ticks, hold_count


def fallback_max_score(note_count):
    """Generous score ceiling from note_count alone.

    Used only when a legacy listing's stored package cannot be parsed
    to backfill its real max_score: assumes every note is a hold of up
    to ~10 s (83 ticks), so the bound stays a sanity cap rather than
    rejecting legit scores on a chart we could not inspect.
    """
    n = max(0, int(note_count or 0))
    judgement = sum(
        round(1000 * (1 + min(i + n, 500) / 500)) for i in range(1, n + 1))
    return judgement + 500 * n + 30 * 83 * n


# ---------- single-chart parsers (return difficulty dict + meta) ----------

def parse_biasbeat(text):
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise UploadError("That .biasbeat file is not valid JSON.")
    chart = data.get("map") if isinstance(data, dict) else None
    if not isinstance(chart, dict):
        chart = data if isinstance(data, dict) else None
    if not chart or "notes" not in chart:
        raise UploadError("That .biasbeat file does not contain a chart.")
    notes = []
    for n in chart.get("notes") or []:
        if isinstance(n, dict) and isinstance(n.get("time"), (int, float)):
            notes.append((n["time"], n.get("endTime"), n.get("lane")))
    keys = chart.get("keys") if chart.get("keys") in (4, 7) else 4
    length = int((chart.get("durationMs") or (notes[-1][0] if notes else 0)) / 1000)
    max_score, hold_count = _score_bounds(notes)
    return {
        "title": _clean(chart.get("title")), "artist": _clean(chart.get("artist")),
        "mapper": _clean(chart.get("creator")), "genre": _clean(chart.get("genre"), 60),
        "tags": ", ".join(_clean(t, 40) for t in (chart.get("tags") or []) if t),
        "bpm": float(chart.get("bpm") or 0), "length_sec": length,
        "difficulty": {"name": _clean(chart.get("difficultyName"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(notes),
                       "note_count": len(notes), "max_score": max_score,
                       "hold_count": hold_count},
    }


def parse_osu(text):
    meta, section = {}, None
    notes, keys, bpm = [], 4, 0.0
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section in ("Metadata", "General", "Difficulty") and ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
        elif section == "TimingPoints" and line and not bpm:
            parts = line.split(",")
            try:
                beat_len = float(parts[0 + 1]) if len(parts) > 1 else 0
                uninherited = len(parts) < 7 or parts[6].strip() == "1"
                if beat_len > 0 and uninherited:
                    bpm = round(60000 / beat_len, 2)
            except ValueError:
                pass
        elif section == "HitObjects" and line:
            parts = line.split(",")
            if len(parts) >= 3:
                try:
                    t = int(float(parts[2]))
                except ValueError:
                    continue
                end = None
                if len(parts) >= 6 and ":" in parts[5]:  # mania hold: endTime:...
                    try:
                        end = int(float(parts[5].split(":")[0]))
                    except ValueError:
                        end = None
                try:
                    x = float(parts[0])
                except ValueError:
                    x = 0
                notes.append((t, end, x))
    try:
        keys = int(float(meta.get("CircleSize", 4)))
    except ValueError:
        keys = 4
    if keys not in (4, 7):
        keys = 7 if keys > 4 else 4
    notes = [(t, e, min(keys - 1, max(0, int(x * keys / 512))))
             for t, e, x in notes]
    length = int((notes[-1][0] if notes else 0) / 1000)
    max_score, hold_count = _score_bounds(notes)
    return {
        "title": _clean(meta.get("Title")), "artist": _clean(meta.get("Artist")),
        "mapper": _clean(meta.get("Creator")), "genre": "", "tags": _clean(meta.get("Tags"), 200),
        "bpm": bpm, "length_sec": length,
        "difficulty": {"name": _clean(meta.get("Version"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(notes),
                       "note_count": len(notes), "max_score": max_score,
                       "hold_count": hold_count},
    }


def parse_qua(text):
    meta, notes, bpm = {}, [], 0.0
    in_timing = in_objects = False
    pending_time = None
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not line.startswith((" ", "\t", "-")) and ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
            in_timing = k.strip() == "TimingPoints"
            in_objects = k.strip() == "HitObjects"
            continue
        if in_timing and stripped.lower().startswith("bpm:"):
            try:
                bpm = bpm or float(stripped.split(":", 1)[1])
            except ValueError:
                pass
        if in_objects:
            if stripped.startswith("- StartTime:") or stripped.startswith("StartTime:"):
                try:
                    pending_time = int(float(stripped.split(":", 1)[1]))
                    notes.append([pending_time, None, None])
                except ValueError:
                    pending_time = None
            elif stripped.startswith("Lane:") and notes:
                try:
                    notes[-1][2] = int(float(stripped.split(":", 1)[1])) - 1
                except ValueError:
                    pass
            elif stripped.startswith("EndTime:") and notes:
                try:
                    notes[-1][1] = int(float(stripped.split(":", 1)[1]))
                except ValueError:
                    pass
    mode = meta.get("Mode", "")
    keys = 7 if "7" in mode else 4
    note_tuples = [(t, e, lane) for t, e, lane in notes]
    length = int((note_tuples[-1][0] if note_tuples else 0) / 1000)
    max_score, hold_count = _score_bounds(note_tuples)
    return {
        "title": _clean(meta.get("Title")), "artist": _clean(meta.get("Artist")),
        "mapper": _clean(meta.get("Creator")), "genre": "", "tags": _clean(meta.get("Tags"), 200),
        "bpm": bpm, "length_sec": length,
        "difficulty": {"name": _clean(meta.get("DifficultyName"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(note_tuples),
                       "note_count": len(note_tuples), "max_score": max_score,
                       "hold_count": hold_count},
    }


CHART_PARSERS = {".biasbeat": parse_biasbeat, ".osu": parse_osu, ".qua": parse_qua}


def _is_traversal(name):
    parts = name.replace("\\", "/").split("/")
    return name.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]


def _audio_entry_info(info):
    ext = os.path.splitext(info.filename)[1].lower()
    return {"name": info.filename, "mime": AUDIO_TYPES[ext],
            "size": info.file_size}


def _manifest_field_name(zf, infos, field):
    """Filename declared for `field` in a .biasbeatset manifest."""
    for info in infos:
        if os.path.basename(info.filename).lower() != "manifest.json":
            continue
        if _is_traversal(info.filename) or info.file_size > 1024 * 1024:
            continue
        try:
            manifest = json.loads(zf.read(info).decode("utf-8", errors="replace"))
        except Exception:
            return None
        value = manifest.get(field) if isinstance(manifest, dict) else None
        if isinstance(value, dict):
            value = value.get("file") or value.get("filename") or value.get("name")
        return value if isinstance(value, str) and value else None
    return None


def _manifest_audio_name(zf, infos):
    return _manifest_field_name(zf, infos, "audio")


def find_package_audio(data):
    """Locate the preview audio entry inside a package zip.

    Returns {"name", "mime", "size"} or None. Prefers the audio file
    declared in manifest.json; otherwise the largest audio entry (the
    song, not a hitsound). Unsafe paths are never selected. Never
    raises — a package we cannot inspect simply has no preview.
    """
    if not data or data[:2] != b"PK":
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except Exception:
        return None
    if len(infos) > MAX_ZIP_ENTRIES:
        return None
    candidates = []
    for info in infos:
        name = info.filename
        if name.endswith("/") or _is_traversal(name):
            continue
        if os.path.splitext(name)[1].lower() in AUDIO_TYPES and info.file_size > 0:
            candidates.append(info)
    if not candidates:
        return None
    declared = _manifest_audio_name(zf, infos)
    if declared:
        for info in candidates:
            if info.filename == declared or \
                    os.path.basename(info.filename) == os.path.basename(declared):
                return _audio_entry_info(info)
    return _audio_entry_info(max(candidates, key=lambda i: i.file_size))


def extract_package_audio(data, entry_name):
    """Extract exactly the named audio entry from a package, or None.

    Only the stored audio entry is ever served — arbitrary zip entries
    are not reachable through this function.
    """
    if not data or not entry_name or _is_traversal(entry_name):
        return None
    if os.path.splitext(entry_name)[1].lower() not in AUDIO_TYPES:
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        info = zf.getinfo(entry_name)
    except Exception:
        return None
    if info.file_size > MAX_UNCOMPRESSED:
        return None
    try:
        return zf.read(info)
    except Exception:
        return None


def _image_entry_info(info):
    ext = os.path.splitext(info.filename)[1].lower()
    return {"name": info.filename, "mime": IMAGE_TYPES[ext],
            "size": info.file_size}


def _chart_background_names(zf, infos):
    """Background filenames declared inside charts (.osu Events,
    .qua BackgroundFile, .biasbeat background field)."""
    names = []
    for info in infos:
        ext = os.path.splitext(info.filename)[1].lower()
        if ext not in CHART_EXTS or _is_traversal(info.filename) \
                or info.file_size > 5 * 1024 * 1024:
            continue
        try:
            text = zf.read(info).decode("utf-8", errors="replace")
        except Exception:
            continue
        if ext == ".osu":
            # [Events] background line: 0,0,"bg.jpg",0,0
            for line in text.splitlines():
                m = re.match(r'\s*0\s*,\s*0\s*,\s*"([^"]+)"', line)
                if m:
                    names.append(m.group(1))
                    break
        elif ext == ".qua":
            m = re.search(r"(?mi)^BackgroundFile:\s*(.+)$", text)
            if m:
                names.append(m.group(1).strip().strip("'\""))
        else:  # .biasbeat JSON
            try:
                data = json.loads(text)
            except Exception:
                continue
            chart = data.get("map") if isinstance(data, dict) else None
            if not isinstance(chart, dict):
                chart = data if isinstance(data, dict) else {}
            for key in ("background", "backgroundFile", "cover"):
                value = chart.get(key)
                if isinstance(value, dict):
                    value = value.get("file") or value.get("name")
                if isinstance(value, str) and value:
                    names.append(value)
                    break
    return names


def find_package_cover(data):
    """Locate the background/cover image entry inside a package zip.

    Returns {"name", "mime", "size"} or None. Preference order: the
    background declared in manifest.json, then one declared inside a
    chart, then an entry actually named background/cover/bg, then the
    largest image entry (the backdrop, not a skin element). Unsafe
    paths and oversized entries are never selected. Never raises.
    """
    if not data or data[:2] != b"PK":
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except Exception:
        return None
    if len(infos) > MAX_ZIP_ENTRIES:
        return None
    candidates = []
    for info in infos:
        name = info.filename
        if name.endswith("/") or _is_traversal(name):
            continue
        if os.path.splitext(name)[1].lower() in IMAGE_TYPES \
                and 0 < info.file_size <= MAX_COVER_SOURCE_BYTES:
            candidates.append(info)
    if not candidates:
        return None

    def match(declared):
        if not declared or _is_traversal(declared):
            return None
        base = os.path.basename(declared.replace("\\", "/")).lower()
        for info in candidates:
            if info.filename == declared or \
                    os.path.basename(info.filename).lower() == base:
                return _image_entry_info(info)
        return None

    hit = match(_manifest_field_name(zf, infos, "background"))
    if hit:
        return hit
    for declared in _chart_background_names(zf, infos):
        hit = match(declared)
        if hit:
            return hit
    named = [i for i in candidates
             if os.path.splitext(os.path.basename(i.filename))[0].lower()
             in ("background", "cover", "bg", "backdrop")]
    if named:
        return _image_entry_info(max(named, key=lambda i: i.file_size))
    return _image_entry_info(max(candidates, key=lambda i: i.file_size))


def _image_magic_mime(raw):
    """Mime from magic bytes, or None if not a supported image."""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def process_cover_image(raw, claimed_mime=None):
    """Validate + normalize cover bytes for storage.

    Returns {"blob", "mime", "size"} or None. Magic bytes must be a
    supported image (a renamed executable/zip never passes). With
    Pillow available the image is fully decoded (pixel cap against
    decompression bombs), EXIF-rotated, downscaled to at most
    MAX_COVER_DIMENSION px and re-encoded as JPEG — which also
    strips metadata and any appended payload. Without Pillow the
    original is stored only if already within the size cap.
    """
    if not raw or len(raw) > MAX_COVER_SOURCE_BYTES:
        return None
    mime = _image_magic_mime(raw)
    if mime is None:
        return None
    try:
        from PIL import Image, ImageOps
    except Exception:
        if len(raw) > MAX_COVER_STORED_BYTES:
            return None
        return {"blob": bytes(raw), "mime": mime, "size": len(raw)}
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.width * img.height > MAX_COVER_PIXELS:
                return None
            img = ImageOps.exif_transpose(img)
            img.load()
            if img.mode not in ("RGB", "L"):
                background = Image.new("RGB", img.size, (13, 10, 26))
                if img.mode in ("RGBA", "LA", "PA") or \
                        (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    background.paste(rgba, mask=rgba.split()[3])
                    img = background
                else:
                    img = img.convert("RGB")
            img.thumbnail((MAX_COVER_DIMENSION, MAX_COVER_DIMENSION),
                          Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, "JPEG", quality=82, optimize=True)
            blob = out.getvalue()
    except Exception:
        return None
    if not blob or len(blob) > MAX_COVER_STORED_BYTES:
        return None
    return {"blob": blob, "mime": "image/jpeg", "size": len(blob)}


def build_package_cover(data):
    """Stored-cover dict {"blob","mime","size","name"} for a package,
    or None when it has no usable background image. Never raises."""
    info = find_package_cover(data)
    if not info:
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        entry = zf.getinfo(info["name"])
        if entry.file_size > MAX_COVER_SOURCE_BYTES:
            return None
        raw = zf.read(entry)
    except Exception:
        return None
    cover = process_cover_image(raw, info["mime"])
    if cover:
        cover["name"] = info["name"]
    return cover


def _mp3_frame_sync(data, pos):
    """Next plausible MPEG audio frame header at/after pos, or None."""
    limit = min(len(data) - 4, pos + 256 * 1024)
    i = max(0, pos)
    while i <= limit:
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            version = (data[i + 1] >> 3) & 0x03
            layer = (data[i + 1] >> 1) & 0x03
            bitrate = (data[i + 2] >> 4) & 0x0F
            rate = (data[i + 2] >> 2) & 0x03
            if version != 1 and layer != 0 and bitrate not in (0, 15) \
                    and rate != 3:
                return i
        i += 1
    return None


def make_preview_clip(audio, mime, duration_sec):
    """Cut a ~30s preview clip starting ~25% into an MP3.

    Serving a pre-cut clip means the player never has to seek into a
    multi-MB stream (each range request used to re-fetch the whole
    package blob from the DB and re-extract the audio, so previews
    took seconds to start — long enough that a second click paused
    the pending load and nothing ever played). MP3 frames are
    self-synchronizing, so a byte slice aligned to a frame header
    plays standalone in browsers. Returns None for non-MP3 audio or
    short tracks, where the full file is served instead.
    """
    if not audio or mime != "audio/mpeg":
        return None
    try:
        duration = float(duration_sec or 0)
    except (TypeError, ValueError):
        return None
    if duration <= 35 or len(audio) < 64 * 1024:
        return None
    start = _mp3_frame_sync(audio, int(len(audio) * 0.25))
    if start is None:
        return None
    end_pos = start + int(len(audio) * 30.0 / duration)
    if end_pos >= len(audio):
        return bytes(audio[start:])
    end = _mp3_frame_sync(audio, end_pos)
    clip = bytes(audio[start:end]) if end else bytes(audio[start:end_pos])
    return clip if len(clip) >= 32 * 1024 else None


def _parse_package(data, ext):
    if data[:2] != b"PK":
        raise UploadError("That package is not a valid zip file.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UploadError("That package is not a valid zip file.")
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise UploadError("That package has too many files in it.")
    if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
        raise UploadError("That package expands to something too large.")
    charts = []
    for info in infos:
        name = info.filename
        if name.endswith("/"):
            continue
        if _is_traversal(name):
            raise UploadError("That package contains an unsafe file path.")
        entry_ext = os.path.splitext(name)[1].lower()
        if entry_ext in EXECUTABLE_EXTS:
            raise UploadError("That package contains an executable file, which is not allowed.")
        if entry_ext in CHART_EXTS:
            try:
                text = zf.read(info).decode("utf-8", errors="replace")
            except Exception:
                raise UploadError("Could not read a chart inside that package.")
            charts.append(CHART_PARSERS[entry_ext](text))
    if not charts:
        raise UploadError("No beatmap charts found inside that package.")
    return charts


def parse_upload(filename, data):
    """Validate an uploaded file and extract catalog metadata.

    Returns dict: title, artist, mapper, genre, tags, bpm, length_sec,
    difficulties [ {name, keys, star_rating, note_count, max_score,
    hold_count} ], ext, and
    audio ({"name", "mime", "size"} for packages containing a song
    file, else None — single charts never carry audio), and cover
    (same shape, for the package background image).
    Raises UploadError with a user-facing message.
    """
    if not data:
        raise UploadError("That file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise UploadError("File is too large (25 MB max).")
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in ALLOWED_EXTS:
        raise UploadError("Unsupported file type. Upload a .biasbeatset, .biasbeat, "
                          ".osz, .qp, .osu or .qua file.")
    if ext in PACKAGE_EXTS:
        charts = _parse_package(data, ext)
    else:
        charts = [CHART_PARSERS[ext](data.decode("utf-8", errors="replace"))]
    first = charts[0]
    if not first["title"]:
        first["title"] = _clean(os.path.splitext(os.path.basename(filename))[0]) or "Untitled"
    return {
        "title": first["title"], "artist": first["artist"], "mapper": first["mapper"],
        "genre": first["genre"], "tags": first["tags"],
        "bpm": max((c["bpm"] for c in charts), default=0),
        "length_sec": max((c["length_sec"] for c in charts), default=0),
        "difficulties": [c["difficulty"] for c in charts],
        "ext": ext,
        "audio": find_package_audio(data) if ext in PACKAGE_EXTS else None,
        "cover": find_package_cover(data) if ext in PACKAGE_EXTS else None,
    }


def build_biasbeatset(chart_files, title, artist):
    """chart_files: [(filename, bytes)] -> .biasbeatset zip bytes (game format)."""
    buf = io.BytesIO()
    names = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in chart_files:
            safe = os.path.basename(name)
            zf.writestr(safe, content)
            names.append(safe)
        manifest = {"format": "biasbeat-set", "version": 1, "exportedBy": "Bias Beat Library",
                    "title": title, "artist": artist, "charts": names,
                    "audio": None, "background": None}
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    return buf.getvalue()
