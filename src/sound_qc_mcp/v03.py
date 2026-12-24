"""v0.3.0 optional subtitle toolset + deliver_video_master orchestration.

Subtitle QA / repair / conversion come from the vendored subsync-gate engine (sound_qc_mcp.subtitle).
Subtitle tools are exposed only when the subtitle toolset is enabled
(--toolsets audio,subtitle or SOUND_QC_TOOLSETS=audio,subtitle), so the default tool list stays small.
"""
from __future__ import annotations

import datetime as _dt
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import __version__, delivery, engine, pipeline, server as S
from .subtitle import auditor as sub_auditor
from .subtitle import codecs as sub_codecs
from .subtitle import fixer as sub_fixer
from .subtitle.models import resolve_profile
from .subtitle.security import SubsyncSecurityError, validate_input_path

SCHEMA_VERSION = "1.0"
TOOLSETS = ("audio", "subtitle")
DEFAULT_TOOLSETS = ("audio",)
SUBTITLE_TOOL_NAMES = ("subtitle_inspect", "subtitle_audit", "subtitle_fix", "subtitle_convert", "subtitle_diff_sync")
SUB_PROFILES = ("youtube", "netflix_ko", "netflix_en", "shorts", "bbc", "custom")


def parse_toolsets(value: str | None) -> tuple[str, ...]:
    if value is None or not str(value).strip():
        return DEFAULT_TOOLSETS
    items = [x.strip().lower() for x in str(value).replace(";", ",").split(",") if x.strip()]
    if "all" in items:
        return TOOLSETS
    bad = [x for x in items if x not in TOOLSETS]
    if bad:
        raise ValueError(f"unknown toolset(s): {', '.join(bad)}; valid: {', '.join(TOOLSETS)}, all")
    out = ["audio"] + [x for x in items if x != "audio"]
    return tuple(dict.fromkeys(out))


# --------------------------------------------------------------------------- subtitle tool wrappers
def _sub_wrap(tool: str, res: dict, next_ok: str) -> dict:
    out = dict(res or {})
    out["schema_version"] = SCHEMA_VERSION
    out["tool"] = tool
    err = out.get("error")
    failed = out.get("ok", True) is False or out.get("status") == "error" or bool(err)
    if failed:
        out["ok"] = False
        if isinstance(err, dict):
            out["error_detail"] = err
            out["error"] = err.get("code") or "subtitle_error"
            out.setdefault("message", err.get("message"))
            if err.get("hint"):
                out.setdefault("hint", err.get("hint"))
        out["error_code"] = out.get("error")
        if not out.get("hint"):
            out["hint"] = "Fix the input described in error/message and retry."
        out["next_step"] = out.get("hint")
    else:
        out.setdefault("ok", True)
        out.setdefault("next_step", next_ok)
    return S._jsonable(out)


def _guard_path(p: Any, name: str = "path") -> None:
    if not isinstance(p, str) or not p.strip():
        raise S.ToolInputError("invalid_path", f"{name} is empty.", "Pass the absolute path of a local subtitle file.")
    if len(p) > S.MAX_PATH_LEN or "\x00" in p:
        raise S.ToolInputError("invalid_path", f"{name} is invalid.")


def _abspath_lexical(p: str) -> str:
    """Relative subtitle paths are resolved against the cwd lexically (like the audio tools accept relative
    paths). '..' is collapsed with os.path.normpath WITHOUT following symlinks, so the vendored symlink and
    allow-list checks still see every remaining component."""
    if not isinstance(p, str) or not p.strip() or "\x00" in p or "://" in p:
        return p
    if re.match(r"^[A-Za-z]:(?![\\/])", p):
        return p  # drive-relative path: leave for the validator to reject
    q = p if os.path.isabs(p) else os.path.join(os.getcwd(), p)
    q = os.path.normpath(q)
    return q


def _sub_call(tool: str, fn, next_ok: str, **kw) -> dict:
    try:
        for k in ("path", "source_path", "target_path", "media_path", "output_path"):
            if kw.get(k) is not None:
                _guard_path(kw[k], k)
                kw[k] = _abspath_lexical(kw[k])
        return _sub_wrap(tool, fn(**kw), next_ok)
    except Exception as e:
        return _sub_wrap(tool, S._err(e), "")


def do_subtitle_inspect(path: str, media_path: str | None = None, sample_cues: int = 5,
                        include_styles: bool = True) -> dict:
    return _sub_call("subtitle_inspect", sub_auditor.inspect_subtitle,
                     "Run subtitle_audit to get a PASS/WARN/FAIL verdict against a profile.",
                     path=path, media_path=media_path, sample_cues=sample_cues, include_styles=include_styles)


def do_subtitle_audit(path: str, profile: str = "youtube", media_path: str | None = None,
                      overrides: dict | None = None, strict: bool = False, max_issues: int = 100) -> dict:
    return _sub_call("subtitle_audit", sub_auditor.audit_subtitle,
                     "If the verdict is not PASS, run subtitle_fix (dry_run=true first) and audit again.",
                     path=path, profile=profile, media_path=media_path, overrides=overrides, strict=strict,
                     max_issues=max_issues)


def do_subtitle_fix(path: str, output_path: str | None = None, allow_overwrite: bool = False, dry_run: bool = False,
                    profile: str = "youtube", operations: dict | None = None, target_encoding: str = "utf-8",
                    target_line_ending: str = "lf") -> dict:
    return _sub_call("subtitle_fix", sub_fixer.fix_subtitle,
                     "Check audit_after; use the fixed file, or deliver_video_master to merge it into a video.",
                     path=path, output_path=output_path, allow_overwrite=allow_overwrite, dry_run=dry_run,
                     profile=profile, operations=operations, target_encoding=target_encoding,
                     target_line_ending=target_line_ending)


def do_subtitle_convert(path: str, target_format: str, output_path: str | None = None, allow_overwrite: bool = False,
                        preserve_styling: bool = True, ass_style_preset: dict | None = None,
                        target_encoding: str = "utf-8", target_line_ending: str = "lf") -> dict:
    return _sub_call("subtitle_convert", sub_fixer.convert_subtitle,
                     "Check roundtrip verification; use the converted file.",
                     path=path, target_format=target_format, output_path=output_path, allow_overwrite=allow_overwrite,
                     preserve_styling=preserve_styling, ass_style_preset=ass_style_preset,
                     target_encoding=target_encoding, target_line_ending=target_line_ending)


def do_subtitle_diff_sync(source_path: str, target_path: str, max_drift_ms: int = 100, max_cps_ratio: float = 1.6,
                          check_exact_cue_count: bool = True, max_mismatches: int = 100) -> dict:
    return _sub_call("subtitle_diff_sync", sub_auditor.diff_sync_subtitles,
                     "If drift exceeds the limit, shift the target with subtitle_fix operations={'shift_ms': ...}.",
                     source_path=source_path, target_path=target_path, max_drift_ms=max_drift_ms,
                     max_cps_ratio=max_cps_ratio, check_exact_cue_count=check_exact_cue_count,
                     max_mismatches=max_mismatches)


# --------------------------------------------------------------------------- deliver_video_master
def _resolve_subtitle(subtitle_path: str) -> Path:
    _guard_path(subtitle_path, "subtitle_path")
    try:
        return validate_input_path(_abspath_lexical(subtitle_path))
    except SubsyncSecurityError as e:
        code = {"SUB_SEC_NOT_FOUND": "subtitle_not_found", "SUB_SEC_OUTSIDE_ALLOWED_DIRS": "path_not_allowed",
                "SUB_SEC_DISALLOWED_EXT": "unsupported_subtitle_format"}.get(e.code, "invalid_subtitle")
        raise S.ToolInputError(code, f"subtitle_path: {e.message}",
                               e.hint or "Pass an .srt, .vtt or .ass file, or omit subtitle_path.")


def _audit_summary(doc, profile: str) -> dict:
    cfg = resolve_profile(profile)
    a = sub_auditor.audit_document(doc, cfg, strict=False, max_issues=200)
    issues = a.get("issues") or []
    counts: dict[str, int] = {}
    for i in issues:
        k = str(i.get("code"))
        counts[k] = counts.get(k, 0) + 1
    return {"verdict": (a.get("gate") or {}).get("verdict") or a.get("status"), "issue_count": len(issues), "issue_codes": counts,
            "cue_count": len(doc.cues)}


def _write_srt(doc_cues, path: Path) -> None:
    path.write_bytes(sub_codecs.serialize_subtitles(doc_cues, "srt"))


def do_deliver_video_master(
    video_path: str,
    subtitle_path: str | None = None,
    preset: str = "youtube",
    subtitle_profile: str | None = None,
    trim_silence: bool = True,
    voice_cleanup: bool = False,
    silence_threshold_db: float = -40.0,
    min_silence_sec: float = 1.5,
    subtitle_offset_sec: float = 0.0,
    fix_subtitles: bool = True,
    embed_subtitles: bool = True,
    use_embedded_subtitles: bool = True,
    audio_track: int = 0,
    output_dir: str | None = None,
    crf: int = 18,
    report_language: str = "ko",
) -> dict:
    tmp = None
    created: list[Path] = []
    try:
        src = S.resolve_input(video_path)
        S._check_preset(preset)
        S._check_track(audio_track)
        sub_profile = subtitle_profile or "youtube"
        if sub_profile not in SUB_PROFILES:
            raise S.ToolInputError("unknown_subtitle_profile", f"Unknown subtitle_profile '{sub_profile}'.",
                                   "Use one of: " + ", ".join(SUB_PROFILES))
        thr, min_sil = S._check_silence_params(silence_threshold_db, min_silence_sec)
        try:
            crf = int(crf)
        except (TypeError, ValueError):
            raise S.ToolInputError("invalid_parameter", "crf must be an integer.")
        if not 0 <= crf <= 51:
            raise S.ToolInputError("invalid_parameter", "crf must be between 0 and 51 (default 18).")
        try:
            sub_off = float(subtitle_offset_sec or 0.0)
        except (TypeError, ValueError):
            raise S.ToolInputError("invalid_parameter", "subtitle_offset_sec must be a number.")
        if not math.isfinite(sub_off) or abs(sub_off) > 3600:
            raise S.ToolInputError("invalid_parameter", "subtitle_offset_sec must be a finite number within +/-3600 s.")
        meta = engine.probe(str(src))
        if meta.get("media_type") != "video":
            raise S.ToolInputError("not_a_video", "deliver_video_master needs a video file.",
                                   "For audio-only files use sound_qc_fix (trim_silence optional).")
        streams = pipeline.media_streams(str(src))
        if not streams["audio_streams"]:
            raise S.ToolInputError("no_audio_track", "The video has no audio track.")
        if audio_track >= streams["audio_streams"]:
            raise S.ToolInputError("invalid_track", f"audio_track {audio_track} does not exist.")
        pipeline.check_duration_limit(str(src))
        out_dir = S.resolve_output_dir(src, output_dir)
        S._check_disk_space(out_dir, src)
        sub_src = _resolve_subtitle(subtitle_path) if subtitle_path else None

        tmp = Path(tempfile.mkdtemp(prefix=".sqc_", dir=out_dir))
        stem = S._safe_stem(src)
        before = engine.analyze(str(src), preset, audio_track)

        # 1) audio: extract -> optional silence plan -> normalize
        raw = tmp / "audio.wav"
        pipeline.extract_audio_track(str(src), str(raw), audio_track)
        work = raw
        trim_info: dict[str, Any] = {"enabled": bool(trim_silence), "changed": False}
        segs = None
        src_dur = float(streams.get("duration") or before.get("duration_sec") or 0.0)
        if trim_silence:
            sr = _sr_of(raw)
            x = pipeline._decode_track(str(raw), sr, 0)
            if x.size == 0:
                raise engine.MediaError("audio decode failed")
            plan = pipeline.plan_silence_trim(x, sr, thr, min_sil)
            audio_dur = x.shape[0] / sr
            kept = sum(b - a for a, b in plan["keep"]) / sr
            if kept < pipeline.MIN_REMAIN_SEC <= audio_dur:
                raise pipeline.PipelineError("excessive_silence_trim",
                                             f"Silence trimming would leave only {kept:.2f} s of audio.",
                                             "Lower silence_threshold_db (e.g. -50) or increase min_silence_sec, or set trim_silence=false.")
            changed = bool(plan["regions"]) and kept < audio_dur
            trim_info = {"enabled": True, "changed": changed,
                         "duration_before_sec": round(src_dur or audio_dur, 3),
                         "duration_after_sec": None, "trimmed_sec": None,
                         "regions": plan["regions"][:50], "region_count": len(plan["regions"]),
                         "threshold_db_used": round(float(plan["threshold_db"]), 2)}
            if changed:
                segs = delivery.keep_segments_sec(plan["keep"], sr, max(src_dur, audio_dur))
                trim_info["duration_after_sec"] = round(delivery.output_duration(segs), 3)
                trim_info["trimmed_sec"] = round(max(0.0, (src_dur or audio_dur) - delivery.output_duration(segs)), 3)
            else:
                trim_info["duration_after_sec"] = round(src_dur or audio_dur, 3)
                trim_info["trimmed_sec"] = 0.0
        # normalize the UNTRIMMED audio: render_delivery cuts video and audio on the same source timeline
        norm = tmp / "norm.wav"
        nres = delivery.normalize_audio_to_wav(str(work), str(norm), preset, bool(voice_cleanup))
        if nres.get("skipped"):
            raise S.ToolInputError("skipped", "The audio is silent or shorter than 0.4 s, so no delivery master was made.")

        # 2) subtitles: external file > embedded text track > none
        sub_info: dict[str, Any] = {"source": None}
        fixed_doc_cues = None
        emb = delivery.subtitle_streams(str(src))
        if sub_src is None and use_embedded_subtitles:
            txt = [(i, s) for i, s in enumerate(emb) if s["codec"] in delivery.TEXT_SUB_CODECS]
            if txt:
                ex = tmp / "embedded.srt"
                if delivery.extract_embedded_subtitle(str(src), str(ex), txt[0][0]):
                    sub_src = ex
                    sub_info["source"] = "embedded"
                    sub_lang = txt[0][1].get("language")
            elif emb:
                sub_info["note"] = "embedded subtitles are bitmap/unsupported and were not used"
        elif sub_src is not None:
            sub_info["source"] = "file"
        sidecar_fixed = None
        if "sub_lang" not in locals():
            sub_lang = None
        fix_failed = False
        if sub_src is not None:
            doc = sub_codecs.parse_subtitle_file(sub_src)
            sub_info["profile"] = sub_profile
            sub_info["input_format"] = doc.format
            b = _audit_summary(doc, sub_profile)
            sub_info["verdict_before"] = b["verdict"]
            sub_info["issues_before"] = b["issue_codes"]
            work_sub = sub_src
            if fix_subtitles:
                fx = tmp / ("fix" + sub_src.suffix.lower())
                fres = sub_fixer.fix_subtitle(path=str(sub_src), output_path=str(fx), profile=sub_profile,
                                              operations={"wrap_lines": True, "clamp_duration": True})
                if fx.is_file():
                    work_sub = fx
                    sub_info["fix_changes"] = fres.get("changes") or fres.get("summary")
                else:
                    err = fres.get("error") if isinstance(fres, dict) else None
                    sub_info["fix_note"] = "subtitle repair did not write output; original timing/text used" + \
                        (f" ({err.get('code') if isinstance(err, dict) else err})" if err else "")
                    fix_failed = True
            fdoc = sub_codecs.parse_subtitle_file(work_sub)
            a = _audit_summary(fdoc, sub_profile)
            sub_info["verdict_after_fix"] = a["verdict"]
            fixed_doc_cues = fdoc.cues

        # 3) render
        base = _unique_base(out_dir, stem, f"_{preset}_delivery", [src] + ([sub_src] if sub_src else []))
        final_video = out_dir / f"{base}.mp4"
        tmp_video = tmp / "delivery.mp4"
        mux_srt = None
        retimed = None
        tmp_sidecar = None
        if fixed_doc_cues is not None:
            timeline = segs if segs else [(0.0, max(src_dur, 1e9))]
            prof = resolve_profile(sub_profile)
            retimed, rinfo = delivery.remap_cues(fixed_doc_cues, timeline, sub_off,
                                                 min_gap_ms=int(getattr(prof, "min_gap_ms", 0) or 0),
                                                 min_dur_ms=int(getattr(prof, "min_duration_ms", 0) or 0))
            sub_info["retiming"] = rinfo
            sidecar_fixed = out_dir / f"{base}.srt"
            tmp_sidecar = tmp / "delivery.srt"
            _write_srt(retimed, tmp_sidecar)
            if embed_subtitles and retimed:
                mux_srt = str(tmp_sidecar)
            elif embed_subtitles:
                sub_info["embed_skipped_reason"] = "no_cues_remaining"
        rinfo2 = delivery.render_delivery(str(src), str(norm), str(tmp_video), segs, mux_srt, crf=crf,
                                          subtitle_language=sub_lang)
        trim_info["video_reencoded"] = rinfo2["video_reencoded"]

        # 4) verify (move the rendered file to its final name first)
        os.replace(tmp_video, final_video)
        created.append(final_video)
        after = engine.analyze(str(final_video), preset, 0)
        out_streams = delivery.stream_summary(str(final_video))
        exp_dur = delivery.output_duration(segs) if segs else src_dur
        dur_ok = abs((out_streams["duration_sec"] or 0) - exp_dur) <= 0.25
        st = delivery.stream_durations(str(final_video))
        av_ok = bool(out_streams["video"]) and bool(out_streams["audio"]) and \
            (st.get("audio") is None or st.get("video") is None or abs(st["audio"] - st["video"]) <= 0.25)
        mb, ma = S._metrics(before), S._metrics(after)
        P0 = engine.PRESETS[preset]
        ai, tp = ma.get("integrated_lufs"), ma.get("true_peak_dbtp")
        loud_ok = ai is not None and abs(ai - P0["target_lufs"]) <= P0["tol"] + 0.1 and \
            tp is not None and tp <= P0["tp_max"] + 0.3
        checks = [
            {"check": "audio_loudness_preset", "result": f"{ma.get('integrated_lufs')} LUFS / TP {ma.get('true_peak_dbtp')} dBTP",
             "ok": loud_ok},
            {"check": "audio_qc_passes_spec", "result": f"score {ma.get('score')}", "ok": S._passes(after)},
            {"check": "duration_matches_edit_plan", "result": f"{out_streams['duration_sec']} s (expected {exp_dur:.3f} s)",
             "ok": dur_ok},
            {"check": "audio_video_same_length",
             "result": f"video {st.get('video')} s / audio {st.get('audio')} s", "ok": av_ok},
            {"check": "video_stream", "result": (("re-encoded libx264 (" + str(rinfo2.get("reencode_reason")) + ")")
                                                 if rinfo2["video_reencoded"] else "stream copy (lossless)"),
             "ok": bool(out_streams["video"])},
        ]
        if fixed_doc_cues is not None and fix_failed:
            checks.append({"check": "subtitle_repair_ran", "result": sub_info.get("fix_note"), "ok": False})
        if sidecar_fixed is not None:
            rdoc = sub_codecs.parse_subtitle_file(tmp_sidecar)
            ra = _audit_summary(rdoc, sub_profile)
            sub_info["verdict_after"] = ra["verdict"]
            sub_info["issues_after"] = ra["issue_codes"]
            sub_info["cue_count_delivery"] = len(rdoc.cues)
            last_end = max((c.end_ms for c in rdoc.cues), default=0) / 1000.0
            sub_info["last_cue_end_sec"] = round(last_end, 3)
            within = last_end <= (out_streams["duration_sec"] or 0) + 0.5
            sub_info["sidecar_srt"] = str(sidecar_fixed)
            sub_info["embedded_in_mp4"] = bool(mux_srt) and bool(out_streams["subtitle"])
            unparsed = [i for i in doc.parse_issues if i.severity == "error"]
            sub_info["unparsed_blocks"] = len(unparsed)
            checks.append({"check": "subtitle_qa", "result": f"{ra['verdict']} ({ra['issue_count']} issues)",
                           "ok": ra["verdict"] == "PASS"})
            if unparsed:
                checks.append({"check": "subtitle_source_readable",
                               "result": f"{len(unparsed)} block(s) could not be parsed and were skipped", "ok": False})
            if rinfo.get("dropped_in_removed_silence"):
                checks.append({"check": "subtitle_cues_kept_after_cuts",
                               "result": f"{rinfo['dropped_in_removed_silence']} cue(s) fell inside removed silence",
                               "ok": False})
            if rinfo.get("dropped_before_start"):
                checks.append({"check": "subtitle_cues_after_zero",
                               "result": f"{rinfo['dropped_before_start']} cue(s) ended before 0 s after applying subtitle_offset_sec",
                               "ok": False})
            if not retimed:
                checks.append({"check": "subtitle_cues_remaining", "result": "no subtitle cues remain", "ok": False})
            checks.append({"check": "subtitles_within_duration", "result": f"last cue ends {last_end:.3f} s", "ok": within})
            if embed_subtitles and not retimed:
                checks.append({"check": "subtitles_embedded", "result": "skipped: no cues remaining", "ok": False})
            elif mux_srt:
                checks.append({"check": "subtitles_embedded", "result": ", ".join(s["codec"] for s in out_streams["subtitle"]) or "none",
                               "ok": bool(out_streams["subtitle"])})
        if not loud_ok or not dur_ok or not av_ok:
            verdict = "FAIL"
        elif all(c["ok"] for c in checks):
            verdict = "PASS"
        else:
            verdict = "WARN"

        P = engine.PRESETS[preset]
        report = {
            "schema_version": SCHEMA_VERSION,
            "report_type": "delivery_video_master_qc",
            "tool_version": __version__,
            "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "verdict": verdict,
            "preset": preset,
            "preset_targets": {"target_lufs": P["target_lufs"], "tolerance_lu": P["tol"], "true_peak_max_dbtp": P["tp_max"]},
            "source": {"file": str(src), "sha256": pipeline.file_sha256(src), "duration_sec": round(src_dur, 3),
                       "video_codec": streams.get("video_codec"),
                       "resolution": f"{streams.get('width')}x{streams.get('height')}" if streams.get("width") else None,
                       "subtitle_streams": emb},
            "delivery": {"file": str(final_video), "sha256": pipeline.file_sha256(final_video),
                         "duration_sec": out_streams["duration_sec"], "streams": out_streams,
                         "render": rinfo2},
            "audio": {"before": mb, "after": ma, "delta": S._delta(mb, ma), "voice_cleanup": bool(voice_cleanup),
                      "normalization_mode": nres.get("mode"),
                      "remaining_issues": [{"issue_type": i.get("type") or i.get("issue_type"), "severity": i.get("severity"),
                                            "message_en": i.get("message_en"), "message_ko": i.get("message_ko")}
                                           for i in after.get("issues", []) if i.get("severity") in ("warning", "error")]},
            "silence_trim": {k: trim_info.get(k) for k in ("enabled", "changed", "trimmed_sec", "region_count",
                                                           "duration_before_sec", "duration_after_sec",
                                                           "threshold_db_used", "video_reencoded")}
                            | ({"regions": trim_info.get("regions")} if trim_info.get("regions") else {}),
            "subtitles": sub_info,
            "checks": checks,
            "original_preserved": True,
        }
        rj = out_dir / f"{base}_qc_report.json"
        rh = out_dir / f"{base}_qc_report.html"
        delivery.write_reports(report, tmp / "report.json", tmp / "report.html", report_language)
        if tmp_sidecar is not None:
            os.replace(tmp_sidecar, sidecar_fixed)
            created.append(sidecar_fixed)
        os.replace(tmp / "report.json", rj)
        created.append(rj)
        os.replace(tmp / "report.html", rh)
        created.append(rh)
        result = {
            "ok": True, "schema_version": SCHEMA_VERSION, "verdict": verdict,
            "delivery_video": str(final_video),
            "subtitle_sidecar": str(sidecar_fixed) if sidecar_fixed else None,
            "qc_report_json": str(rj), "qc_report_html": str(rh),
            "preset": preset, "audio": {"before": mb, "after": ma},
            "silence_trim": report["silence_trim"], "subtitles": sub_info, "checks": checks,
            "original_preserved": True,
            "next_step": {
                "PASS": "Delivery master and QC report are ready. Open qc_report_html to review, then deliver.",
                "WARN": "Delivery master written, but some checks need review (see checks / qc_report_html).",
                "FAIL": "Delivery master written but audio or duration checks failed; inspect checks and remaining issues.",
            }[verdict],
        }
        created.clear()
        return S._jsonable(result)
    except Exception as e:
        for p in created:
            try:
                Path(p).unlink()
            except OSError:
                pass
        if isinstance(e, S.ToolInputError) and e.code == "skipped":
            return {"ok": False, "schema_version": SCHEMA_VERSION, "error": "skipped", "message": e.message,
                    "hint": "Check that the video has audible sound.", "next_step": "Check that the video has audible sound."}
        pe = S._pipeline_err(e)
        out = pe if pe else S._err(e)
        out["schema_version"] = SCHEMA_VERSION
        out.setdefault("next_step", out.get("hint") or "Check the input paths and parameters, then retry.")
        return out
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def _sr_of(wav: Path) -> int:
    m = engine.probe(str(wav))
    try:
        sr = int(m.get("sample_rate") or 48000)
    except (TypeError, ValueError):
        sr = 48000
    return sr if 8000 <= sr <= 192000 else 48000


def _unique_base(out_dir: Path, stem: str, suffix: str, avoid: list[Path]) -> str:
    """Pick a base name so that <base>.mp4, <base>.srt, <base>_qc_report.json/.html are all free (no symlinks)."""
    avoid_r = set()
    for a in avoid:
        try:
            avoid_r.add(Path(a).resolve())
        except OSError:
            pass
    n = 1
    while True:
        base = f"{stem}{suffix}" + ("" if n == 1 else f"_{n}")
        cands = [out_dir / f"{base}.mp4", out_dir / f"{base}.srt",
                 out_dir / f"{base}_qc_report.json", out_dir / f"{base}_qc_report.html"]
        if not any(c.exists() or c.is_symlink() or c.resolve() in avoid_r for c in cands):
            return base
        n += 1
