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


class UploadError(ValueError):
    pass


def _rating(notes):
    """Same estimate the game uses: notes/sec weighted by chords/holds.
    notes: list of (time_ms, end_ms_or_None)."""
    if not notes:
        return 0.0
    notes = sorted(notes, key=lambda n: n[0])
    span = max(1000, notes[-1][0] - notes[0][0])
    nps = len(notes) / (span / 1000)
    counts = Counter(t for t, _ in notes)
    chord_notes = sum(c - 1 for c in counts.values() if c > 1)
    holds = sum(1 for _, e in notes if e)
    rating = nps * 1.15 + (chord_notes / len(notes)) * 2.2 + (holds / len(notes)) * 0.8
    return round(max(0.0, min(12.0, rating)), 2)


def _clean(text, limit=200):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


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
            notes.append((n["time"], n.get("endTime")))
    keys = chart.get("keys") if chart.get("keys") in (4, 7) else 4
    length = int((chart.get("durationMs") or (notes[-1][0] if notes else 0)) / 1000)
    return {
        "title": _clean(chart.get("title")), "artist": _clean(chart.get("artist")),
        "mapper": _clean(chart.get("creator")), "genre": _clean(chart.get("genre"), 60),
        "tags": ", ".join(_clean(t, 40) for t in (chart.get("tags") or []) if t),
        "bpm": float(chart.get("bpm") or 0), "length_sec": length,
        "difficulty": {"name": _clean(chart.get("difficultyName"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(notes),
                       "note_count": len(notes)},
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
                notes.append((t, end))
    try:
        keys = int(float(meta.get("CircleSize", 4)))
    except ValueError:
        keys = 4
    if keys not in (4, 7):
        keys = 7 if keys > 4 else 4
    length = int((notes[-1][0] if notes else 0) / 1000)
    return {
        "title": _clean(meta.get("Title")), "artist": _clean(meta.get("Artist")),
        "mapper": _clean(meta.get("Creator")), "genre": "", "tags": _clean(meta.get("Tags"), 200),
        "bpm": bpm, "length_sec": length,
        "difficulty": {"name": _clean(meta.get("Version"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(notes),
                       "note_count": len(notes)},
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
                    notes.append([pending_time, None])
                except ValueError:
                    pending_time = None
            elif stripped.startswith("EndTime:") and notes:
                try:
                    notes[-1][1] = int(float(stripped.split(":", 1)[1]))
                except ValueError:
                    pass
    mode = meta.get("Mode", "")
    keys = 7 if "7" in mode else 4
    note_tuples = [(t, e) for t, e in notes]
    length = int((note_tuples[-1][0] if note_tuples else 0) / 1000)
    return {
        "title": _clean(meta.get("Title")), "artist": _clean(meta.get("Artist")),
        "mapper": _clean(meta.get("Creator")), "genre": "", "tags": _clean(meta.get("Tags"), 200),
        "bpm": bpm, "length_sec": length,
        "difficulty": {"name": _clean(meta.get("DifficultyName"), 60) or "Normal",
                       "keys": keys, "star_rating": _rating(note_tuples),
                       "note_count": len(note_tuples)},
    }


CHART_PARSERS = {".biasbeat": parse_biasbeat, ".osu": parse_osu, ".qua": parse_qua}


def _is_traversal(name):
    parts = name.replace("\\", "/").split("/")
    return name.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]


def _audio_entry_info(info):
    ext = os.path.splitext(info.filename)[1].lower()
    return {"name": info.filename, "mime": AUDIO_TYPES[ext],
            "size": info.file_size}


def _manifest_audio_name(zf, infos):
    """Audio filename declared by a .biasbeatset manifest.json, if any."""
    for info in infos:
        if os.path.basename(info.filename).lower() != "manifest.json":
            continue
        if _is_traversal(info.filename) or info.file_size > 1024 * 1024:
            continue
        try:
            manifest = json.loads(zf.read(info).decode("utf-8", errors="replace"))
        except Exception:
            return None
        audio = manifest.get("audio") if isinstance(manifest, dict) else None
        if isinstance(audio, dict):
            audio = audio.get("file") or audio.get("filename") or audio.get("name")
        return audio if isinstance(audio, str) and audio else None
    return None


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
    difficulties [ {name, keys, star_rating, note_count} ], ext, and
    audio ({"name", "mime", "size"} for packages containing a song
    file, else None — single charts never carry audio).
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
