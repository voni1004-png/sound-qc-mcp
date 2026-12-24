"""Core inspection, deterministic QA auditing, and translation sync diffing."""

from __future__ import annotations

import time
from collections import Counter
from typing import Any

from .codecs import has_unclosed_markup, parse_subtitle_file
from .metrics import (
    cue_cps,
    cue_max_cpl,
    is_unbalanced_two_line_wrap,
    percentile,
    visible_char_count,
    visible_lines,
)
from .models import AuditProfile, Cue, SubtitleDocument, resolve_profile
from .security import (
    SubsyncSecurityError,
    probe_media_duration_ms,
    sanitize_preview_text,
    validate_input_path,
)


def _security_error_response(tool: str, exc: SubsyncSecurityError, t0: float) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "tool": tool,
        "status": "error",
        "error": {
            "code": exc.code,
            "message": exc.message,
            "hint": exc.hint,
        },
        "gate": {
            "passed": False,
            "verdict": "FAIL",
            "reason": f"{exc.code}: {exc.message}",
        },
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def _collect_basic_stats(doc: SubtitleDocument, cpl_mode: str = "chars") -> dict[str, Any]:
    cues = doc.cues
    if not cues:
        return {
            "cue_count": 0,
            "first_start_ms": None,
            "last_end_ms": None,
            "total_subtitle_duration_ms": 0,
            "cps": {"min": 0.0, "avg": 0.0, "p95": 0.0, "max": 0.0},
            "cpl": {"min": 0, "avg": 0.0, "p95": 0.0, "max": 0},
            "max_lines_per_cue": 0,
            "overlap_count": 0,
            "negative_duration_count": 0,
        }

    cps_vals: list[float] = []
    cpl_vals: list[int] = []
    max_lines = 0
    total_dur = 0
    neg_dur = 0
    overlaps = 0

    for i, cue in enumerate(cues):
        dur = cue.duration_ms
        if dur <= 0 or cue.start_ms < 0:
            neg_dur += 1
        else:
            total_dur += dur
            cps_vals.append(cue_cps(cue.text, dur))
        lines = visible_lines(cue.text)
        max_lines = max(max_lines, len(lines))
        cpl_vals.append(cue_max_cpl(cue.text, mode=cpl_mode))
        if i + 1 < len(cues) and cue.end_ms > cues[i + 1].start_ms:
            overlaps += 1

    return {
        "cue_count": len(cues),
        "first_start_ms": min(c.start_ms for c in cues),
        "last_end_ms": max(c.end_ms for c in cues),
        "total_subtitle_duration_ms": total_dur,
        "cps": {
            "min": round(min(cps_vals), 2) if cps_vals else 0.0,
            "avg": round(sum(cps_vals) / len(cps_vals), 2) if cps_vals else 0.0,
            "p95": percentile(cps_vals, 95.0) if cps_vals else 0.0,
            "max": round(max(cps_vals), 2) if cps_vals else 0.0,
        },
        "cpl": {
            "min": min(cpl_vals) if cpl_vals else 0,
            "avg": round(sum(cpl_vals) / len(cpl_vals), 2) if cpl_vals else 0.0,
            "p95": percentile([float(v) for v in cpl_vals], 95.0) if cpl_vals else 0.0,
            "max": max(cpl_vals) if cpl_vals else 0,
        },
        "max_lines_per_cue": max_lines,
        "overlap_count": overlaps,
        "negative_duration_count": neg_dur,
    }


def inspect_subtitle(
    path: str,
    media_path: str | None = None,
    sample_cues: int = 5,
    include_styles: bool = True,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        resolved = validate_input_path(path)
        doc = parse_subtitle_file(resolved)
        media_duration_ms: int | None = None
        media_probe_note: str | None = None
        if media_path:
            media_duration_ms, media_probe_note = probe_media_duration_ms(media_path)
    except SubsyncSecurityError as exc:
        return _security_error_response("subsync_inspect", exc, t0)

    sample_n = max(0, min(int(sample_cues), 20))
    stats = _collect_basic_stats(doc)
    stats["media_duration_ms"] = media_duration_ms

    head = [
        {
            "index": c.index,
            "start_ms": c.start_ms,
            "end_ms": c.end_ms,
            "text_preview": sanitize_preview_text(c.text, 120),
        }
        for c in doc.cues[:sample_n]
    ]
    tail = [
        {
            "index": c.index,
            "start_ms": c.start_ms,
            "end_ms": c.end_ms,
            "text_preview": sanitize_preview_text(c.text, 120),
        }
        for c in (doc.cues[-sample_n:] if len(doc.cues) > sample_n else [])
    ]

    fatal_parse_errors = [p for p in doc.parse_issues if p.severity == "error"]
    passed = len(doc.cues) > 0 and len(fatal_parse_errors) == 0
    verdict = "INFO" if passed else "FAIL"
    reason = (
        f"Parsed {len(doc.cues)} cues ({doc.format.upper()}, {doc.encoding})."
        if passed
        else (
            fatal_parse_errors[0].code
            if fatal_parse_errors
            else "SUB_E003_EMPTY_SUBTITLE: No valid cues found."
        )
    )

    result: dict[str, Any] = {
        "schema_version": "1.0",
        "tool": "subsync_inspect",
        "status": "ok" if passed else "fail",
        "file": {
            "path": str(resolved),
            "format": doc.format,
            "encoding": doc.encoding,
            "has_bom": doc.has_bom,
            "line_ending": doc.line_ending,
            "size_bytes": doc.size_bytes,
        },
        "stats": stats,
        "sample_head": head,
        "sample_tail": tail,
        "parse_errors": [
            {"code": p.code, "cue_index": p.cue_index, "message": p.message}
            for p in fatal_parse_errors[:20]
        ],
        "gate": {
            "passed": passed,
            "verdict": verdict,
            "reason": reason,
        },
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
    if include_styles:
        result["styles"] = doc.styles if doc.styles else ["Default"]
    if media_probe_note:
        result["media_probe_note"] = media_probe_note
    return result


def audit_document(
    doc: SubtitleDocument,
    cfg: AuditProfile,
    media_duration_ms: int | None = None,
    media_probe_note: str | None = None,
    strict: bool = False,
    max_issues: int = 100,
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []

    def add_issue(
        code: str,
        severity: str,
        message: str,
        cue_index: int | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        measured: dict[str, Any] | None = None,
        threshold: dict[str, Any] | None = None,
        auto_fixable: bool = False,
    ) -> None:
        issues.append(
            {
                "code": code,
                "severity": severity,
                "cue_index": cue_index,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "measured": measured or {},
                "threshold": threshold or {},
                "auto_fixable": auto_fixable,
                "message": message,
            }
        )

    # 1. Parse-level issues
    for p in doc.parse_issues:
        add_issue(
            code=p.code,
            severity=p.severity,
            message=p.message,
            cue_index=p.cue_index,
            measured=p.measured,
            threshold=p.threshold,
            auto_fixable=p.auto_fixable,
        )

    # 2. Empty file check
    if not doc.cues and not any(p.code == "SUB_E002_ENCODING_DECODE_FAIL" for p in doc.parse_issues):
        add_issue(
            code="SUB_E003_EMPTY_SUBTITLE",
            severity="error",
            message="Subtitle file contains 0 valid cues.",
            auto_fixable=False,
        )

    # 3. File-level encoding & line ending warnings
    if doc.line_ending == "mixed":
        add_issue(
            code="SUB_W009_MIXED_LINE_ENDINGS",
            severity="warning",
            message="File mixes CRLF and LF line endings.",
            auto_fixable=True,
        )
    if doc.has_bom or doc.encoding not in ("utf-8", "unknown"):
        if cfg.require_utf8_no_bom or doc.has_bom or doc.encoding != "utf-8":
            add_issue(
                code="SUB_W010_BOM_OR_LEGACY_ENCODING",
                severity="warning",
                message=f"File uses encoding '{doc.encoding}' (BOM={doc.has_bom}) instead of clean UTF-8 without BOM.",
                measured={"encoding": doc.encoding, "has_bom": doc.has_bom},
                threshold={"encoding": "utf-8", "has_bom": False},
                auto_fixable=True,
            )

    if media_probe_note:
        add_issue(
            code="SUB_W015_MEDIA_PROBE_UNAVAILABLE",
            severity="warning",
            message=f"Media duration check skipped: {media_probe_note}",
            auto_fixable=False,
        )

    # 4. Per-cue checks
    defined_styles = set(doc.styles)
    cues = doc.cues
    for i, cue in enumerate(cues):
        # SRT sequential index check
        if doc.format == "srt" and cue.raw_index is not None and cue.raw_index != i + 1:
            add_issue(
                code="SUB_W008_NON_SEQUENTIAL_INDEX",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                measured={"raw_index": cue.raw_index, "expected": i + 1},
                auto_fixable=True,
                message=f"Cue #{cue.index} has raw index {cue.raw_index} instead of {i + 1}.",
            )

        # Negative or zero duration
        dur = cue.duration_ms
        if cue.start_ms < 0 or dur <= 0:
            add_issue(
                code="SUB_E005_NEGATIVE_OR_ZERO_DURATION",
                severity="error",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                measured={"start_ms": cue.start_ms, "end_ms": cue.end_ms, "duration_ms": dur},
                threshold={"min_duration_ms": 1},
                auto_fixable=True,
                message=f"Cue #{cue.index} has non-positive duration ({dur}ms) or negative start ({cue.start_ms}ms).",
            )
        else:
            if dur < cfg.min_duration_ms:
                add_issue(
                    code="SUB_W005_DURATION_TOO_SHORT",
                    severity="warning",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"duration_ms": dur},
                    threshold={"min_duration_ms": cfg.min_duration_ms},
                    auto_fixable=True,
                    message=f"Cue #{cue.index} duration {dur}ms is below minimum {cfg.min_duration_ms}ms.",
                )
            if dur > cfg.max_duration_ms:
                add_issue(
                    code="SUB_W006_DURATION_TOO_LONG",
                    severity="warning",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"duration_ms": dur},
                    threshold={"max_duration_ms": cfg.max_duration_ms},
                    auto_fixable=True,
                    message=f"Cue #{cue.index} duration {dur}ms exceeds maximum {cfg.max_duration_ms}ms.",
                )

        # Adjacent cue ordering, overlap, gap
        if i + 1 < len(cues):
            nxt = cues[i + 1]
            if nxt.start_ms < cue.start_ms:
                add_issue(
                    code="SUB_E007_NON_MONOTONIC_ORDER",
                    severity="error",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"start_ms": cue.start_ms, "next_cue_index": nxt.index, "next_start_ms": nxt.start_ms},
                    auto_fixable=True,
                    message=f"Cue #{nxt.index} starts ({nxt.start_ms}ms) before cue #{cue.index} ({cue.start_ms}ms).",
                )
            elif cue.end_ms > nxt.start_ms:
                overlap_ms = cue.end_ms - nxt.start_ms
                add_issue(
                    code="SUB_E006_TIMECODE_OVERLAP",
                    severity="error",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"overlap_ms": overlap_ms, "next_cue_index": nxt.index, "next_start_ms": nxt.start_ms},
                    threshold={"max_overlap_ms": 0},
                    auto_fixable=True,
                    message=f"Cue #{cue.index} ends {overlap_ms}ms after cue #{nxt.index} starts.",
                )
            elif cfg.min_gap_ms > 0:
                gap_ms = nxt.start_ms - cue.end_ms
                if 0 <= gap_ms < cfg.min_gap_ms:
                    add_issue(
                        code="SUB_W007_GAP_TOO_SMALL",
                        severity="warning",
                        cue_index=cue.index,
                        start_ms=cue.start_ms,
                        end_ms=cue.end_ms,
                        measured={"gap_ms": gap_ms, "next_cue_index": nxt.index},
                        threshold={"min_gap_ms": cfg.min_gap_ms},
                        auto_fixable=True,
                        message=f"Gap between cue #{cue.index} and #{nxt.index} is {gap_ms}ms (< {cfg.min_gap_ms}ms).",
                    )

        # Empty cue text
        vis_chars = visible_char_count(cue.text)
        if vis_chars == 0:
            add_issue(
                code="SUB_E009_EMPTY_CUE_TEXT",
                severity="error",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                auto_fixable=True,
                message=f"Cue #{cue.index} has no visible text.",
            )
            continue

        # Unclosed markup tags
        if has_unclosed_markup(cue.text):
            add_issue(
                code="SUB_E010_UNCLOSED_MARKUP_TAG",
                severity="error",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                auto_fixable=True,
                message=f"Cue #{cue.index} contains unclosed HTML/VTT tag or ASS override brace.",
            )

        # CPS checks
        if dur > 0:
            cps = cue_cps(cue.text, dur)
            if cps > cfg.max_cps:
                add_issue(
                    code="SUB_W001_HIGH_CPS",
                    severity="warning",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"cps": cps, "visible_chars": vis_chars, "duration_ms": dur},
                    threshold={"max_cps": cfg.max_cps},
                    auto_fixable=False,
                    message=f"Cue #{cue.index} reading speed {cps} CPS exceeds limit {cfg.max_cps} CPS.",
                )
            if cfg.min_cps is not None and cps < cfg.min_cps:
                add_issue(
                    code="SUB_W002_LOW_CPS",
                    severity="warning",
                    cue_index=cue.index,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    measured={"cps": cps},
                    threshold={"min_cps": cfg.min_cps},
                    auto_fixable=False,
                    message=f"Cue #{cue.index} reading speed {cps} CPS is below minimum {cfg.min_cps} CPS.",
                )

        # CPL & max lines & unbalanced wrap
        lines = visible_lines(cue.text)
        if len(lines) > cfg.max_lines:
            add_issue(
                code="SUB_W004_EXCEEDS_MAX_LINES",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                measured={"line_count": len(lines)},
                threshold={"max_lines": cfg.max_lines},
                auto_fixable=True,
                message=f"Cue #{cue.index} has {len(lines)} lines (limit {cfg.max_lines}).",
            )

        max_cpl = cue_max_cpl(cue.text, mode=cfg.cpl_mode)
        if max_cpl > cfg.max_cpl:
            add_issue(
                code="SUB_W003_EXCEEDS_MAX_CPL",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                measured={"max_cpl": max_cpl, "cpl_mode": cfg.cpl_mode},
                threshold={"max_cpl": cfg.max_cpl},
                auto_fixable=True,
                message=f"Cue #{cue.index} line length {max_cpl} ({cfg.cpl_mode}) exceeds limit {cfg.max_cpl}.",
            )

        if is_unbalanced_two_line_wrap(cue.text, mode=cfg.cpl_mode):
            add_issue(
                code="SUB_W012_UNBALANCED_LINE_WRAP",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                auto_fixable=True,
                message=f"Cue #{cue.index} has severely unbalanced 2-line wrap (ratio >= 4:1).",
            )

        # Whitespace hygiene
        raw_lines = cue.text.split("\n")
        if any(ln != ln.strip() or "  " in ln for ln in raw_lines):
            add_issue(
                code="SUB_W011_TRAILING_OR_DOUBLE_WHITESPACE",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                auto_fixable=True,
                message=f"Cue #{cue.index} has leading/trailing or consecutive double spaces.",
            )

        # ASS undefined style check
        if doc.format == "ass" and defined_styles and cue.style not in defined_styles:
            add_issue(
                code="SUB_W013_ASS_STYLE_UNDEFINED",
                severity="warning",
                cue_index=cue.index,
                start_ms=cue.start_ms,
                end_ms=cue.end_ms,
                measured={"style": cue.style},
                auto_fixable=False,
                message=f"Cue #{cue.index} references undefined ASS style '{cue.style}'.",
            )

    # 5. Media overflow check
    if media_duration_ms is not None and cues:
        last_end = max(c.end_ms for c in cues)
        if last_end > media_duration_ms + cfg.media_overflow_tolerance_ms:
            add_issue(
                code="SUB_E008_EXCEEDS_MEDIA_DURATION",
                severity="error",
                cue_index=cues[-1].index,
                start_ms=cues[-1].start_ms,
                end_ms=last_end,
                measured={"last_end_ms": last_end, "media_duration_ms": media_duration_ms},
                threshold={"max_end_ms": media_duration_ms + cfg.media_overflow_tolerance_ms},
                auto_fixable=True,
                message=f"Last subtitle ends at {last_end}ms, exceeding media duration ({media_duration_ms}ms).",
            )

    counts = Counter(item["code"] for item in issues)
    error_count = sum(1 for item in issues if item["severity"] == "error")
    warning_count = sum(1 for item in issues if item["severity"] == "warning")
    auto_fixable_count = sum(1 for item in issues if item["auto_fixable"])

    if error_count > 0:
        passed, verdict = False, "FAIL"
        reason = f"{error_count} error(s) found (strict={str(strict).lower()})"
    elif warning_count > 0 and strict:
        passed, verdict = False, "FAIL"
        reason = f"{warning_count} warning(s) promoted to FAIL (strict=true)"
    elif warning_count > 0:
        passed, verdict = True, "WARN"
        reason = f"0 errors, {warning_count} warning(s) found (strict=false)"
    else:
        passed, verdict = True, "PASS"
        reason = "All deterministic subtitle checks passed."

    cap = max(1, min(int(max_issues), 500))
    return {
        "profile": cfg.name,
        "summary": {
            "cue_count": len(cues),
            "error_count": error_count,
            "warning_count": warning_count,
            "auto_fixable_count": auto_fixable_count,
            "counts_by_code": dict(counts),
        },
        "issues": issues[:cap],
        "truncated": len(issues) > cap,
        "total_issues": len(issues),
        "gate": {
            "passed": passed,
            "verdict": verdict,
            "reason": reason,
        },
    }


def audit_subtitle(
    path: str,
    profile: str = "youtube",
    media_path: str | None = None,
    overrides: dict[str, Any] | None = None,
    strict: bool = False,
    max_issues: int = 100,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        resolved = validate_input_path(path)
        cfg = resolve_profile(profile, overrides)
        doc = parse_subtitle_file(resolved)
        media_duration_ms: int | None = None
        media_probe_note: str | None = None
        if media_path:
            media_duration_ms, media_probe_note = probe_media_duration_ms(media_path)
    except SubsyncSecurityError as exc:
        return _security_error_response("subsync_audit", exc, t0)
    except ValueError as exc:
        return _security_error_response(
            "subsync_audit", SubsyncSecurityError("SUB_INVALID_ARG", str(exc)), t0
        )

    report = audit_document(
        doc,
        cfg,
        media_duration_ms=media_duration_ms,
        media_probe_note=media_probe_note,
        strict=strict,
        max_issues=max_issues,
    )
    return {
        "schema_version": "1.0",
        "tool": "subsync_audit",
        "status": "ok" if report["gate"]["passed"] else "fail",
        "file": {
            "path": str(resolved),
            "format": doc.format,
            "encoding": doc.encoding,
            "line_ending": doc.line_ending,
        },
        **report,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def diff_sync_subtitles(
    source_path: str,
    target_path: str,
    max_drift_ms: int = 100,
    max_cps_ratio: float = 1.6,
    check_exact_cue_count: bool = True,
    max_mismatches: int = 100,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        src_resolved = validate_input_path(source_path)
        tgt_resolved = validate_input_path(target_path)
        src_doc = parse_subtitle_file(src_resolved)
        tgt_doc = parse_subtitle_file(tgt_resolved)
    except SubsyncSecurityError as exc:
        return _security_error_response("subsync_diff_sync", exc, t0)

    src_cues = src_doc.cues
    tgt_cues = tgt_doc.cues
    count_delta = len(tgt_cues) - len(src_cues)
    matched = min(len(src_cues), len(tgt_cues))

    mismatches: list[dict[str, Any]] = []
    if check_exact_cue_count and count_delta != 0:
        mismatches.append(
            {
                "code": "SUB_E011_SYNC_COUNT_MISMATCH",
                "severity": "error",
                "cue_index": None,
                "measured": {"source_cues": len(src_cues), "target_cues": len(tgt_cues), "delta": count_delta},
                "message": f"Cue count mismatch: source has {len(src_cues)}, target has {len(tgt_cues)} (delta {count_delta:+d}).",
            }
        )

    drifted_cues = 0
    max_start_drift = 0
    max_end_drift = 0
    cps_ratios: list[float] = []
    cps_ratio_exceeded = 0

    for i in range(matched):
        sc: Cue = src_cues[i]
        tc: Cue = tgt_cues[i]
        s_drift = abs(tc.start_ms - sc.start_ms)
        e_drift = abs(tc.end_ms - sc.end_ms)
        max_start_drift = max(max_start_drift, s_drift)
        max_end_drift = max(max_end_drift, e_drift)

        if s_drift > max_drift_ms or e_drift > max_drift_ms:
            drifted_cues += 1
            mismatches.append(
                {
                    "code": "SUB_E012_SYNC_DRIFT_EXCEEDED",
                    "severity": "error",
                    "cue_index": i + 1,
                    "source_window_ms": [sc.start_ms, sc.end_ms],
                    "target_window_ms": [tc.start_ms, tc.end_ms],
                    "start_drift_ms": s_drift,
                    "end_drift_ms": e_drift,
                    "message": f"Cue #{i + 1} drift (start {s_drift}ms, end {e_drift}ms) exceeds {max_drift_ms}ms.",
                }
            )

        s_cps = cue_cps(sc.text, sc.duration_ms)
        t_cps = cue_cps(tc.text, tc.duration_ms)
        if s_cps > 0:
            ratio = round(t_cps / s_cps, 2)
            cps_ratios.append(ratio)
            if ratio > max_cps_ratio:
                cps_ratio_exceeded += 1
                mismatches.append(
                    {
                        "code": "SUB_W014_CPS_EXPANSION_HIGH",
                        "severity": "warning",
                        "cue_index": i + 1,
                        "source_cps": s_cps,
                        "target_cps": t_cps,
                        "cps_ratio": ratio,
                        "threshold": max_cps_ratio,
                        "message": f"Cue #{i + 1} CPS expansion ratio {ratio}x exceeds {max_cps_ratio}x.",
                    }
                )

    avg_cps_ratio = round(sum(cps_ratios) / len(cps_ratios), 2) if cps_ratios else 1.0
    has_count_err = check_exact_cue_count and count_delta != 0
    if has_count_err or drifted_cues > 0:
        passed, verdict = False, "FAIL"
        reason = f"Sync gate failed: count_delta={count_delta}, drifted_cues={drifted_cues} (max_drift_ms={max_drift_ms})."
    elif cps_ratio_exceeded > 0:
        passed, verdict = True, "WARN"
        reason = f"Sync timestamps aligned, but {cps_ratio_exceeded} cue(s) exceed max_cps_ratio ({max_cps_ratio})."
    else:
        passed, verdict = True, "PASS"
        reason = "Source and target subtitles are synchronized within thresholds."

    cap = max(1, min(int(max_mismatches), 500))
    return {
        "schema_version": "1.0",
        "tool": "subsync_diff_sync",
        "status": "ok" if passed else "fail",
        "summary": {
            "source_cues": len(src_cues),
            "target_cues": len(tgt_cues),
            "cue_count_delta": count_delta,
            "matched_cues": matched,
            "drifted_cues": drifted_cues,
            "max_start_drift_ms": max_start_drift,
            "max_end_drift_ms": max_end_drift,
            "avg_cps_ratio": avg_cps_ratio,
            "cps_ratio_exceeded_cues": cps_ratio_exceeded,
        },
        "mismatches": mismatches[:cap],
        "truncated": len(mismatches) > cap,
        "gate": {
            "passed": passed,
            "verdict": verdict,
            "reason": reason,
        },
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
