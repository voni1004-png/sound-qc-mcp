"""Regression tests for issues found in the v0.3 review (synthetic media only)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from sound_qc_mcp import delivery, v03

SRT = """1
00:00:02,600 --> 00:00:08,800
First tone segment

2
00:00:12,700 --> 00:00:21,300
Second tone segment
"""


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def tones_video(tmp: Path, name: str = "tones.mp4", vcodec: list[str] | None = None, acodec: str = "aac") -> Path:
    """24 s: silence 0-2.5, 440 Hz 2.5-9, silence 9-12.5, 880 Hz 12.5-21.5, silence to 24."""
    dst = tmp / name
    _ff("-f", "lavfi", "-i", "color=c=0x1f3b57:s=640x360:r=30:d=24",
        "-f", "lavfi", "-i", "aevalsrc='if(between(t,2.5,9),0.1*sin(2*PI*440*t),if(between(t,12.5,21.5),0.1*sin(2*PI*880*t),0))':s=48000:d=24",
        "-map", "0:v", "-map", "1:a", *(vcodec or ["-c:v", "libx264", "-pix_fmt", "yuv420p"]), "-c:a", acodec, "-ac", "2",
        "-shortest", str(dst))
    return dst


def streams(p: Path) -> list[dict]:
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(p)],
                                     check=True, capture_output=True, text=True).stdout)["streams"]


def audio_profile(p: Path) -> list[tuple[float, float, float]]:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], check=True, capture_output=True).stdout
    x = np.frombuffer(raw, dtype="<f4")
    sr = 48000
    out = []
    for t in np.arange(0, len(x) / sr, 0.25):
        seg = x[int(t * sr):int((t + 0.25) * sr)]
        if len(seg) < sr // 8:
            break
        rms = 20 * np.log10(float(np.sqrt(np.mean(seg ** 2))) + 1e-9)
        f = np.fft.rfftfreq(len(seg), 1 / sr)
        peak = float(f[int(np.argmax(np.abs(np.fft.rfft(seg))))])
        out.append((float(t), rms, peak))
    return out


def test_silence_cut_keeps_audio_in_sync_and_same_length(tmp_path: Path):
    video = tones_video(tmp_path)
    srt = tmp_path / "tones.srt"
    srt.write_text(SRT, encoding="utf-8")
    r = v03.do_deliver_video_master(str(video), str(srt))
    assert r["ok"], r
    out = Path(r["delivery_video"])
    st = {s["codec_type"]: s for s in streams(out)}
    vd, ad = float(st["video"]["duration"]), float(st["audio"]["duration"])
    assert abs(vd - ad) < 0.15, (vd, ad)          # audio must not be cut twice
    assert 15.5 < vd < 17.0, vd
    prof = audio_profile(out)
    loud = [(t, f) for t, rms, f in prof if rms > -30]
    first_half = [f for t, f in loud if t < 6.0]
    second = [f for t, f in loud if 7.5 < t < 15.0]
    assert first_half and all(abs(f - 440) < 15 for f in first_half), loud
    assert second and all(abs(f - 880) < 15 for f in second), loud
    # 440 Hz content lasts about 6.5 s (source 2.5-9 s), not ~4 s as with a double cut
    n440 = sum(1 for _, f in loud if abs(f - 440) < 15)
    assert n440 * 0.25 >= 5.75, n440
    # subtitles retimed: first cue 2.6 -> ~0.25, second cue 12.7 -> ~7.0
    lines = [ln for ln in Path(r["subtitle_sidecar"]).read_text(encoding="utf-8").splitlines() if "-->" in ln]
    assert lines[0].startswith("00:00:00,2") or lines[0].startswith("00:00:00,3"), lines
    assert lines[1].startswith("00:00:06,9") or lines[1].startswith("00:00:07,"), lines


def test_empty_or_fully_dropped_subtitles_do_not_crash(tmp_path: Path):
    video = tones_video(tmp_path)
    empty = tmp_path / "empty.srt"
    empty.write_text("", encoding="utf-8")
    r = v03.do_deliver_video_master(str(video), str(empty))
    assert r["ok"], r
    gone = tmp_path / "gone.srt"
    gone.write_text("1\n00:00:00,200 --> 00:00:02,000\nOnly in leading silence\n", encoding="utf-8")
    r2 = v03.do_deliver_video_master(str(video), str(gone))
    assert r2["ok"], r2
    assert r2["verdict"] in ("WARN", "FAIL")
    assert r2["subtitles"].get("embed_skipped_reason") == "no_cues_remaining"


def test_outputs_never_overwrite_existing_files_or_symlinks(tmp_path: Path):
    video = tones_video(tmp_path)
    srt = tmp_path / "tones.srt"
    srt.write_text(SRT, encoding="utf-8")
    out = tmp_path / "sound_qc_output"
    out.mkdir()
    sentinel = out / "tones_youtube_delivery.srt"
    sentinel.write_text("DO NOT TOUCH", encoding="utf-8")
    link = out / "tones_youtube_delivery_2_qc_report.json"
    try:
        link.symlink_to(tmp_path / "nowhere.json")
    except OSError:
        pytest.skip("symlinks not supported")
    r = v03.do_deliver_video_master(str(video), str(srt))
    assert r["ok"], r
    assert sentinel.read_text(encoding="utf-8") == "DO NOT TOUCH"
    assert link.is_symlink()
    assert Path(r["delivery_video"]).name == "tones_youtube_delivery_3.mp4", r["delivery_video"]
    assert not list(out.glob(".sqc_*")), "temp dir cleaned"


def test_webm_vp8_without_trim_is_reencoded_to_mp4(tmp_path: Path):
    video = tones_video(tmp_path, "tones.webm", ["-c:v", "libvpx", "-b:v", "300k"], acodec="libopus")
    r = v03.do_deliver_video_master(str(video), trim_silence=False)
    assert r["ok"], r
    v = next(s for s in streams(Path(r["delivery_video"])) if s["codec_type"] == "video")
    assert v["codec_name"] == "h264"


def test_subtitle_paths_respect_allowlist(tmp_path: Path, monkeypatch):
    inside = tmp_path / "in"
    outside = tmp_path / "out"
    inside.mkdir()
    outside.mkdir()
    (inside / "a.srt").write_text(SRT, encoding="utf-8")
    (outside / "b.srt").write_text(SRT, encoding="utf-8")
    monkeypatch.setenv("SOUND_QC_ALLOWED_DIRS", str(inside))
    r = v03.do_subtitle_fix(str(inside / "a.srt"), output_path=str(outside / "c.srt"))
    assert r["ok"] is False and r["error"] == "SUB_SEC_OUTSIDE_ALLOWED_DIRS", r
    assert isinstance(r["error"], str) and r.get("message") and r.get("next_step")
    r = v03.do_subtitle_diff_sync(str(inside / "a.srt"), str(outside / "b.srt"))
    assert r["ok"] is False and r["error"] == "SUB_SEC_OUTSIDE_ALLOWED_DIRS", r
    r = v03.do_subtitle_convert(str(inside / "a.srt"), "vtt", output_path=str(outside / "c.vtt"))
    assert r["ok"] is False, r


def test_invalid_offset_and_relative_paths(tmp_path: Path, monkeypatch):
    video = tones_video(tmp_path)
    r = v03.do_deliver_video_master(str(video), subtitle_offset_sec=float("nan"))
    assert r["ok"] is False and r["error"] == "invalid_parameter", r
    (tmp_path / "tones.srt").write_text(SRT, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    r = v03.do_subtitle_inspect("tones.srt")
    assert r["ok"] is True, r


def test_remap_same_start_overlap_and_negative_offset():
    class C:
        def __init__(self, i, s, e):
            self.index, self.start_ms, self.end_ms, self.text = i, s, e, f"c{i}"

    segs = [(2.0, 5.0), (8.0, 12.0)]
    out, info = delivery.remap_cues([C(1, 1000, 1900), C(2, 5000, 7000), C(3, 8100, 9000)], segs)
    starts = [c.start_ms for c in out]
    assert len(starts) == len(set(starts)) or all(p.end_ms <= c.start_ms for p, c in zip(out, out[1:]))
    assert all(p.end_ms <= c.start_ms for p, c in zip(out, out[1:])), [(c.start_ms, c.end_ms) for c in out]
    out, info = delivery.remap_cues([C(1, 500, 1500), C(2, 3000, 4000)], [(0.0, 10.0)], offset_sec=-2.0)
    assert info["dropped_before_start"] == 1 and info["dropped_in_removed_silence"] == 0, info


def test_cli_exit_codes(tmp_path: Path):
    (tmp_path / "bad.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\na\n\n2\n00:00:02,000 --> 00:00:02,100\nb\n",
                                      encoding="utf-8")
    p = subprocess.run([sys.executable, "-m", "sound_qc_mcp.cli", "subtitle", "audit", "bad.srt"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert p.returncode == 1, p.stdout
    assert json.loads(p.stdout)["schema_version"] == "1.0"
    p = subprocess.run([sys.executable, "-m", "sound_qc_mcp.server", "--bogus"], capture_output=True, text=True, timeout=20)
    assert p.returncode == 2
