"""Sound QC & one-click normalization engine (FFmpeg + NumPy/SciPy).

Presets, thresholds and scoring follow the Sound QC specification.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from typing import Any

import numpy as np
from scipy.signal import resample_poly

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".aac", ".ogg", ".opus", ".aiff", ".aif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}

PRESETS: dict[str, dict[str, Any]] = {
    "youtube": dict(label_ko="YouTube / Shorts", label_en="YouTube / Shorts", target_lufs=-14.0, tol=1.0,
                    tp_max=-1.0, lra=(4.0, 12.0), sil_db=-50.0, sil=(1.0, 2.0, 1.5), nf_ok=-55.0,
                    target_lra=11.0, bgm_guard=True),
    "podcast": dict(label_ko="Spotify / 팟캐스트", label_en="Spotify / Podcast", target_lufs=-16.0, tol=1.0,
                    tp_max=-1.0, lra=(3.0, 9.0), sil_db=-50.0, sil=(1.5, 3.0, 2.5), nf_ok=-55.0,
                    target_lra=7.0, bgm_guard=False),
    "vocal_lecture": dict(label_ko="인강 / 보컬", label_en="Lecture / Vocal", target_lufs=-16.0, tol=1.5,
                          tp_max=-1.5, lra=(3.0, 8.0), sil_db=-50.0, sil=(1.5, 3.0, 2.0), nf_ok=-55.0,
                          target_lra=7.0, bgm_guard=False),
    "broadcast": dict(label_ko="방송 (EBU R128)", label_en="Broadcast (EBU R128)", target_lufs=-24.0, tol=0.5,
                      tp_max=-2.0, lra=(5.0, 15.0), sil_db=-55.0, sil=(1.0, 2.5, 1.5), nf_ok=-60.0,
                      target_lra=11.0, bgm_guard=True),
}

CLIP_LEVEL = 0.999
EPS = 1e-12


class MediaError(Exception):
    pass


# ---------------------------------------------------------------- probing / decoding
def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe(path: str) -> dict:
    p = _run([FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", path])
    if p.returncode != 0:
        raise MediaError("파일을 읽을 수 없습니다 / cannot read media file")
    info = json.loads(p.stdout or "{}")
    streams = info.get("streams", [])
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not audio:
        raise MediaError("오디오 트랙이 없습니다 / no audio stream")
    ext = os.path.splitext(path)[1].lower()
    media_type = "video" if (video and ext in VIDEO_EXTS) else "audio"
    a0 = audio[0]
    fmt = info.get("format", {})
    dur = float(fmt.get("duration") or a0.get("duration") or 0.0)
    return {
        "media_type": media_type,
        "ext": ext,
        "duration": dur,
        "format_name": fmt.get("format_name"),
        "audio_codec": a0.get("codec_name"),
        "sample_rate": int(a0.get("sample_rate") or 0),
        "channels": int(a0.get("channels") or 0),
        "channel_layout": a0.get("channel_layout"),
        "audio_start_time": float(a0.get("start_time") or 0.0),
        "video_codec": video[0].get("codec_name") if video else None,
        "video_duration": float(video[0].get("duration") or dur) if video else None,
        "tracks": [{"index": i, "codec": s.get("codec_name"), "channels": s.get("channels"),
                    "sample_rate": s.get("sample_rate"), "default": bool((s.get("disposition") or {}).get("default"))}
                   for i, s in enumerate(audio)],
    }


def decode(path: str, sr: int, track: int = 0) -> np.ndarray:
    """Decode audio track to float32 array shaped (samples, channels) at native sample rate."""
    p = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-map", f"0:a:{track}", "-vn",
                        "-f", "f32le", "-acodec", "pcm_f32le", "-ar", str(sr), "-"],
                       capture_output=True, timeout=600)
    if p.returncode != 0:
        raise MediaError("오디오 디코딩 실패 / audio decode failed")
    x = np.frombuffer(p.stdout, dtype="<f4")
    ch = probe(path)["channels"] if x.size else 1
    ch = max(1, ch)
    n = (x.size // ch) * ch
    return x[:n].reshape(-1, ch).astype(np.float32)


# ---------------------------------------------------------------- loudness (EBU R128 via ffmpeg)
def measure_loudness(path: str, track: int = 0) -> dict:
    p = _run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-map", f"0:a:{track}",
              "-af", "ebur128=peak=true", "-f", "null", "-"])
    txt = p.stderr
    summ = txt[txt.rfind("Summary:"):] if "Summary:" in txt else txt

    def grab(pattern):
        m = re.search(pattern, summ)
        if not m:
            return None
        v = m.group(1)
        if v in ("-inf", "inf", "nan"):
            return float("-inf") if v == "-inf" else None
        return float(v)

    return {
        "integrated_lufs": grab(r"I:\s+(-?inf|nan|-?[\d.]+) LUFS"),
        "lra_lu": grab(r"LRA:\s+(-?inf|nan|-?[\d.]+) LU"),
        "true_peak_dbtp": grab(r"Peak:\s+(-?inf|nan|-?[\d.]+) dBFS"),
    }


# ---------------------------------------------------------------- helpers
def _db(v: float) -> float:
    return 20.0 * math.log10(max(float(v), EPS))


def _frame_rms_db(x: np.ndarray, win: int, hop: int) -> np.ndarray:
    """Per-frame RMS in dBFS of a 1-D signal."""
    if x.size < win:
        return np.array([_db(np.sqrt(np.mean(x ** 2)))]) if x.size else np.array([-240.0])
    n = 1 + (x.size - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    frames = x[idx]
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    return 20.0 * np.log10(np.maximum(rms, EPS))


def _frame_channel_rms(x: np.ndarray, win: int, hop: int) -> np.ndarray:
    """RMS per channel per frame, shape (frames, channels)."""
    if x.shape[0] < win:
        return np.sqrt(np.mean(x.astype(np.float64) ** 2, axis=0))[None, :]
    n = 1 + (x.shape[0] - win) // hop
    out = np.empty((n, x.shape[1]))
    for i in range(n):
        seg = x[i * hop: i * hop + win].astype(np.float64)
        out[i] = np.sqrt(np.mean(seg ** 2, axis=0))
    return out


def _merge_runs(mask: np.ndarray) -> list[tuple[int, int]]:
    runs = []
    start = None
    for i, m in enumerate(mask):
        if m and start is None:
            start = i
        elif not m and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(mask)))
    return runs


def _r(v, nd=2):
    if v is None:
        return None
    if isinstance(v, float) and (math.isinf(v) or math.isnan(v)):
        return None
    return round(float(v), nd)


# ---------------------------------------------------------------- detectors
def detect_clipping(x: np.ndarray, sr: int) -> list[dict]:
    clipped = np.any(np.abs(x) >= CLIP_LEVEL, axis=1)
    events = []
    for s, e in _merge_runs(clipped):
        if e - s >= 3:
            events.append({"start": s / sr, "end": e / sr, "samples": e - s})
    # merge events within 50 ms
    merged: list[dict] = []
    for ev in events:
        if merged and ev["start"] - merged[-1]["end"] <= 0.05:
            merged[-1]["end"] = ev["end"]
            merged[-1]["samples"] += ev["samples"]
            merged[-1]["count"] += 1
        else:
            merged.append({**ev, "count": 1})
    return merged


def detect_silence(mono: np.ndarray, sr: int, sil_db: float, limits: tuple, duration: float,
                  rel_db: float | None = None) -> list[dict]:
    win, hop = int(0.05 * sr), int(0.01 * sr)
    lv = _frame_rms_db(mono, win, hop)
    abs_quiet = lv <= sil_db
    if rel_db is not None and rel_db > sil_db:
        # hysteresis: enter below rel_db, leave above rel_db + 3 dB
        rel_quiet = np.zeros_like(abs_quiet)
        state = False
        for i, v in enumerate(lv):
            if not state and v <= rel_db:
                state = True
            elif state and v > rel_db + 3.0:
                state = False
            rel_quiet[i] = state
        quiet = abs_quiet | rel_quiet
    else:
        quiet = abs_quiet
    out = []
    runs = _merge_runs(quiet)
    for s, e in runs:
        st = s * hop / sr
        en = min(duration, (e * hop + win) / sr) if e < len(quiet) else duration
        if s == 0:
            st = 0.0
        if e >= len(quiet):
            en = duration
        pos = "lead" if s == 0 else ("trail" if e >= len(quiet) else "middle")
        lim = limits[{"lead": 0, "middle": 1, "trail": 2}[pos]]
        d = en - st
        if d <= lim:
            continue
        sev = "warning" if d <= 2 * lim else "error"
        if (pos == "lead" and d >= 5.0) or (pos == "trail" and d >= 6.0):
            sev = "error"
        seg = lv[s:e]
        roomtone_only = bool(rel_db is not None and rel_db > sil_db and seg.size and np.median(seg) > sil_db)
        if roomtone_only and d <= lim + 0.5:
            continue
        out.append({"start": st, "end": en, "dur": d, "pos": pos, "limit": lim + (0.5 if roomtone_only else 0),
                    "severity": sev, "roomtone": roomtone_only})
    # merge: silence at very start that is the whole file is handled by silent check
    mid_total = sum(o["dur"] for o in out if o["pos"] == "middle")
    if duration > 0 and mid_total >= 0.15 * duration:
        for o in out:
            if o["pos"] == "middle":
                o["severity"] = "error"
    return out


def estimate_noise_floor(mono: np.ndarray, sr: int) -> dict:
    """Estimate noise floor from pause frames (short 10 ms windows).

    Returns measurable=True with nf = median level of pause frames (>=10 dB below programme,
    not digitally muted). If pauses are digitally silent the floor is 'clean' (<= -85).
    If the programme never pauses, the floor cannot be separated (measurable=False).
    """
    win, hop = max(1, int(0.01 * sr)), max(1, int(0.005 * sr))
    lv = _frame_rms_db(mono, win, hop)
    nondigital = lv >= -85.0
    digital_share = 1.0 - float(np.mean(nondigital))
    if not np.any(nondigital):
        return {"nf": -90.0, "measurable": True, "clean": True, "low_conf": False, "quiet_idx": None}
    active = lv[lv > -50.0]
    ref = float(np.median(active)) if active.size else float(np.median(lv[nondigital]))
    pause_mask = nondigital & (lv < ref - 10.0)
    pauses = lv[pause_mask]
    nd_count = int(np.sum(nondigital))
    if pauses.size >= 20 and pauses.size >= 0.05 * nd_count:
        nf = float(np.median(pauses))
        idx = np.where(pause_mask)[0]
        qi = int(idx[np.argmin(lv[idx])])
        return {"nf": nf, "measurable": True, "clean": False, "low_conf": pauses.size < 40, "quiet_idx": qi * hop / sr}
    if digital_share >= 0.05:
        return {"nf": -85.0, "measurable": True, "clean": True, "low_conf": False, "quiet_idx": None}
    return {"nf": float(np.percentile(lv[nondigital], 10)), "measurable": False, "clean": False,
            "low_conf": True, "quiet_idx": None}


def classify_background(mono: np.ndarray, sr: int) -> dict:
    """Stage 2: classify the quiet (pause) background as noise / room tone / BGM.

    Uses 50 ms frames. Pause frames = non-digital frames >= 10 dB below the programme
    level (P85). Musical backgrounds are tonal: low spectral flatness (80 Hz-8 kHz).
    Stationary hiss / room tone has high flatness. Returns background_type and features.
    """
    from scipy.signal import stft
    win, hop = max(8, int(0.05 * sr)), max(4, int(0.025 * sr))
    nfft = 1 << int(math.ceil(math.log2(win)))
    m = mono.astype(np.float64)
    lv = _frame_rms_db(m, win, hop)
    f, _, Z = stft(m, fs=sr, window="hann", nperseg=win, noverlap=win - hop, nfft=nfft,
                   boundary=None, padded=False)
    P = np.abs(Z) ** 2
    n = min(len(lv), P.shape[1])
    lv, P = lv[:n], P[:, :n]
    if n == 0:
        return {"background_type": "unknown", "program_db": None}
    prog = float(np.percentile(lv, 85))
    nondigital = lv >= -85.0
    pause = nondigital & (lv <= prog - 10.0)
    digital_share = 1.0 - float(np.mean(nondigital))
    res = {"program_db": prog, "pause_share": float(np.mean(pause)), "digital_share": digital_share,
           "background_type": "unknown", "bg_level_db": None, "sfm": None, "quiet_std": None}
    if pause.sum() < 4 or pause.mean() < 0.05:
        if digital_share >= 0.05:
            res["background_type"] = "clean"
        return res
    ql = lv[pause]
    res["bg_level_db"] = float(np.median(ql))
    res["quiet_std"] = float(np.std(ql))
    band = (f >= 80) & (f <= 8000)
    Pb = P[band][:, pause]
    # relative floor avoids log(0) dominating the geometric mean
    floor = np.maximum(Pb.max(axis=0, keepdims=True) * 1e-10, 1e-20)
    Pb = Pb + floor
    sfm = np.exp(np.mean(np.log(Pb), axis=0)) / np.mean(Pb, axis=0)
    res["sfm"] = float(np.median(sfm))
    res["background_type"] = "bgm" if res["sfm"] <= 0.15 else "noise"
    # Review fix: tonal stationary noise (mains hum) and narrow-band mechanical rumble (fans,
    # motors) can also show low spectral flatness. Only treat low-flatness background as BGM
    # when it is tonal (narrow spectral peaks) and not a mains-hum harmonic series.
    if res["background_type"] == "bgm":
        tonal = _tonal_energy_fraction(m, sr, pause_mask_fn=(prog,))
        hum = _mains_hum_ratio(P, f, pause)
        res["tonal_fraction"] = round(tonal, 3)
        res["mains_hum_ratio"] = round(hum, 3)
        nb_peaks, low_share = _lowfreq_narrowband_peaks(m, sr)
        res["lowfreq_peak_count"] = nb_peaks
        res["lowfreq_energy_share"] = round(low_share, 3)
        # Non-musical fan/motor rumble: 1-2 steady low-frequency peaks holding most of the
        # background energy. Musical beds have several chord tones / harmonics spread wider.
        narrow = 1 <= nb_peaks <= 2 and low_share >= 0.85
        if tonal < 0.5 or hum >= 0.5 or narrow:
            res["background_type"] = "noise"
            res["background_note"] = "tonal_noise" if hum >= 0.5 else "narrowband_noise"
        elif res["quiet_std"] is not None and res["quiet_std"] >= 8.0 and _spectral_flux(m, sr) >= 0.3 and _median_pause_run_sec(m, sr) <= 1.0:
            # Real-audio fix: solo singing / sustained notes leave decaying tonal tails in short gaps.
            # Those gaps vary a lot in level (high quiet_std), unlike a steady music bed (std ~2-5 dB).
            res["background_type"] = "voice_decay"
            res["background_note"] = "sustained_note_decay"
    return res


def _tonal_energy_fraction(m: np.ndarray, sr: int, pause_mask_fn=None) -> float:
    """Share of pause-frame energy contained in narrow spectral peaks (long FFT, ~5.9 Hz bins)."""
    from scipy.signal import stft
    nfft = 16384
    win, hop = nfft // 2, nfft // 8
    if len(m) < win:
        return 1.0
    f, _, Z = stft(m, fs=sr, window="hann", nperseg=win, noverlap=win - hop, nfft=nfft,
                   boundary=None, padded=False)
    P = np.abs(Z) ** 2
    lv = np.array([10 * np.log10(np.mean(m[k * hop:k * hop + win] ** 2) + 1e-20) for k in range(P.shape[1])])
    if len(lv) == 0:
        return 1.0
    prog = float(np.percentile(lv, 85))
    pause = (lv >= -85.0) & (lv <= prog - 10.0)
    if pause.sum() < 2:
        return 1.0
    Pp = P[:, pause]
    L = 10 * np.log10(Pp + 1e-20)
    idx = np.where((f >= 60) & (f <= 6000))[0]
    width = max(2, int(100 / (f[1] - f[0])))
    # Same definition as the original per-bin loop (median of Lj[max(0, i-width) : i+width]),
    # evaluated for all bins/frames at once. Edge bins use a shorter window, handled separately.
    n = L.shape[0]
    fracs = []
    interior = idx[(idx - width >= 0) & (idx + width <= n)]
    edge = idx[~((idx - width >= 0) & (idx + width <= n))]
    if len(interior):
        sw = np.lib.stride_tricks.sliding_window_view(L, 2 * width, axis=0)  # row r -> L[r : r+2*width]
        med_int = np.median(sw[interior - width], axis=-1)
    fr_int = L[interior] > med_int + 12 if len(interior) else np.zeros((0, L.shape[1]), bool)
    edge_flags = []
    for i in edge:
        med = np.median(L[max(0, i - width):i + width], axis=0)
        edge_flags.append(L[i] > med + 12)
    all_idx = np.concatenate([interior, edge]).astype(int)
    flags = np.concatenate([fr_int, np.array(edge_flags, bool).reshape(len(edge), L.shape[1])], axis=0) if len(all_idx) else np.zeros((0, L.shape[1]), bool)
    e = Pp[all_idx]
    en = e.sum(axis=0)
    et = np.where(flags, e, 0.0).sum(axis=0)
    fracs = np.where(en > 0, et / np.where(en > 0, en, 1.0), 0.0)
    return float(np.median(fracs))


def _lowfreq_narrowband_peaks(m: np.ndarray, sr: int) -> tuple[int, float]:
    """Count prominent peaks of the pause background and the energy share below 500 Hz.

    Uses a long FFT and the median spectrum over interior pause frames so that speech
    edges leaking into the analysis window do not add spurious voice harmonics.
    Returns (peak_count, low_share); peak_count is -1 when it cannot be measured.
    """
    from scipy.signal import stft
    nfft = 16384
    win, hop = nfft // 2, nfft // 8
    if len(m) < win:
        return -1, 0.0
    f, _, Z = stft(m, fs=sr, window="hann", nperseg=win, noverlap=win - hop, nfft=nfft,
                   boundary=None, padded=False)
    P = np.abs(Z) ** 2
    if P.shape[1] == 0:
        return -1, 0.0
    centers = np.arange(P.shape[1]) * hop + win // 2
    lv = np.array([10 * np.log10(np.mean(m[max(0, c - win // 2):c + win // 2] ** 2) + 1e-20) for c in centers])
    prog = float(np.percentile(lv, 85))
    pause = (lv >= -85.0) & (lv <= prog - 10.0)
    inner = pause.copy()
    for d in (1, 2):
        inner[d:] &= pause[:-d]
        inner[:-d] &= pause[d:]
    use = inner if inner.sum() >= 3 else pause
    if use.sum() < 2:
        return -1, 0.0
    S = np.median(P[:, use], axis=1)
    L = 10 * np.log10(S + 1e-20)
    df = f[1] - f[0]
    band = (f >= 30) & (f <= 8000)
    total = float(S[band].sum())
    if total <= 0:
        return -1, 0.0
    low_share = float(S[(f >= 30) & (f < 500)].sum()) / total
    top = float(L[band].max())
    wloc = max(2, int(150 / df))
    peaks: list[int] = []
    for i in range(2, len(f) - 2):
        if not band[i] or L[i] <= top - 40:
            continue
        if L[i] >= L[i - 1] and L[i] >= L[i + 1] and L[i] >= L[i - 2] and L[i] >= L[i + 2]:
            if L[i] > np.median(L[max(0, i - wloc):i + wloc]) + 8:
                if peaks and f[i] - f[peaks[-1]] < 20:
                    if L[i] > L[peaks[-1]]:
                        peaks[-1] = i
                    continue
                peaks.append(i)
    return len(peaks), low_share


def _mains_hum_ratio(P: np.ndarray, f: np.ndarray, pause: np.ndarray) -> float:
    """Share of pause background energy explained by a 50/60 Hz mains hum and its harmonics."""
    avg = P[:, pause].mean(axis=1)
    band = (f >= 20) & (f <= 1000)
    total = float(avg[band].sum())
    if total <= 0:
        return 0.0
    best = 0.0
    df = f[1] - f[0]
    for base in (50.0, 60.0):
        e = 0.0
        k = 1
        while base * k <= 1000:
            fc = base * k
            sel = np.abs(f - fc) <= max(3.0, 2 * df)
            if sel.any():
                e += float(avg[sel].sum())
            k += 1
        best = max(best, e / total)
    # require the fundamental itself to be present, otherwise low musical notes could match
    fund = max(float(avg[np.abs(f - 50.0) <= 3.0].sum()), float(avg[np.abs(f - 60.0) <= 3.0].sum()))
    if fund / total < 0.02:
        return 0.0
    return float(min(1.0, best))


def _spectral_flux(mono: np.ndarray, sr: int) -> float:
    """Mean frame-to-frame change of the normalised 100-5000 Hz spectrum on active frames.

    Real speech / room recordings change spectrum quickly (flux ~0.7-1.0); sustained
    synthetic tones and steady music beds change slowly (flux < 0.35).
    """
    from scipy.signal import stft
    nper = max(64, int(0.046 * sr))
    fr, _, Z = stft(mono.astype(np.float64), fs=sr, nperseg=nper, noverlap=nper // 2)
    P = np.abs(Z) ** 2 + 1e-20
    lv = 10 * np.log10(P.sum(axis=0))
    act = lv >= np.percentile(lv, 90) - 25
    band = (fr >= 100) & (fr <= 5000)
    N = P[band] / P[band].sum(axis=0)
    N = N[:, act]
    if N.shape[1] < 3:
        return 0.0
    return float(np.mean(np.sum(np.abs(np.diff(N, axis=1)), axis=0)))


def _median_pause_run_sec(m: np.ndarray, sr: int) -> float:
    """Median length (s) of pause runs (same pause definition as classify_background)."""
    win, hop = max(8, int(0.05 * sr)), max(4, int(0.025 * sr))
    lv = _frame_rms_db(m, win, hop)
    prog = float(np.percentile(lv, 85))
    pause = (lv >= -85.0) & (lv <= prog - 10.0)
    runs = [(e - s) * hop / sr for s, e in _merge_runs(pause)]
    return float(np.median(runs)) if runs else 0.0


def estimate_continuous_background(mono: np.ndarray, sr: int) -> dict:
    """Minimum-statistics estimate of a background that never pauses (continuous noise / rumble).

    Tracks the minimum smoothed power per frequency bin over ~1.5 s windows. Returns the
    background level (dBFS, 80-8000 Hz), the active-speech to background ratio (dB) and the
    share of background energy below 150 Hz (rumble indicator).
    """
    from scipy.signal import stft
    from scipy.ndimage import minimum_filter1d, uniform_filter1d
    nper = 1024 if sr <= 48000 else 2048
    hop = nper // 4
    fr, _, Z = stft(mono.astype(np.float64), fs=sr, nperseg=nper, noverlap=nper - hop)
    P = np.abs(Z) ** 2
    if P.shape[1] < 8:
        return {"snr_db": None}
    Ps = uniform_filter1d(P, size=3, axis=1)
    w = max(3, int(1.5 / (hop / sr)))
    Mn = minimum_filter1d(Ps, size=w, axis=1)
    lv = 10 * np.log10(P.sum(axis=0) + 1e-20)
    act = lv >= np.percentile(lv, 90) - 15
    band = (fr >= 80) & (fr <= 8000)
    nE = float(np.median(Mn[band][:, act].sum(axis=0)))
    sE = float(np.median(P[band][:, act].sum(axis=0)))
    low = (fr >= 20) & (fr < 150)
    low_share = float(np.median(Mn[low][:, act].sum(axis=0))) / max(float(np.median(Mn[(fr >= 20) & (fr <= 8000)][:, act].sum(axis=0))), 1e-20)
    # dBFS calibration: scale the tracked noise so that the tracked/total ratio matches the
    # measured band level of the same frames.
    sig_db = 10 * math.log10(max(float(np.mean(mono ** 2)), EPS))
    tot = float(np.mean(P[(fr >= 20)].sum(axis=0)))
    bg_db = sig_db + 10 * math.log10(max(nE, 1e-20) / max(tot, 1e-20))
    return {"snr_db": 10 * math.log10(max(sE, 1e-20) / max(nE, 1e-20)), "bg_dbfs": bg_db,
            "low_share": low_share, "flux": _spectral_flux(mono, sr)}


def detect_lossy_clipping(x: np.ndarray, sr: int, true_peak: float | None) -> dict | None:
    """Clipping that was encoded with a lossy codec loses its flat tops, but leaves an
    over-represented cluster of samples close to the (decoded) peak. Only considered when the
    true peak is at or above -0.5 dBTP."""
    if true_peak is None or true_peak < -0.5 or x.size == 0:
        return None
    best = None
    for c in range(x.shape[1]):
        y = np.abs(x[:, c].astype(np.float64))
        pk = float(y.max())
        if pk < 0.5:
            continue
        n1 = int(np.sum(y >= pk * 10 ** (-1 / 20)))
        n6 = int(np.sum(y >= pk * 10 ** (-6 / 20)))
        ratio = n1 / max(1, n6)
        if best is None or ratio > best["ratio"]:
            near = np.where(y >= pk * 10 ** (-1 / 20))[0]
            best = {"ratio": ratio, "count": n1, "channel": c,
                    "first": float(near[0] / sr) if near.size else None,
                    "last": float(near[-1] / sr) if near.size else None}
    if best and best["ratio"] >= 0.05 and best["count"] >= 150:
        return best
    return None


def lr_balance(x: np.ndarray, sr: int, sil_db: float) -> dict:
    if x.shape[1] < 2:
        return {"skipped": True}
    win, hop = int(0.1 * sr), int(0.05 * sr)
    fr = _frame_channel_rms(x[:, :2], win, hop)
    fr_db = 20 * np.log10(np.maximum(fr, EPS))
    mono_db = 20 * np.log10(np.maximum(np.sqrt(np.mean(fr ** 2, axis=1)), EPS))
    active = mono_db > sil_db
    if not np.any(active):
        return {"skipped": True}
    l = float(np.sqrt(np.mean(fr[active, 0] ** 2)))
    r = float(np.sqrt(np.mean(fr[active, 1] ** 2)))
    ldb, rdb = _db(l), _db(r)
    delta = abs(ldb - rdb)
    louder = "L" if ldb > rdb else "R"
    dropout = (min(ldb, rdb) < -65.0) and (max(ldb, rdb) > -35.0)
    # local imbalance: 5 s moving window
    local = []
    w = int(5.0 / 0.05)
    if fr.shape[0] >= w:
        d = fr_db[:, 0] - fr_db[:, 1]
        csum = np.concatenate([[0], np.cumsum(np.where(active, d, 0))])
        cnt = np.concatenate([[0], np.cumsum(active)])
        for i in range(0, fr.shape[0] - w + 1, max(1, w // 5)):
            c = cnt[i + w] - cnt[i]
            if c >= w * 0.5:
                m = (csum[i + w] - csum[i]) / c
                if abs(m) >= 6.0:
                    local.append({"start": i * hop / sr, "end": (i * hop + w * hop) / sr, "delta": float(m)})
    # merge overlapping local windows
    merged = []
    for o in local:
        if merged and o["start"] <= merged[-1]["end"]:
            merged[-1]["end"] = o["end"]
            if abs(o["delta"]) > abs(merged[-1]["delta"]):
                merged[-1]["delta"] = o["delta"]
        else:
            merged.append(dict(o))
    diff = x[:, 0].astype(np.float64) - x[:, 1].astype(np.float64)
    dual_mono = _db(np.sqrt(np.mean(diff ** 2))) < -80.0
    return {"skipped": False, "l_db": ldb, "r_db": rdb, "delta": delta, "louder": louder,
            "dropout": dropout, "local": merged, "dual_mono": bool(dual_mono)}


def phase_correlation(x: np.ndarray, sr: int, sil_db: float) -> float | None:
    if x.shape[1] < 2:
        return None
    win = int(0.1 * sr)
    n = x.shape[0] // win
    if n == 0:
        return None
    l = x[: n * win, 0].astype(np.float64).reshape(n, win)
    r = x[: n * win, 1].astype(np.float64).reshape(n, win)
    num = np.sum(l * r, axis=1)
    den = np.sqrt(np.sum(l ** 2, axis=1) * np.sum(r ** 2, axis=1))
    lvl = 10 * np.log10(np.maximum((np.mean(l ** 2, axis=1) + np.mean(r ** 2, axis=1)) / 2, EPS))
    act = (den > EPS) & (lvl > sil_db)
    if not np.any(act):
        return None
    return float(np.mean(num[act] / den[act]))


def waveform_peaks(x: np.ndarray, buckets: int = 900) -> list[float]:
    mono = np.max(np.abs(x), axis=1) if x.size else np.zeros(1)
    n = mono.size
    if n == 0:
        return []
    b = min(buckets, n)
    edges = np.linspace(0, n, b + 1).astype(int)
    peaks = [float(np.max(mono[edges[i]:max(edges[i + 1], edges[i] + 1)])) for i in range(b)]
    mx = max(peaks) or 1.0
    return [round(p / mx, 4) for p in peaks]


# ---------------------------------------------------------------- analysis
def _issue(t, sev, ko, en, start=None, end=None, measured=None, threshold=None, points=0):
    return {"issue_type": t, "severity": sev, "start_sec": _r(start), "end_sec": _r(end),
            "measured_value": _r(measured), "threshold_value": _r(threshold),
            "deduction_points": int(points), "message_ko": ko, "message_en": en}


def analyze(path: str, preset: str, track: int = 0) -> dict:
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset}")
    t0 = time.perf_counter()
    P = PRESETS[preset]
    meta = probe(path)
    sr = meta["sample_rate"] or 48000
    x = decode(path, sr, track)
    n, ch = x.shape if x.size else (0, meta["channels"] or 1)
    duration = n / sr if sr else meta["duration"]
    loud = measure_loudness(path, track)
    I, LRA, TP = loud["integrated_lufs"], loud["lra_lu"], loud["true_peak_dbtp"]
    mono = x.mean(axis=1) if ch > 1 else x[:, 0]
    peak = float(np.max(np.abs(x))) if n else 0.0
    peak_db = _db(peak)
    issues: list[dict] = []
    metrics: dict[str, Any] = {"channels": ch, "sample_rate": sr, "duration_sec": _r(duration, 3),
                               "sample_peak_dbfs": _r(peak_db), "skipped": []}
    short = duration < 3.0
    very_short = duration < 0.4
    silent = (peak_db < -65.0) or (I is None) or (I == float("-inf"))

    dc = float(np.max(np.abs(np.mean(x.astype(np.float64), axis=0)))) if n else 0.0
    metrics["dc_offset"] = _r(dc, 5)
    clips = detect_clipping(x, sr) if n else []
    metrics["clip_event_count"] = len(clips)
    bal = {"skipped": True}
    nf = {"nf": None}
    phase = None

    if silent:
        issues.append(_issue("silent_audio", "error", "완전 무음 또는 극저레벨 오디오입니다. 보정할 수 없습니다.",
                             "Audio is silent or extremely low level. Normalization is not possible.", 0, duration,
                             peak_db, -65.0))
        metrics["skipped"] = ["loudness", "lra", "silence", "noise_floor", "lr_balance", "phase"]
    else:
        # (a-1) loudness
        if not very_short and I is not None:
            dev = I - P["target_lufs"]
            ad = abs(dev)
            T = P["tol"]
            err_lim = 1.0 if preset == "broadcast" else T + 2.0
            direction_ko = "큽니다" if dev > 0 else "작습니다"
            direction_en = "louder" if dev > 0 else "quieter"
            if ad > err_lim:
                issues.append(_issue("loudness", "error",
                                     f"통합 라우드니스 {I:.1f} LUFS: 목표 {P['target_lufs']:.0f} LUFS보다 {ad:.1f} LU {direction_ko}.",
                                     f"Integrated loudness {I:.1f} LUFS is {ad:.1f} LU {direction_en} than target {P['target_lufs']:.0f} LUFS.",
                                     measured=I, threshold=P["target_lufs"]))
            elif ad > T:
                issues.append(_issue("loudness", "warning",
                                     f"통합 라우드니스 {I:.1f} LUFS: 목표 {P['target_lufs']:.0f} LUFS 허용 범위(±{T} LU)를 벗어났습니다.",
                                     f"Integrated loudness {I:.1f} LUFS is outside the ±{T} LU tolerance of {P['target_lufs']:.0f} LUFS.",
                                     measured=I, threshold=P["target_lufs"]))
        else:
            metrics["skipped"].append("loudness")
        # (a-2) LRA
        if not short and LRA is not None:
            lo, hi = P["lra"]
            # Review adjustment: low LRA (compressed, common for shorts/lectures/podcasts) is info only;
            # only an excessively wide LRA above max+5 stays a warning.
            if LRA > hi + 5:
                issues.append(_issue("lra", "warning", f"라우드니스 범위(LRA) {LRA:.1f} LU: 권장 최대 {hi:.0f} LU보다 훨씬 넓어 음량 편차가 큽니다.",
                                     f"Loudness range {LRA:.1f} LU is much wider than the recommended max {hi:.0f} LU.",
                                     measured=LRA, threshold=hi))
            elif LRA < lo:
                issues.append(_issue("lra", "info", f"라우드니스 범위(LRA) {LRA:.1f} LU: 권장 {lo:.0f}~{hi:.0f} LU보다 좁습니다(압축된 소리, 참고).",
                                     f"Loudness range {LRA:.1f} LU is narrower than the recommended {lo:.0f}-{hi:.0f} LU (compressed, info).",
                                     measured=LRA, threshold=lo))
            elif LRA > hi:
                issues.append(_issue("lra", "info", f"라우드니스 범위(LRA) {LRA:.1f} LU: 권장 {lo:.0f}~{hi:.0f} LU보다 넓습니다.",
                                     f"Loudness range {LRA:.1f} LU is wider than the recommended {lo:.0f}-{hi:.0f} LU.",
                                     measured=LRA, threshold=hi))
        else:
            metrics["skipped"].append("lra")
        # (b) true peak
        if TP is not None and TP != float("-inf"):
            over = TP - P["tp_max"]
            if over > 0.5 or TP >= 0.0:
                issues.append(_issue("true_peak", "error", f"트루 피크 {TP:.1f} dBTP: 한계 {P['tp_max']:.1f} dBTP를 {over:.1f} dB 초과했습니다.",
                                     f"True peak {TP:.1f} dBTP exceeds the {P['tp_max']:.1f} dBTP limit by {over:.1f} dB.",
                                     measured=TP, threshold=P["tp_max"]))
            elif over > 0:
                issues.append(_issue("true_peak", "warning", f"트루 피크 {TP:.1f} dBTP: 한계 {P['tp_max']:.1f} dBTP를 초과했습니다.",
                                     f"True peak {TP:.1f} dBTP exceeds the {P['tp_max']:.1f} dBTP limit.",
                                     measured=TP, threshold=P["tp_max"]))
            elif TP > P["tp_max"] - 0.3:
                issues.append(_issue("true_peak", "info", f"트루 피크 {TP:.1f} dBTP: 헤드룸이 빠듯합니다.",
                                     f"True peak {TP:.1f} dBTP: headroom is tight.", measured=TP, threshold=P["tp_max"]))
        # (c) clipping
        if clips:
            total_ms = sum(c["samples"] for c in clips) / sr * 1000
            max_run = max(c["samples"] for c in clips)
            cnt = len(clips)
            if cnt > 10 or total_ms > 30 or max_run >= 20:
                sev = "error"
            elif cnt >= 3 or total_ms >= 5 or max_run >= 10:
                sev = "warning"
            else:
                sev = "info"
            for c in clips[:200]:
                issues.append(_issue("clipping", sev,
                                     f"디지털 클리핑 감지 ({c['samples']}샘플, {(c['end'] - c['start']) * 1000:.1f} ms).",
                                     f"Digital clipping detected ({c['samples']} samples, {(c['end'] - c['start']) * 1000:.1f} ms).",
                                     c["start"], c["end"], c["samples"], 3))
            metrics["clip_total_ms"] = _r(total_ms)
        elif False and not clips:  # disabled after review: peak-cluster ratios did not separate clipped from loud limited masters
            lc = detect_lossy_clipping(x, sr, TP)
            if lc:
                metrics["lossy_clipping_ratio"] = _r(lc["ratio"], 3)
                issues.append(_issue("clipping", "warning",
                                     f"손실 압축(AAC/MP3)으로 평탄부가 사라져 직접 보이지 않지만, 피크 근처에 샘플이 몰려 있어 클리핑 흔적으로 보입니다 (피크 1 dB 이내 비율 {lc['ratio'] * 100:.1f}%).",
                                     f"Flat tops were smoothed by lossy encoding, but samples cluster near the peak, which suggests clipping (share within 1 dB of peak {lc['ratio'] * 100:.1f}%).",
                                     lc["first"], lc["last"], lc["ratio"] * 100, 5.0))
        # (d) silence
        if not very_short:
            bg = classify_background(mono, sr)
            metrics["background_type"] = bg.get("background_type")
            metrics["background_level_db"] = _r(bg.get("bg_level_db"))
            metrics["background_flatness"] = _r(bg.get("sfm"), 3)
            rel_db = None
            if bg.get("background_type") == "noise" and bg.get("bg_level_db") is not None:
                room = bg["bg_level_db"]
                if P["sil_db"] < room <= -30.0:
                    rel_db = max(P["sil_db"], room + 5.0)
                    rel_db = min(rel_db, bg["program_db"] - 15.0, -32.0)
                    if rel_db <= P["sil_db"]:
                        rel_db = None
            metrics["silence_relative_threshold_db"] = _r(rel_db)
            sils = detect_silence(mono, sr, P["sil_db"], P["sil"], duration, rel_db)
            pos_ko = {"lead": "앞부분", "middle": "중간", "trail": "끝부분"}
            pos_en = {"lead": "leading", "middle": "middle", "trail": "trailing"}
            for s in sils:
                if short and s["pos"] == "middle":
                    continue
                if s.get("roomtone"):
                    issues.append(_issue("excessive_silence_roomtone", s["severity"],
                                         f"{pos_ko[s['pos']]} 말 끊김 {s['dur']:.1f}초: 룸톤만 남았습니다 (허용 {s['limit']:.1f}초, 룸톤 기준 {rel_db:.1f} dBFS).",
                                         f"{pos_en[s['pos']].capitalize()} speech dropout of {s['dur']:.1f} s with only room tone left (allowed {s['limit']:.1f} s, room-tone threshold {rel_db:.1f} dBFS).",
                                         s["start"], s["end"], s["dur"], s["limit"]))
                else:
                    issues.append(_issue("silence", s["severity"],
                                         f"{pos_ko[s['pos']]} 긴 무음 {s['dur']:.1f}초 (허용 {s['limit']:.1f}초).",
                                         f"Long {pos_en[s['pos']]} silence of {s['dur']:.1f} s (allowed {s['limit']:.1f} s).",
                                         s["start"], s["end"], s["dur"], s["limit"]))
        else:
            metrics["skipped"].append("silence")
        # (e) balance
        if ch >= 2:
            bal = lr_balance(x, sr, P["sil_db"])
        if not bal.get("skipped"):
            d = bal["delta"]
            metrics["lr_balance_db"] = _r(d)
            metrics["is_dual_mono"] = bal["dual_mono"]
            side = "왼쪽" if bal["louder"] == "L" else "오른쪽"
            side_en = "left" if bal["louder"] == "L" else "right"
            if bal["dropout"]:
                issues.append(_issue("lr_balance", "error", f"한쪽 채널 신호가 거의 없습니다 (L/R 차이 {d:.1f} dB).",
                                     f"One channel is nearly silent (L/R difference {d:.1f} dB).", measured=d, threshold=4.5))
            elif d > 4.5:
                issues.append(_issue("lr_balance", "error", f"좌우 밸런스 편차 {d:.1f} dB: {side} 채널이 더 큽니다.",
                                     f"L/R balance difference {d:.1f} dB: {side_en} channel is louder.", measured=d, threshold=4.5))
            elif d > 2.5:
                issues.append(_issue("lr_balance", "warning", f"좌우 밸런스 편차 {d:.1f} dB: {side} 채널이 더 큽니다.",
                                     f"L/R balance difference {d:.1f} dB: {side_en} channel is louder.", measured=d, threshold=2.5))
            elif d > 1.5:
                issues.append(_issue("lr_balance", "info", f"좌우 밸런스 편차 {d:.1f} dB.",
                                     f"L/R balance difference {d:.1f} dB.", measured=d, threshold=1.5))
            for lo in bal["local"]:
                if d <= 2.5:
                    issues.append(_issue("lr_balance", "warning", f"구간 좌우 편차 {abs(lo['delta']):.1f} dB.",
                                         f"Local L/R imbalance of {abs(lo['delta']):.1f} dB.", lo["start"], lo["end"],
                                         abs(lo["delta"]), 6.0))
        else:
            metrics["skipped"].append("lr_balance")
        # (f) noise floor
        if not short:
            nf = estimate_noise_floor(mono, sr)
            bg2 = classify_background(mono, sr)
            metrics.setdefault("background_type", bg2.get("background_type"))
            if bg2.get("background_type") == "bgm" and bg2.get("bg_level_db") is not None:
                v = bg2["bg_level_db"]
                metrics["noise_floor_db"] = None
                metrics["background_level_db"] = _r(v)
                snr = bg2["program_db"] - v
                sev = "info"
                if preset == "vocal_lecture" and snr < 25:
                    sev = "warning"
                elif preset == "podcast" and snr < 15:
                    sev = "warning"
                issues.append(_issue("background_music", sev,
                                     f"말 사이 쉼 구간에 배경음악(BGM)이 깔려 있습니다 (약 {v:.1f} dBFS, 음성 대비 {snr:.1f} dB). 배경 노이즈로는 감점하지 않았습니다." if sev == "info"
                                     else f"말 사이 쉼 구간의 배경음악(BGM)이 음성 대비 큽니다 (약 {v:.1f} dBFS, 차이 {snr:.1f} dB).",
                                     f"Background music detected in pauses (about {v:.1f} dBFS, {snr:.1f} dB below voice). Not penalized as noise." if sev == "info"
                                     else f"Background music in pauses is loud relative to the voice (about {v:.1f} dBFS, difference {snr:.1f} dB).",
                                     measured=v, threshold=None, points=5 if sev == "warning" else 0))
            elif nf.get("clean"):
                metrics["noise_floor_db"] = None
                metrics["noise_floor_note"] = "clean_below_-85dBFS"
            elif bg2.get("background_type") == "voice_decay":
                metrics["noise_floor_db"] = None
                metrics["noise_floor_note"] = "sustained_note_decay"
                issues.append(_issue("sustained_voice", "info",
                                     "노래·지속음처럼 음이 이어지는 소리입니다. 쉼 구간의 잔향/여운은 배경음악이나 노이즈로 감점하지 않았습니다.",
                                     "Sustained voice/notes detected; decaying tails in gaps are not penalized as background music or noise."))
            elif nf["nf"] is not None and not nf.get("measurable", True):
                v = nf["nf"]
                metrics["noise_floor_db"] = None
                metrics["noise_floor_note"] = "no_pause_frames"
                cb = estimate_continuous_background(mono, sr) if bg2.get("background_type") != "bgm" else {"snr_db": None}
                metrics["continuous_background"] = {k: _r(vv, 2) for k, vv in cb.items()}
                # Real-audio fix: continuous backgrounds (room rumble, tape/phone noise) never drop
                # 10 dB below the programme, so the pause-based estimate is unavailable. Use minimum
                # statistics, but only for natural recordings (fast spectral change) so steady
                # synthetic tones / room-tone dropouts keep their previous result.
                if (cb.get("snr_db") is not None and cb["snr_db"] < 20.0 and cb.get("flux", 0) >= 0.45):
                    snr = cb["snr_db"]
                    sev = "error" if snr < 12.0 else "warning"
                    rumble = cb.get("low_share", 0) >= 0.5
                    metrics["noise_floor_db"] = _r(cb["bg_dbfs"])
                    metrics["noise_floor_note"] = "continuous_background_min_statistics"
                    kind_ko = "저주파 웅웅거림(럼블)이 섞인 배경 소음" if rumble else "끊이지 않는 배경 소음"
                    kind_en = "continuous background noise with low-frequency rumble" if rumble else "continuous background noise"
                    issues.append(_issue("noise_floor", sev,
                                         f"{kind_ko}이 감지되었습니다 (말소리 대비 약 {snr:.1f} dB, 배경 약 {cb['bg_dbfs']:.1f} dBFS). 쉼 구간이 없어 최소 통계로 추정했습니다.",
                                         f"Detected {kind_en} (about {snr:.1f} dB below speech, background about {cb['bg_dbfs']:.1f} dBFS), estimated by minimum statistics because there are no pauses.",
                                         measured=snr, threshold=20.0))
                elif v > -45.0:
                    issues.append(_issue("noise_floor_unmeasurable", "info",
                                         "무음·쉼 구간이 없어 배경 노이즈를 분리 측정하지 못했습니다.",
                                         "No pauses found; noise floor could not be separated from the programme.",
                                         measured=v))
            elif nf["nf"] is not None:
                v = nf["nf"]
                metrics["noise_floor_db"] = _r(v)
                ok = P["nf_ok"]
                b1, b2 = (-55.0, -45.0) if preset == "broadcast" else (-48.0, -40.0)
                sev = None
                if v > b2:
                    sev = "error"
                elif v > b1:
                    sev = "warning"
                elif v > ok:
                    sev = "info"
                bgm = P["bgm_guard"] and nf.get("p90_p10") is not None and nf.get("p90_p10") < 10 and v > -48
                if sev and bgm and sev in ("warning", "error"):
                    issues.append(_issue("constant_bgm_suspected", "info",
                                         f"배경음이 계속 깔린 것으로 보입니다 (하위 레벨 {v:.1f} dBFS). 노이즈 경고를 완화했습니다.",
                                         f"Constant background music suspected (low-level {v:.1f} dBFS); noise warning relaxed.",
                                         nf["quiet_idx"], None, v, ok))
                elif sev:
                    lab_ko = {"info": "약간 높음", "warning": "높음", "error": "매우 높음"}[sev]
                    lab_en = {"info": "slightly high", "warning": "high", "error": "very high"}[sev]
                    issues.append(_issue("noise_floor", sev, f"배경 노이즈 플로어 추정 {v:.1f} dBFS: {lab_ko} (기준 {ok:.0f} dBFS 이하).",
                                         f"Estimated noise floor {v:.1f} dBFS is {lab_en} (target <= {ok:.0f} dBFS).",
                                         nf["quiet_idx"], None, v, ok))
        else:
            metrics["skipped"].append("noise_floor")
        # (g-1) DC
        if dc >= 0.03:
            issues.append(_issue("dc_offset", "error", f"DC 오프셋 {dc:.4f}.", f"DC offset {dc:.4f}.", measured=dc, threshold=0.03))
        elif dc >= 0.01:
            issues.append(_issue("dc_offset", "warning", f"DC 오프셋 {dc:.4f}.", f"DC offset {dc:.4f}.", measured=dc, threshold=0.01))
        elif dc >= 0.003:
            issues.append(_issue("dc_offset", "info", f"DC 오프셋 {dc:.4f}.", f"DC offset {dc:.4f}.", measured=dc, threshold=0.003))
        # (g-2) phase
        if ch >= 2 and not bal.get("dual_mono"):
            phase = phase_correlation(x, sr, P["sil_db"])
            metrics["phase_correlation"] = _r(phase)
            if phase is not None:
                if phase < -0.3:
                    issues.append(_issue("phase", "error", f"위상 상관도 {phase:.2f}: 역위상 가능성, 모노 재생 시 소리가 사라질 수 있습니다.",
                                         f"Phase correlation {phase:.2f}: possible polarity inversion; may cancel in mono.",
                                         measured=phase, threshold=-0.3))
                elif phase < 0.0:
                    issues.append(_issue("phase", "warning", f"위상 상관도 {phase:.2f}: 모노 호환성 주의.",
                                         f"Phase correlation {phase:.2f}: check mono compatibility.", measured=phase, threshold=0.0))
                elif phase < 0.2:
                    issues.append(_issue("phase", "info", f"위상 상관도 {phase:.2f}: 스테레오 폭이 넓습니다.",
                                         f"Phase correlation {phase:.2f}: wide stereo image.", measured=phase, threshold=0.2))
        if sr < 44100:
            issues.append(_issue("low_sample_rate", "info", f"샘플레이트 {sr} Hz로 낮습니다.", f"Low sample rate {sr} Hz.",
                                 measured=sr, threshold=44100))
        if very_short:
            issues.append(_issue("too_short", "info", "0.4초 미만의 짧은 파일: 일부 항목은 측정하지 않았습니다.",
                                 "File shorter than 0.4 s: some checks were skipped."))
    if len(meta["tracks"]) > 1:
        issues.append(_issue("multi_audio_tracks", "info", f"오디오 트랙 {len(meta['tracks'])}개 중 첫 번째 트랙을 분석했습니다.",
                             f"Analyzed the first of {len(meta['tracks'])} audio tracks."))

    score, grade, deductions = compute_score(issues, silent)
    summary_ko, summary_en = make_summary(preset, score, grade, issues, I, TP)
    elapsed = int((time.perf_counter() - t0) * 1000)
    return {
        "preset": preset,
        "meta": meta,
        "duration_sec": duration,
        "integrated_lufs": _r(I, 2),
        "true_peak_dbtp": _r(TP, 2),
        "lra_lu": _r(LRA, 2),
        "noise_floor_db": metrics.get("noise_floor_db"),
        "lr_balance_db": metrics.get("lr_balance_db"),
        "dc_offset": metrics.get("dc_offset"),
        "phase_correlation": metrics.get("phase_correlation"),
        "clip_event_count": len(clips),
        "silent": silent,
        "score": score,
        "grade": grade,
        "deductions": deductions,
        "issues": issues,
        "metrics": metrics,
        "summary_ko": summary_ko,
        "summary_en": summary_en,
        "waveform": waveform_peaks(x),
        "analysis_ms": elapsed,
    }


def _is_critical(i: dict) -> bool:
    t = i["issue_type"]
    if t in ("loudness", "clipping", "silent_audio"):
        return True
    if t == "true_peak":
        return (i.get("measured_value") or -99) >= 0.0
    if t == "lr_balance":
        return "거의 없습니다" in (i.get("message_ko") or "")
    if t == "phase":
        return True
    return False


def compute_score(issues: list[dict], silent: bool) -> tuple[int, str, dict]:
    if silent:
        return 0, "D", {"silent_audio": 100}
    cats = {k: 0.0 for k in ["loudness", "true_peak", "clipping", "silence", "lr_balance", "noise", "health"]}
    caps = {"loudness": 30, "true_peak": 25, "clipping": 25, "silence": 15, "lr_balance": 15, "noise": 15, "health": 15}
    clip_done = False
    for it in issues:
        t, s = it["issue_type"], it["severity"]
        m, th = it.get("measured_value"), it.get("threshold_value")
        if t == "loudness":
            extra = max(0.0, abs((m or 0) - (th or 0)))
            cats["loudness"] += (10 + min(5, 3 * max(0, extra - 1))) if s == "warning" else (20 + min(5, 2 * max(0, extra - 3)))
        elif t == "lra":
            cats["loudness"] += 0 if s == "info" else 5
        elif t == "true_peak":
            if s == "warning":
                cats["true_peak"] += 10
            elif s == "error":
                cats["true_peak"] += 25 if (m is not None and m >= 0.0) else 20
        elif t == "clipping" and not clip_done:
            cats["clipping"] += {"info": 3, "warning": 12, "error": 25}[s]
            clip_done = True
        elif t in ("silence", "excessive_silence_roomtone"):
            cats["silence"] += 4 if s == "warning" else 8
        elif t == "lr_balance":
            cats["lr_balance"] += {"info": 2, "warning": 8, "error": 15}[s]
        elif t in ("noise_floor", "background_music"):
            cats["noise"] += {"info": 2, "warning": 8, "error": 15}[s]
        elif t == "dc_offset":
            cats["health"] += {"info": 1, "warning": 5, "error": 10}[s]
        elif t == "phase":
            cats["health"] += {"info": 2, "warning": 7, "error": 12}[s]
    ded = {k: min(v, caps[k]) for k, v in cats.items()}
    score = max(0, round(100 - sum(ded.values())))
    # Review adjustment: the 79 hard cap applies only to critical defects, so silence/noise errors
    # keep their category deduction but remain distinguishable.
    if any(i["severity"] == "error" and _is_critical(i) for i in issues):
        score = min(score, 79)
    dropout = any(i["issue_type"] == "lr_balance" and i["severity"] == "error" and "거의 없습니다" in i["message_ko"] for i in issues)
    tp0 = any(i["issue_type"] == "true_peak" and (i.get("measured_value") or -99) >= 0.0 for i in issues)
    clip_err = any(i["issue_type"] == "clipping" and i["severity"] == "error" for i in issues)
    if dropout or (tp0 and clip_err):
        score = min(score, 59)
    grade = "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 50 else "D"
    return int(score), grade, {k: round(v, 1) for k, v in ded.items() if v}


def make_summary(preset, score, grade, issues, I, TP) -> tuple[str, str]:
    P = PRESETS[preset]
    errs = sum(1 for i in issues if i["severity"] == "error")
    warns = sum(1 for i in issues if i["severity"] == "warning")
    types = []
    for i in issues:
        if i["severity"] in ("warning", "error") and i["issue_type"] not in types:
            types.append(i["issue_type"])
    names_ko = {"loudness": "라우드니스", "lra": "LRA", "true_peak": "트루 피크", "clipping": "클리핑", "silence": "긴 무음",
                "lr_balance": "좌우 밸런스", "noise_floor": "배경 노이즈", "dc_offset": "DC 오프셋", "phase": "위상",
                "silent_audio": "무음"}
    names_en = {"loudness": "loudness", "lra": "LRA", "true_peak": "true peak", "clipping": "clipping", "silence": "long silence",
                "lr_balance": "L/R balance", "noise_floor": "noise floor", "dc_offset": "DC offset", "phase": "phase",
                "silent_audio": "silence"}
    lst_ko = ", ".join(names_ko.get(t, t) for t in types) or "없음"
    lst_en = ", ".join(names_en.get(t, t) for t in types) or "none"
    ko = f"{P['label_ko']} 기준 {score}점({grade}). 오류 {errs}건, 경고 {warns}건. 주요 문제: {lst_ko}."
    en = f"{score}/100 ({grade}) against {P['label_en']}. {errs} error(s), {warns} warning(s). Main issues: {lst_en}."
    return ko, en


# ---------------------------------------------------------------- normalization
def _loudnorm_pass1(path: str, chain_pre: str, I: float, TP: float, LRA: float, track: int) -> dict:
    af = (chain_pre + "," if chain_pre else "") + f"loudnorm=I={I}:TP={TP}:LRA={LRA}:print_format=json"
    p = _run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-map", f"0:a:{track}", "-af", af, "-f", "null", "-"])
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr, flags=re.S)
    if not m:
        raise MediaError("loudnorm 측정 실패 / loudnorm measurement failed")
    return json.loads(m[-1])


def _out_sr(meta: dict, preset: str) -> int:
    sr = meta["sample_rate"]
    if meta["media_type"] == "video" or preset == "broadcast":
        return 48000
    return sr if sr in (44100, 48000) else 48000


VOICE_CLEANUP_CHAIN = "highpass=f=80:poles=2,afftdn=nr=6:nf=-45:tn=0,equalizer=f=300:t=q:w=1.0:g=-1.5,equalizer=f=3200:t=q:w=1.2:g=1.0,equalizer=f=6800:t=q:w=1.8:g=-1.5,acompressor=threshold=-16dB:ratio=1.8:attack=20:release=220:knee=6:makeup=1"


def voice_cleanup_chain(a: dict) -> str:
    """Conservative voice clean-up chain tuned via Stage 4 multimodal listening QA.

    A pre-gain aligns the programme to about -18 LUFS so the compressor threshold and denoiser
    behave consistently. High-pass and afftdn strength adapt to the measured noise floor
    (clean: skip, mildly noisy <= -45 dBFS: nr=4 @ 80 Hz HP, noisy > -45 dBFS: nr=9 @ 95 Hz HP).
    Presence (+1.0 dB @ 3.2 kHz), gentle de-ess (-1.5 dB @ 6.8 kHz), and light compression
    (threshold -16 dB, ratio 1.8, makeup 0) avoid sibilance harshness and breath/room pumping.
    """
    I = a.get("integrated_lufs")
    pre_gain = 0.0 if I is None else max(-15.0, min(15.0, -18.0 - float(I)))
    m = a.get("metrics") or {}
    nf = a.get("noise_floor_db")
    if nf is None:
        nf = m.get("background_level_db")
    _raw_nf = None if nf is None else float(nf) + pre_gain
    adj_nf = _raw_nf if (_raw_nf is not None and math.isfinite(_raw_nf)) else None
    clean = m.get("noise_floor_note") == "clean_below_-85dBFS" or (adj_nf is not None and adj_nf <= -58.0)
    noisy = adj_nf is not None and adj_nf > -45.0
    hp_freq = 95 if noisy else 80
    parts = [f"highpass=f={hp_freq}:poles=2"]
    if abs(pre_gain) >= 0.5:
        parts.append(f"volume={pre_gain:.1f}dB")
    if not clean:
        nr = 9 if noisy else 4
        nf_hint = -45.0 if adj_nf is None else max(-55.0, min(-35.0, adj_nf + 3.0))
        parts.append(f"afftdn=nr={nr}:nf={nf_hint:.0f}:tn=0")
    parts += [
        "equalizer=f=300:t=q:w=1.0:g=-1.5",
        "equalizer=f=3200:t=q:w=1.2:g=1.0",
        "equalizer=f=6800:t=q:w=1.8:g=-1.5",
        "acompressor=threshold=-16dB:ratio=1.8:attack=20:release=220:knee=6:makeup=1",
    ]
    return ",".join(parts)


def normalize(path: str, preset: str, out_dir: str, analysis: dict | None = None, track: int = 0,
              voice_cleanup: bool = False) -> dict:
    """One-click spec correction. Returns output paths, mode, and after-measurements.

    voice_cleanup=True prepends a conservative voice clean-up chain (80 Hz high-pass, gentle FFT
    denoise, mud cut at 300 Hz, presence lift at 3.5 kHz, light compression) before loudness matching.
    """
    t0 = time.perf_counter()
    P = PRESETS[preset]
    meta = probe(path)
    a = analysis or analyze(path, preset, track)
    os.makedirs(out_dir, exist_ok=True)
    if a["silent"] or a["duration_sec"] < 0.4:
        return {"skipped": True, "mode": "skipped", "reason": "silent_or_too_short", "normalize_ms": 0}

    is_video = meta["media_type"] == "video"
    ext = meta["ext"]
    if is_video:
        out_ext, acodec, lossy = (".mov" if ext == ".mov" else ".mp4"), ["-c:a", "aac"], True
    elif ext == ".mp3":
        out_ext, acodec, lossy = ".mp3", ["-c:a", "libmp3lame"], True
    elif ext in (".m4a", ".aac"):
        out_ext, acodec, lossy = ".m4a", ["-c:a", "aac"], True
    elif ext == ".flac":
        out_ext, acodec, lossy = ".flac", ["-c:a", "flac"], False
    else:
        out_ext, acodec, lossy = ".wav", ["-c:a", "pcm_s24le"], False
    if lossy:
        br = "128k" if meta["channels"] == 1 else "192k"
        acodec += ["-b:a", br]
    margin = 0.2 if lossy else 0.1
    eff_tp = P["tp_max"] - margin
    out_sr = _out_sr(meta, preset)
    target_I = P["target_lufs"]
    notes: list[str] = []
    if voice_cleanup:
        notes.append("voice_cleanup")

    m_I = a["integrated_lufs"]
    needed = (target_I - m_I) if m_I is not None else 0.0
    if m_I is not None and m_I < -45.0:
        notes.append("very_low_level")
    nf = a.get("noise_floor_db")
    if nf is not None and needed >= 10 and nf + needed > -45:
        notes.append("noise_amplified")

    attempts = []
    out_path = os.path.join(out_dir, "fixed" + out_ext)
    extra_gain = 0.0
    tp_safe = False
    mode = "linear"
    for attempt in range(6):
        vc_chain = voice_cleanup_chain(a) if voice_cleanup else None
        pre = vc_chain if voice_cleanup else "highpass=f=20"
        if a["duration_sec"] < 3.0:
            gain = max(-18.0, min(18.0, needed)) + extra_gain
            lin = round(10 ** (eff_tp / 20), 4)
            chain = f"{pre},volume={gain:.2f}dB,aresample={out_sr},alimiter=limit={lin}:attack=5:release=50:level=false"
            mode = "simple_gain"
        else:
            meas = _loudnorm_pass1(path, pre, target_I, eff_tp, P["target_lra"], track)
            mi, mtp = float(meas["input_i"]), float(meas["input_tp"])
            crest_over = mtp + (target_I - mi) - eff_tp
            if crest_over > 4.0:
                pre = pre + ",acompressor=threshold=-16dB:ratio=2.5:attack=10:release=120:makeup=1"
                meas = _loudnorm_pass1(path, pre, target_I, eff_tp, P["target_lra"], track)
                notes.append("pre_compression")
            lin = round(10 ** (eff_tp / 20), 4)
            chain = (f"{pre},loudnorm=I={target_I}:TP={eff_tp}:LRA={P['target_lra']}:"
                     f"measured_I={meas['input_i']}:measured_TP={meas['input_tp']}:measured_LRA={meas['input_lra']}:"
                     f"measured_thresh={meas['input_thresh']}:offset={meas['target_offset']}:linear=true:print_format=json")
            if extra_gain:
                chain += f",volume={extra_gain:.2f}dB"
            if tp_safe:
                # Retry path for dynamic loudnorm that undershoots the target while peaks overshoot:
                # limit at 4x oversampling (true-peak safe) with latency compensation.
                chain += (f",aresample={out_sr * 4},alimiter=limit={lin}:attack=1:release=50:level=false:latency=true"
                          f",aresample={out_sr}")
            else:
                chain += f",aresample={out_sr},alimiter=limit={lin}:attack=5:release=50:level=false"
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats", "-i", path]
        if is_video:
            cmd += ["-map", "0:v:0", "-map", f"0:a:{track}", "-c:v", "copy", "-fps_mode", "passthrough",
                    "-af", chain, *acodec, "-ar", str(out_sr), "-movflags", "+faststart", out_path]
        else:
            cmd += ["-map", f"0:a:{track}", "-vn", "-af", chain, *acodec, "-ar", str(out_sr), out_path]
        p = _run(cmd)
        if p.returncode != 0:
            raise MediaError("보정 실패 / normalization failed: " + p.stderr[-400:])
        if mode != "simple_gain":
            nt = re.search(r'"normalization_type"\s*:\s*"(\w+)"', p.stderr)
            mode = nt.group(1) if nt else mode
        after = analyze(out_path, preset, 0)
        aI, aTP = after["integrated_lufs"], after["true_peak_dbtp"]
        ok_I = aI is not None and abs(aI - target_I) <= P["tol"]
        ok_TP = aTP is not None and aTP <= P["tp_max"] + 0.05
        attempts.append({"attempt": attempt + 1, "lufs": aI, "tp": aTP, "ok": ok_I and ok_TP, "eff_tp": eff_tp})
        if ok_I and ok_TP:
            break
        if not ok_TP:
            eff_tp -= 0.4
            notes.append("retry_tp_margin")
        if not ok_I and aI is not None:
            extra_gain += max(-6.0, min(6.0, target_I - aI))
            notes.append("retry_gain")
        if (not ok_TP) or (not ok_I and aI is not None and aTP is not None and aTP > P["tp_max"] - 0.6):
            # peaks are close to / above the ceiling: switch to oversampled limiting on retries
            tp_safe = True
            notes.append("oversampled_limiter")
    passed = attempts[-1]["ok"]

    # browser previews (mp3) for A/B listening
    prev_fixed = os.path.join(out_dir, "fixed_preview.mp3")
    _run([FFMPEG, "-y", "-v", "error", "-i", out_path, "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", "192k", prev_fixed])
    prev_orig = os.path.join(out_dir, "original_preview.mp3")
    _run([FFMPEG, "-y", "-v", "error", "-i", path, "-map", f"0:a:{track}", "-vn", "-c:a", "libmp3lame", "-b:a", "192k", prev_orig])

    av_sync = None
    if is_video:
        pm = probe(out_path)
        av_sync = {"video_codec": pm["video_codec"], "same_video_codec": pm["video_codec"] == meta["video_codec"],
                   "duration_diff_sec": _r(abs((pm["duration"] or 0) - (meta["duration"] or 0)), 3)}

    return {
        "skipped": False,
        "output_path": out_path,
        "preview_fixed_path": prev_fixed,
        "preview_original_path": prev_orig,
        "mode": mode if mode in ("linear", "dynamic", "simple_gain") else "linear",
        "passed": bool(passed),
        "attempts": attempts,
        "notes": sorted(set(notes)),
        "voice_cleanup": bool(voice_cleanup),
        "cleanup_chain": vc_chain,
        "after": after,
        "av_sync": av_sync,
        "normalize_ms": int((time.perf_counter() - t0) * 1000),
    }


# ---------------------------------------------------------------------------
# Hardening for agent use (added in the MCP package; analysis logic above is unchanged).
# Every FFmpeg/ffprobe invocation gets `-nostdin` and a protocol whitelist limited to local
# files and pipes, so a crafted container or playlist cannot make FFmpeg open network URLs
# or other protocols. Commands are always argument lists (never passed through a shell).
# ---------------------------------------------------------------------------
_FFMPEG_GUARD = ["-nostdin", "-protocol_whitelist", "file,pipe"]


class _GuardedSubprocess:
    def __getattr__(self, name):
        return getattr(_stdlib_subprocess, name)

    @staticmethod
    def run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd:
            exe = os.path.basename(str(cmd[0])).lower()
            is_probe = cmd[0] == FFPROBE or exe.startswith("ffprobe")
            is_ffmpeg = cmd[0] == FFMPEG or exe.startswith("ffmpeg")
            if (is_probe or is_ffmpeg) and "-protocol_whitelist" not in cmd:
                guard = ["-protocol_whitelist", "file,pipe"] if is_probe else list(_FFMPEG_GUARD)
                cmd = [cmd[0], *guard, *list(cmd)[1:]]
        kwargs["shell"] = False
        kwargs.setdefault("stdin", _stdlib_subprocess.DEVNULL)
        return _stdlib_subprocess.run(cmd, *args, **kwargs)


_stdlib_subprocess = subprocess
subprocess = _GuardedSubprocess()  # noqa: F811  (module-local guarded view)
