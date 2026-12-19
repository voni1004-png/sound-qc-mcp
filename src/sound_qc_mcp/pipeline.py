"""v0.2.0 pipeline: silence trimming, lossless video remux and folder batch gate.

Kept separate from the v0.1 analysis/normalization engine so the proven loudness logic is unchanged.
All FFmpeg calls go through engine's guarded subprocess (argument lists, -nostdin, protocol whitelist).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

import numpy as np

from . import engine

AUDIO_EXTS = engine.AUDIO_EXTS
VIDEO_EXTS = engine.VIDEO_EXTS
SUPPORTED_EXTS = AUDIO_EXTS | VIDEO_EXTS

# silence trimming safety parameters
LEAD_PAD_SEC = 0.15        # kept before the first sound
TRAIL_PAD_SEC = 0.25       # kept after the last sound
INTERNAL_KEEP_SEC = 0.35   # over-long internal gaps are shortened to this (never removed completely)
FADE_SEC = 0.015           # fade at every edited edge (anti-click)
MIN_REMAIN_SEC = 0.5

# batch limits
BATCH_DEFAULT_MAX_FILES = 50
BATCH_HARD_MAX_FILES = 200
BATCH_MAX_SCAN_ENTRIES = 20000
BATCH_MAX_DEPTH = 8
OUTPUT_DIR_NAMES = {"sound_qc_output"}


class PipelineError(Exception):
    """Processing problem with a stable error code for agents."""

    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _run(cmd: list[str], timeout: int = 1800):
    return engine._run(cmd, timeout=timeout)


def is_video_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


# --------------------------------------------------------------------------- probing helpers
def _probe_json(path: str) -> dict:
    p = _run([engine.FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path])
    if p.returncode != 0:
        raise engine.MediaError("cannot read media file")
    try:
        return json.loads(p.stdout or "{}")
    except ValueError:
        raise engine.MediaError("cannot read media file")


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def media_streams(path: str) -> dict:
    info = _probe_json(path)
    streams = info.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")]
    pics = [s for s in streams if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic")]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    v = vids[0] if vids else {}
    a = auds[0] if auds else {}
    return {
        "video_streams": len(vids),
        "attached_pics": len(pics),
        "attached_pic_indexes": [s.get("index") for s in pics],
        "video_codecs": [s.get("codec_name") for s in vids],
        "video_start": _f(v.get("start_time")),
        "audio_start": _f(a.get("start_time")),
        "audio_streams": len(auds),
        "subtitle_streams": len(subs),
        "video_codec": v.get("codec_name"),
        "width": v.get("width"),
        "height": v.get("height"),
        "pix_fmt": v.get("pix_fmt"),
        "video_duration": _f(v.get("duration")) or None,
        "audio_duration": _f(a.get("duration")) or None,
        "audio_codec": a.get("codec_name"),
        "audio_tracks": [{"codec": s.get("codec_name"), "channels": s.get("channels")} for s in auds],
        "duration": _f((info.get("format") or {}).get("duration")),
    }


def _md5_of(cmd: list[str]) -> str | None:
    p = _run(cmd)
    if p.returncode != 0:
        return None
    m = re.search(r"MD5=([0-9a-f]+)", p.stdout or "")
    return m.group(1) if m else None


def video_packet_md5(path: str) -> str | None:
    """MD5 over all video stream packets (stream copy) - identical means the video was not re-encoded."""
    return _md5_of([engine.FFMPEG, "-v", "error", "-i", path, "-map", "0:V", "-c", "copy", "-f", "md5", "-"])


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- silence trimming
def max_duration_sec() -> float:
    try:
        v = float(os.environ.get("SOUND_QC_MAX_DURATION_SEC", "") or 7200.0)
        return v if math.isfinite(v) and v > 0 else 7200.0
    except ValueError:
        return 7200.0


def check_duration_limit(path: str) -> None:
    """Refuse very long inputs before decoding them fully into memory (decompression-bomb guard)."""
    d = media_streams(path)["duration"]
    lim = max_duration_sec()
    if d and d > lim:
        raise PipelineError("file_too_long", f"Media duration {d:.0f} s exceeds the limit of {lim:.0f} s.",
                            "Split the file, or raise SOUND_QC_MAX_DURATION_SEC if the machine has enough memory.")


def _decode_track(path: str, sr: int, track: int) -> np.ndarray:
    import subprocess
    meta = engine.probe(path)
    tracks = meta.get("tracks") or []
    if track >= len(tracks):
        raise PipelineError("invalid_track", f"audio_track {track} does not exist (file has {len(tracks)} audio track(s)).",
                            "Use audio_track=0 for the first audio track.")
    ch = max(1, int(tracks[track].get("channels") or meta.get("channels") or 1))
    p = subprocess.run([engine.FFMPEG, "-v", "error", "-i", path, "-map", f"0:a:{int(track)}", "-vn",
                        "-f", "f32le", "-acodec", "pcm_f32le", "-ar", str(sr), "-"],
                       capture_output=True, timeout=1800)
    if p.returncode != 0:
        raise engine.MediaError("audio decode failed")
    x = np.frombuffer(p.stdout, dtype="<f4")
    n = (x.size // ch) * ch
    return x[:n].reshape(-1, ch).astype(np.float32)


def plan_silence_trim(x: np.ndarray, sr: int, threshold_db: float = -40.0, min_silence_sec: float = 0.8) -> dict:
    n = x.shape[0]
    dur = n / float(sr)
    mono = x.mean(axis=1).astype(np.float64) if x.shape[1] > 1 else x[:, 0].astype(np.float32).astype(np.float64)
    win, hop = max(8, int(0.02 * sr)), max(4, int(0.01 * sr))
    if n < win * 2:
        return {"keep": [(0, n)], "regions": [], "threshold_db": float(threshold_db)}
    lv = engine._frame_rms_db(mono, win, hop)
    peak = float(lv.max())
    # never classify content less than 30 dB below the loudest frame as silence (quiet speech survives)
    thr = min(float(threshold_db), peak - 30.0)
    runs = engine._merge_runs(lv < thr)
    nfr = len(lv)
    cuts: list[tuple[float, float]] = []
    regions: list[dict] = []
    for s, e in runs:
        t0 = (s * hop) / sr
        t1 = min(dur, ((e - 1) * hop + win) / sr)
        at_start, at_end = s == 0, e >= nfr
        length = t1 - t0
        if at_start and at_end:
            continue
        if at_start:
            if t1 > LEAD_PAD_SEC + 0.05 and length >= max(min_silence_sec, LEAD_PAD_SEC + 0.05):
                cuts.append((0.0, t1 - LEAD_PAD_SEC))
                regions.append({"type": "leading", "start_sec": round(t0, 3), "end_sec": round(t1, 3),
                                "removed_sec": round(t1 - LEAD_PAD_SEC, 3)})
        elif at_end:
            if (dur - t0) > TRAIL_PAD_SEC + 0.05 and length >= max(min_silence_sec, TRAIL_PAD_SEC + 0.05):
                cuts.append((t0 + TRAIL_PAD_SEC, dur))
                regions.append({"type": "trailing", "start_sec": round(t0, 3), "end_sec": round(dur, 3),
                                "removed_sec": round(dur - t0 - TRAIL_PAD_SEC, 3)})
        elif length > min_silence_sec and length > INTERNAL_KEEP_SEC + 0.1:
            half = INTERNAL_KEEP_SEC / 2.0
            cuts.append((t0 + half, t1 - half))
            regions.append({"type": "internal", "start_sec": round(t0, 3), "end_sec": round(t1, 3),
                            "removed_sec": round(length - INTERNAL_KEEP_SEC, 3)})
    keep: list[tuple[int, int]] = []
    pos = 0
    for c0, c1 in sorted(cuts):
        a = max(pos, min(n, int(round(c0 * sr))))
        b = max(pos, min(n, int(round(c1 * sr))))
        if a > pos:
            keep.append((pos, a))
        pos = max(pos, b)
    if pos < n:
        keep.append((pos, n))
    return {"keep": keep, "regions": regions, "threshold_db": thr}


def trim_silence_to_wav(src: str, dst_wav: str, track: int = 0, threshold_db: float = -40.0,
                        min_silence_sec: float = 0.8) -> dict:
    """Extract audio track 'track' and write a silence-trimmed float WAV to dst_wav."""
    meta = engine.probe(src)
    tracks = meta.get("tracks") or []
    sr = 0
    if track < len(tracks):
        try:
            sr = int(tracks[track].get("sample_rate") or 0)
        except (TypeError, ValueError):
            sr = 0
    sr = sr or meta.get("sample_rate") or 48000
    if sr not in (8000, 11025, 16000, 22050, 32000, 44100, 48000, 88200, 96000):
        sr = 48000
    check_duration_limit(src)
    x = _decode_track(src, sr, track)
    if x.size == 0:
        raise engine.MediaError("audio decode failed")
    plan = plan_silence_trim(x, sr, threshold_db, min_silence_sec)
    before = x.shape[0] / sr
    keep = plan["keep"]
    kept = sum(b - a for a, b in keep)
    if kept / sr < MIN_REMAIN_SEC <= before:
        raise PipelineError("excessive_silence_trim",
                            f"Silence trimming would leave only {kept / sr:.2f} s of audio.",
                            "Lower silence_threshold_db (e.g. -50) or increase min_silence_sec, or keep trim_silence=false.")
    changed = bool(plan["regions"]) and kept < x.shape[0]
    if changed:
        fade = max(1, int(FADE_SEC * sr))
        parts = []
        for a, b in keep:
            seg = x[a:b].copy()
            f = min(fade, seg.shape[0] // 2)
            if f > 0:
                ramp = np.linspace(0.0, 1.0, f, dtype=np.float32)[:, None]
                if a > 0:
                    seg[:f] *= ramp
                if b < x.shape[0]:
                    seg[-f:] *= ramp[::-1]
            parts.append(seg)
        y = np.concatenate(parts, axis=0)
    else:
        y = x
    raw = dst_wav + ".f32"
    y.astype("<f4").tofile(raw)
    try:
        p = _run([engine.FFMPEG, "-y", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", str(y.shape[1]),
                  "-i", raw, "-c:a", "pcm_f32le", dst_wav])
        if p.returncode != 0:
            raise engine.MediaError("silence trim write failed")
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    out_len = y.shape[0] / sr
    return {
        "changed": changed,
        "duration_before_sec": round(before, 3),
        "duration_after_sec": round(out_len, 3),
        "trimmed_sec": round(max(0.0, before - out_len), 3),
        "regions": plan["regions"][:50],
        "region_count": len(plan["regions"]),
        "threshold_db_used": round(float(plan["threshold_db"]), 2),
        "padding": {"lead_sec": LEAD_PAD_SEC, "trail_sec": TRAIL_PAD_SEC, "internal_keep_sec": INTERNAL_KEEP_SEC},
    }


def extract_audio_track(src: str, dst_wav: str, track: int = 0) -> None:
    meta = engine.probe(src)
    if track >= len(meta.get("tracks") or []):
        raise PipelineError("invalid_track", f"audio_track {track} does not exist.", "Use audio_track=0.")
    p = _run([engine.FFMPEG, "-y", "-v", "error", "-i", src, "-map", f"0:a:{int(track)}", "-vn",
              "-c:a", "pcm_f32le", dst_wav])
    if p.returncode != 0:
        raise engine.MediaError("audio extract failed")


# --------------------------------------------------------------------------- video remux
_MP4_LIKE_CODECS = {"h264", "hevc", "mpeg4", "av1", "vp9", "h263", "mjpeg"}
_MOV_CODECS = _MP4_LIKE_CODECS | {"prores", "qtrle", "png", "dnxhd", "dvvideo", "v210", "cfhd"}


def choose_video_container(src_ext: str, video_codec) -> str:
    """Keep the source container when every video stream can be stream-copied into it, else fall back to .mkv."""
    src_ext = src_ext.lower()
    codecs = list(video_codec) if isinstance(video_codec, (list, tuple)) else [video_codec]
    if src_ext == ".mp4":
        return ".mp4" if codecs and all(c in _MP4_LIKE_CODECS for c in codecs) else ".mkv"
    if src_ext == ".m4v":
        return ".m4v" if codecs and all(c in {"h264", "hevc", "mpeg4"} for c in codecs) else ".mkv"
    if src_ext == ".mov":
        return ".mov" if codecs and all(c in _MOV_CODECS for c in codecs) else ".mkv"
    return ".mkv"  # mkv, webm and others: MKV accepts virtually any video codec + AAC


def remux_fixed_audio(video_src: str, audio_src: str, out_path: str, track: int = 0) -> dict:
    """Video stream copy (-c:v copy) from video_src + processed audio from audio_src as AAC 192k."""
    ext = os.path.splitext(out_path)[1].lower()
    src = media_streams(video_src)
    limit = max(src["duration"] or 0.0, src["audio_duration"] or 0.0, src["video_duration"] or 0.0)
    offset = round((src.get("audio_start") or 0.0) - (src.get("video_start") or 0.0), 6)
    cmd = [engine.FFMPEG, "-n", "-v", "error", "-i", video_src]
    if abs(offset) > 0.001:
        cmd += ["-itsoffset", f"{offset:.6f}"]
    cmd += ["-i", audio_src, "-map", "0:V", "-map", "1:a:0"]
    pics_kept = False
    if src.get("attached_pics") and ext in (".mp4", ".mov", ".m4v", ".mkv"):
        for idx in src.get("attached_pic_indexes", []):
            cmd += ["-map", f"0:{int(idx)}"]
        cmd += ["-c:v", "copy", "-disposition:v", "0"]
        for k in range(len(src.get("attached_pic_indexes", []))):
            cmd += [f"-disposition:v:{len(src['video_codecs']) + k}", "attached_pic"]
        pics_kept = True
    subs_kept = False
    if src["subtitle_streams"]:
        cmd += ["-map", "0:s?"]
        cmd += ["-c:s", "mov_text"] if ext in (".mp4", ".mov", ".m4v") else ["-c:s", "copy"]
        subs_kept = True
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c:v", "copy", "-fps_mode", "passthrough",
            "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    if limit > 0:
        cmd += ["-t", f"{limit:.6f}"]
    if ext in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(out_path)
    p = _run(cmd)
    if p.returncode != 0 and pics_kept:
        cmd2 = list(cmd)
        for idx in src.get("attached_pic_indexes", []):
            i = cmd2.index(f"0:{int(idx)}")
            del cmd2[i - 1:i + 1]
        j = cmd2.index("-disposition:v")
        del cmd2[j:j + 2]
        for k in range(len(src.get("attached_pic_indexes", []))):
            flag = f"-disposition:v:{len(src['video_codecs']) + k}"
            if flag in cmd2:
                j = cmd2.index(flag)
                del cmd2[j:j + 2]
        p = _run(cmd2)
        cmd = cmd2
        pics_kept = False
    if p.returncode != 0 and subs_kept:
        # subtitle codec not convertible (e.g. bitmap subtitles): retry without subtitles
        cmd2 = list(cmd)
        i = cmd2.index("0:s?")
        del cmd2[i - 1:i + 1]
        j = cmd2.index("-c:s")
        del cmd2[j:j + 2]
        p = _run(cmd2)
        subs_kept = False
    if p.returncode != 0:
        raise PipelineError("video_remux_failed", "Could not copy the video stream into the output container.",
                            "Retry with preserve_video=false to export the fixed audio only. Detail: "
                            + (p.stderr or "").strip()[-200:])
    out = media_streams(out_path)
    src_md5, out_md5 = video_packet_md5(video_src), video_packet_md5(out_path)
    src_rel = (src.get("audio_start") or 0.0) - (src.get("video_start") or 0.0)
    out_rel = (out.get("audio_start") or 0.0) - (out.get("video_start") or 0.0)
    return {
        "video_preserved": True,
        "video_codec": out["video_codec"],
        "source_video_codec": src["video_codec"],
        "resolution": f"{out['width']}x{out['height']}" if out.get("width") else None,
        "source_resolution": f"{src['width']}x{src['height']}" if src.get("width") else None,
        "same_video_codec": out["video_codec"] == src["video_codec"],
        "same_resolution": (out["width"], out["height"]) == (src["width"], src["height"]),
        "video_stream_copied_identical": bool(src_md5 and out_md5 and src_md5 == out_md5),
        "audio_codec": out["audio_codec"],
        "subtitles_kept": subs_kept,
        "subtitles_dropped": bool(src["subtitle_streams"]) and not subs_kept,
        "attached_picture_kept": pics_kept,
        "audio_offset_sec": offset,
        "source_audio_tracks": src["audio_streams"],
        "audio_track_used": track,
        "duration_diff_sec": round(abs((out["duration"] or 0) - (src["duration"] or 0)), 3),
        "av_offset_diff_sec": round(abs(out_rel - src_rel), 3),
    }
