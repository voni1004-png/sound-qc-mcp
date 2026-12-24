"""v0.3.0 delivery master: one video -> normalized audio + optional silence cut (video re-encoded with the
same cuts) + corrected subtitles (sidecar + soft-muxed mov_text) -> delivery MP4 + QC report (JSON + HTML).

Timeline model: the output timeline is the concatenation of the kept source segments. Subtitle cue times are
mapped through the same segment list, so captions stay in sync after silence cuts.
"""
from __future__ import annotations

import html
import copy
import json
import shutil
from pathlib import Path
from typing import Any

from . import engine, pipeline

TEXT_SUB_CODECS = {"subrip", "srt", "webvtt", "mov_text", "ass", "ssa", "text"}
MAX_CUT_SEGMENTS = 400


def _run(cmd: list[str], timeout: int = 3600):
    return engine._run(cmd, timeout=timeout)


def _err_tail(p) -> str:
    return (p.stderr or "").strip()[-300:] if isinstance(p.stderr, str) else (p.stderr or b"").decode("utf-8", "replace")[-300:]


# --------------------------------------------------------------------------- timeline
def keep_segments_sec(keep: list[tuple[int, int]], sr: int, total_sec: float) -> list[tuple[float, float]]:
    segs = [(a / sr, b / sr) for a, b in keep if b > a]
    if not segs:
        return [(0.0, total_sec)]
    # extend the last kept segment to the end of the container if audio is slightly shorter
    a, b = segs[-1]
    if total_sec > b and (total_sec - b) < 0.05:
        segs[-1] = (a, total_sec)
    return segs


def map_time(t: float, segs: list[tuple[float, float]]) -> float:
    """Map a source time to the output timeline; times inside a cut snap to the cut boundary."""
    out = 0.0
    for a, b in segs:
        if t < a:
            return out
        if t <= b:
            return out + (t - a)
        out += b - a
    return out


def output_duration(segs: list[tuple[float, float]]) -> float:
    return sum(b - a for a, b in segs)


def remap_cues(cues: list, segs: list[tuple[float, float]], offset_sec: float = 0.0,
               min_gap_ms: int = 0, min_dur_ms: int = 0) -> tuple[list, dict]:
    """Shift cues by offset_sec (subtitle timeline -> media timeline), map through kept segments, drop cues
    that fall entirely inside removed silence, then resolve overlaps created at cut points."""
    kept, dropped, before_start, clamped = [], 0, 0, 0
    for c in cues:
        s0 = c.start_ms / 1000.0 + offset_sec
        e0 = c.end_ms / 1000.0 + offset_sec
        if e0 <= 0:
            before_start += 1
            continue
        inside_cut = any((s0 >= pb and e0 <= na) for (_, pb), (na, _) in zip(segs, segs[1:]))
        if inside_cut or (e0 <= segs[0][0] and segs[0][0] > 0) or s0 >= segs[-1][1]:
            dropped += 1
            continue
        ns, ne = map_time(max(s0, 0.0), segs), map_time(e0, segs)
        if ne - ns < 0.05:
            dropped += 1
            continue
        n = copy.copy(c)
        n.start_ms, n.end_ms = int(round(ns * 1000)), int(round(ne * 1000))
        kept.append(n)
    kept.sort(key=lambda c: (c.start_ms, c.end_ms))
    # resolve overlaps: shorten the earlier cue, but never below min_dur_ms; otherwise push the later cue start
    out: list = []
    for c in kept:
        if out:
            prev = out[-1]
            if prev.end_ms + min_gap_ms > c.start_ms:
                clamped += 1
                target_end = c.start_ms - min_gap_ms
                if target_end - prev.start_ms >= max(min_dur_ms, 50):
                    prev.end_ms = target_end
                else:
                    c.start_ms = prev.end_ms + min_gap_ms
                    if c.end_ms - c.start_ms < 50:
                        c.end_ms = c.start_ms + 50
        if c.end_ms > c.start_ms:
            out.append(c)
    # enforce minimum duration by extending into following gap when possible
    if min_dur_ms:
        for i, c in enumerate(out):
            if c.end_ms - c.start_ms < min_dur_ms:
                limit = (out[i + 1].start_ms - min_gap_ms) if i + 1 < len(out) else c.start_ms + min_dur_ms
                c.end_ms = max(c.end_ms, min(c.start_ms + min_dur_ms, limit))
    for i, c in enumerate(out, start=1):
        c.index = i
    return out, {"cues_in": len(cues), "cues_out": len(out), "dropped_in_removed_silence": dropped,
                 "dropped_before_start": before_start,
                 "overlaps_clamped_at_cuts": clamped, "subtitle_offset_sec": round(offset_sec, 3)}


# --------------------------------------------------------------------------- media helpers
def extract_embedded_subtitle(video: str, dst_srt: str, sub_index: int = 0) -> bool:
    p = _run([engine.FFMPEG, "-y", "-v", "error", "-i", video, "-map", f"0:s:{int(sub_index)}", "-c:s", "srt", dst_srt])
    return p.returncode == 0 and Path(dst_srt).is_file() and Path(dst_srt).stat().st_size > 0


def subtitle_streams(video: str) -> list[dict]:
    info = pipeline._probe_json(video)
    return [{"index": s.get("index"), "codec": s.get("codec_name"),
             "language": (s.get("tags") or {}).get("language")}
            for s in info.get("streams", []) if s.get("codec_type") == "subtitle"]


def normalize_audio_to_wav(src_audio: str, dst_wav: str, preset: str, voice_cleanup: bool) -> dict:
    """Run the proven engine.normalize on an audio file and convert its output to float WAV."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix=".sqc_norm_", dir=str(Path(dst_wav).parent)))
    try:
        res = engine.normalize(src_audio, preset, str(tmp), analysis=None, track=0, voice_cleanup=voice_cleanup)
        if res.get("skipped"):
            return res
        produced = Path(res["output_path"])
        p = _run([engine.FFMPEG, "-y", "-v", "error", "-i", str(produced), "-map", "0:a:0", "-vn",
                  "-c:a", "pcm_f32le", dst_wav])
        if p.returncode != 0:
            raise engine.MediaError("normalized audio conversion failed")
        res = dict(res)
        res.pop("after", None)
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


MP4_COPY_CODECS = {"h264", "hevc", "mpeg4", "av1", "vp9", "h263", "mjpeg"}
EDGE_FADE_SEC = 0.015


def render_delivery(video: str, audio: str, out_mp4: str, segs: list[tuple[float, float]] | None,
                    subtitle_srt: str | None, crf: int = 18, preset_x264: str = "medium",
                    subtitle_language: str | None = None) -> dict:
    """Write the delivery MP4.

    segs=None -> video stream copy when the codec can go into MP4, otherwise re-encode with libx264.
    segs     -> cut video AND audio (same source timeline) to segs and re-encode.
    'audio' must be on the SOURCE timeline (not pre-trimmed).
    """
    src_codec = (pipeline.media_streams(video).get("video_codec") or "").lower()
    cmd = [engine.FFMPEG, "-y", "-v", "error", "-i", video, "-i", audio]
    if subtitle_srt:
        cmd += ["-i", subtitle_srt]
    reason = None
    if segs is None and src_codec in MP4_COPY_CODECS:
        cmd += ["-map", "0:V:0", "-map", "1:a:0", "-c:v", "copy"]
        if src_codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        reencoded = False
    elif segs is None:
        cmd += ["-map", "0:V:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", preset_x264, "-crf", str(int(crf)),
                "-pix_fmt", "yuv420p"]
        reencoded, reason = True, f"source video codec '{src_codec}' cannot be stream-copied into MP4"
    else:
        if len(segs) > MAX_CUT_SEGMENTS:
            raise pipeline.PipelineError("too_many_silence_cuts",
                                         f"Silence trimming would create {len(segs)} segments (limit {MAX_CUT_SEGMENTS}).",
                                         "Increase min_silence_sec or lower silence_threshold_db, or set trim_silence=false.")
        parts, labels = [], []
        for i, (a, b2) in enumerate(segs):
            parts.append(f"[0:V:0]trim=start={a:.6f}:end={b2:.6f},setpts=PTS-STARTPTS[v{i}]")
            d = max(0.0, b2 - a)
            fade = min(EDGE_FADE_SEC, d / 4)
            parts.append(f"[1:a:0]atrim=start={a:.6f}:end={b2:.6f},asetpts=PTS-STARTPTS,"
                         f"afade=t=in:st=0:d={fade:.4f},afade=t=out:st={max(0.0, d - fade):.4f}:d={fade:.4f}[a{i}]")
            labels.append(f"[v{i}][a{i}]")
        parts.append("".join(labels) + f"concat=n={len(segs)}:v=1:a=1[vc][ac]")
        parts.append("[vc]format=yuv420p[vo]")
        cmd += ["-filter_complex", ";".join(parts), "-map", "[vo]", "-map", "[ac]",
                "-c:v", "libx264", "-preset", preset_x264, "-crf", str(int(crf)), "-fps_mode", "vfr"]
        reencoded, reason = True, "silence cuts"
    if subtitle_srt:
        lang = subtitle_language if subtitle_language and subtitle_language.isalpha() and len(subtitle_language) <= 3 else "und"
        cmd += ["-map", "2:s:0", "-c:s", "mov_text",
                "-metadata:s:s:0", f"language={lang}", "-disposition:s:0", "default"]
    cmd += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out_mp4]
    p = _run(cmd)
    if p.returncode != 0:
        raise pipeline.PipelineError("delivery_render_failed", "FFmpeg could not write the delivery MP4.",
                                     "Detail: " + _err_tail(p))
    return {"video_reencoded": reencoded, "video_encoder": "libx264" if reencoded else "copy",
            "reencode_reason": reason, "source_video_codec": src_codec, "segments": len(segs) if segs else 1}


def stream_summary(path: str) -> dict:
    info = pipeline._probe_json(path)
    out = {"video": [], "audio": [], "subtitle": []}
    for s in info.get("streams", []):
        t = s.get("codec_type")
        if t in out:
            d = {"codec": s.get("codec_name")}
            if t == "video":
                d.update({"width": s.get("width"), "height": s.get("height")})
            if t == "audio":
                d.update({"channels": s.get("channels"), "sample_rate": s.get("sample_rate")})
            out[t].append(d)
    out["duration_sec"] = round(pipeline._f((info.get("format") or {}).get("duration")), 3)
    return out


# --------------------------------------------------------------------------- QC report (성적서)
def _fmt(v: Any, unit: str = "") -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return html.escape(f"{v:.2f}{unit}")
    return html.escape(f"{v}{unit}")


def write_reports(report: dict, json_path: Path, html_path: Path, lang: str = "ko") -> None:
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ko = lang != "en"
    T = {
        "title": "납품 영상 QC 성적서" if ko else "Delivery Video QC Report",
        "item": "항목" if ko else "Item", "before": "보정 전" if ko else "Before", "after": "보정 후" if ko else "After",
        "verdict": "판정" if ko else "Verdict",
    }
    b, a = report["audio"]["before"], report["audio"]["after"]
    rows = [
        ("Integrated loudness (LUFS)", b.get("integrated_lufs"), a.get("integrated_lufs")),
        ("True Peak (dBTP)", b.get("true_peak_dbtp"), a.get("true_peak_dbtp")),
        ("LRA (LU)", b.get("lra_lu"), a.get("lra_lu")),
        ("Noise floor (dB)", b.get("noise_floor_db"), a.get("noise_floor_db")),
        ("Clipping events", b.get("clip_event_count"), a.get("clip_event_count")),
        ("QC score", b.get("score"), a.get("score")),
    ]
    trs = "\n".join(f"<tr><td>{html.escape(n)}</td><td>{_fmt(x)}</td><td>{_fmt(y)}</td></tr>" for n, x, y in rows)
    verdict = report["verdict"]
    color = {"PASS": "#1a7f37", "WARN": "#9a6700", "FAIL": "#cf222e"}.get(verdict, "#333")
    sil = report.get("silence_trim") or {}
    sub = report.get("subtitles") or {}

    def yn(v):
        if v is None:
            return "-"
        if isinstance(v, bool):
            return ("예" if v else "아니오") if ko else ("yes" if v else "no")
        return html.escape(str(v))

    def kv_table(pairs):
        return "<table>" + "".join(f"<tr><th style='width:38%'>{html.escape(k)}</th><td>{yn(v)}</td></tr>"
                                   for k, v in pairs) + "</table>"

    sil_html = kv_table([
        ("무음 정리 사용" if ko else "Silence trim enabled", sil.get("enabled")),
        ("실제 컷 발생" if ko else "Cuts applied", sil.get("changed")),
        ("제거된 시간" if ko else "Removed", f"{sil.get('trimmed_sec') or 0} s"),
        ("정리 구간 수" if ko else "Regions", sil.get("region_count") or 0),
        ("영상 재인코딩" if ko else "Video re-encoded", sil.get("video_reencoded")),
    ])
    if sub.get("source"):
        rt = sub.get("retiming") or {}
        src_label = {"file": "외부 자막 파일" if ko else "external file",
                     "embedded": "영상 내장 자막" if ko else "embedded track"}.get(sub.get("source"), sub.get("source"))
        sub_html = kv_table([
            ("자막 출처" if ko else "Subtitle source", src_label),
            ("검사 프로필" if ko else "Profile", sub.get("profile")),
            ("보정 전 판정" if ko else "Verdict before", sub.get("verdict_before")),
            ("자동 보정 후 판정" if ko else "Verdict after repair", sub.get("verdict_after_fix")),
            ("납품 자막 판정" if ko else "Verdict delivered", sub.get("verdict_after")),
            ("납품 자막 큐 수" if ko else "Delivered cues", sub.get("cue_count_delivery")),
            ("무음 컷으로 삭제된 큐" if ko else "Cues dropped in removed silence", rt.get("dropped_in_removed_silence")),
            ("읽지 못해 제외된 블록" if ko else "Unparsable blocks skipped", sub.get("unparsed_blocks") or 0),
            ("MP4 내장(mov_text)" if ko else "Embedded in MP4 (mov_text)", sub.get("embedded_in_mp4")),
        ])
        if sub.get("issues_after"):
            sub_html += "<p class='meta'>" + ("남은 자막 경고: " if ko else "Remaining subtitle issues: ") + \
                html.escape(", ".join(f"{k} x{v}" for k, v in sub["issues_after"].items())) + "</p>"
    else:
        sub_html = "<p>" + ("자막 없음 (영상만 납품본 생성)" if ko else "No subtitles (video-only delivery)") + "</p>"
    checks = "".join(
        f"<tr><td>{html.escape(c['check'])}</td><td>{html.escape(str(c['result']))}</td>"
        f"<td class='{'ok' if c['ok'] else 'bad'}'>{'OK' if c['ok'] else 'CHECK'}</td></tr>"
        for c in report["checks"])
    issues = "".join(f"<li>[{html.escape(str(i.get('severity')))}] {html.escape(str(i.get('message_ko') if ko else i.get('message_en')))}</li>"
                     for i in report["audio"].get("remaining_issues", [])) or f"<li>{'없음' if ko else 'none'}</li>"
    doc = f"""<!doctype html>
<html lang="{'ko' if ko else 'en'}"><head><meta charset="utf-8"><title>{T['title']}</title>
<style>
body{{font-family:-apple-system,'Malgun Gothic','Noto Sans KR',sans-serif;max-width:860px;margin:32px auto;color:#1f2328;padding:0 16px}}
h1{{font-size:22px;border-bottom:2px solid #1f2328;padding-bottom:8px}} h2{{font-size:16px;margin-top:28px}}
table{{border-collapse:collapse;width:100%;font-size:14px}} td,th{{border:1px solid #d0d7de;padding:6px 10px;text-align:left}}
th{{background:#f6f8fa}} .verdict{{display:inline-block;padding:4px 14px;border-radius:6px;color:#fff;font-weight:700;background:{color}}}
.ok{{color:#1a7f37;font-weight:600}} .bad{{color:#cf222e;font-weight:600}} .meta{{color:#57606a;font-size:13px}}
</style></head><body>
<h1>{T['title']}</h1>
<p><span class="verdict">{html.escape(verdict)}</span> &nbsp; <span class="meta">{html.escape(report['generated_at'])} · Sound QC MCP {html.escape(report['tool_version'])}</span></p>
<table>
<tr><th>{'원본' if ko else 'Source'}</th><td>{html.escape(report['source']['file'])}</td></tr>
<tr><th>{'납품 파일' if ko else 'Delivery file'}</th><td>{html.escape(report['delivery']['file'])}</td></tr>
<tr><th>{'프리셋' if ko else 'Preset'}</th><td>{html.escape(report['preset'])} ({'목표' if ko else 'target'} {report['preset_targets']['target_lufs']} LUFS, TP ≤ {report['preset_targets']['true_peak_max_dbtp']} dBTP)</td></tr>
<tr><th>{'길이' if ko else 'Duration'}</th><td>{_fmt(report['source']['duration_sec'], ' s')} → {_fmt(report['delivery']['duration_sec'], ' s')}</td></tr>
<tr><th>SHA-256 ({'납품' if ko else 'delivery'})</th><td style="font-family:monospace;font-size:12px">{html.escape(report['delivery']['sha256'])}</td></tr>
</table>
<h2>{'오디오 측정' if ko else 'Audio measurements'}</h2>
<table><tr><th>{T['item']}</th><th>{T['before']}</th><th>{T['after']}</th></tr>
{trs}
</table>
<h2>{'무음 정리' if ko else 'Silence trimming'}</h2>
{sil_html}
<h2>{'자막' if ko else 'Subtitles'}</h2>
{sub_html}
<h2>{'검사 항목' if ko else 'Checks'}</h2>
<table><tr><th>{'검사' if ko else 'Check'}</th><th>{'결과' if ko else 'Result'}</th><th>{T['verdict']}</th></tr>{checks}</table>
<h2>{'남은 오디오 이슈' if ko else 'Remaining audio issues'}</h2>
<ul>{issues}</ul>
<p class="meta">{'이 성적서는 자동 측정 결과이며 원본 파일은 변경되지 않았습니다.' if ko else 'Automatically measured; the source file was not modified.'}</p>
</body></html>
"""
    html_path.write_text(doc, encoding="utf-8")


def stream_durations(path: str) -> dict:
    """Durations of the first video and audio streams in seconds (None if unknown)."""
    info = pipeline._probe_json(path)
    out: dict = {"video": None, "audio": None}
    fmt = pipeline._f((info.get("format") or {}).get("duration")) or None
    for st in info.get("streams", []):
        t = st.get("codec_type")
        if t in out and out[t] is None:
            if t == "video" and (st.get("disposition") or {}).get("attached_pic"):
                continue
            d = pipeline._f(st.get("duration")) or None
            out[t] = round(d, 3) if d else (round(fmt, 3) if fmt else None)
    return out
