"""Deterministic subtitle repair pipeline (subsync_fix) and format converter (subsync_convert)."""

from __future__ import annotations

import copy
import math
import re
import time
from pathlib import Path
from typing import Any

from .auditor import _security_error_response, audit_document
from .codecs import (
    convert_inline_tags,
    parse_subtitle_file,
    sanitize_cue_text_for_write,
    serialize_subtitles,
)
from .metrics import line_length, strip_markup_for_metrics, visible_char_count
from .models import Cue, SubtitleDocument, resolve_profile
from .security import (
    SubsyncSecurityError,
    atomic_write_bytes,
    validate_input_path,
    validate_output_path,
)

_ATOMIC_MARKUP_RE = re.compile(r"(<[^>]+>|\{[^}]+\})")
_LEADING_ASS_TAG_RE = re.compile(r"^((?:\{[^}]+\})+)")


def _normalize_whitespace_text(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cleaned_lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in lines]
    cleaned_lines = [ln for ln in cleaned_lines if ln != ""]
    return "\n".join(cleaned_lines)


def _tokenize_preserving_markup(flat: str) -> list[tuple[str, bool]]:
    """Split text into (token, is_tag) where markup tags are atomic zero-width tokens."""
    tokens: list[tuple[str, bool]] = []
    pos = 0
    for m in _ATOMIC_MARKUP_RE.finditer(flat):
        if m.start() > pos:
            for ch in flat[pos : m.start()]:
                tokens.append((ch, False))
        tokens.append((m.group(0), True))
        pos = m.end()
    if pos < len(flat):
        for ch in flat[pos:]:
            tokens.append((ch, False))
    return tokens


def _visible_width_of_tokens(tokens: list[tuple[str, bool]], mode: str) -> int:
    plain = "".join(tok for tok, is_tag in tokens if not is_tag)
    return line_length(plain, mode=mode)


def _wrap_single_line_preserving_markup(
    flat: str, max_cpl: int, max_lines: int = 2, mode: str = "chars", balanced: bool = True
) -> str:
    tokens = _tokenize_preserving_markup(flat)
    if _visible_width_of_tokens(tokens, mode) <= max_cpl:
        return flat

    # Candidate break indices (outside tags): whitespace first, fallback to any text char boundary (for CJK)
    ws_breaks = [i for i, (tok, is_tag) in enumerate(tokens) if not is_tag and tok.isspace()]
    char_breaks = [i for i, (_, is_tag) in enumerate(tokens) if not is_tag and i > 0]

    if balanced and max_lines == 2:
        def best_for(candidates: list[int]) -> tuple[int, str, str] | None:
            best_score = 10**9
            best_pair: tuple[int, str, str] | None = None
            for idx in candidates:
                left_toks = tokens[:idx]
                right_toks = tokens[idx + 1 :] if (not tokens[idx][1] and tokens[idx][0].isspace()) else tokens[idx:]
                left_s = "".join(t for t, _ in left_toks).strip()
                right_s = "".join(t for t, _ in right_toks).strip()
                if not strip_markup_for_metrics(left_s).strip() or not strip_markup_for_metrics(right_s).strip():
                    continue
                lw = line_length(strip_markup_for_metrics(left_s), mode=mode)
                rw = line_length(strip_markup_for_metrics(right_s), mode=mode)
                overflow = max(0, lw - max_cpl) + max(0, rw - max_cpl)
                score = overflow * 1000 + abs(lw - rw)
                if score < best_score:
                    best_score = score
                    best_pair = (overflow, left_s, right_s)
            return best_pair

        ws_best = best_for(ws_breaks) if ws_breaks else None
        if ws_best is not None and ws_best[0] == 0:
            return f"{ws_best[1]}\n{ws_best[2]}"
        # If whitespace break still overflows (e.g. CJK with 1 space), consider char boundaries too
        char_best = best_for(char_breaks)
        if char_best is not None and (ws_best is None or char_best[0] < ws_best[0]):
            return f"{char_best[1]}\n{char_best[2]}"
        if ws_best is not None:
            return f"{ws_best[1]}\n{ws_best[2]}"

    # Greedy multi-line wrap capped to max_lines
    lines: list[str] = []
    cur_buf: list[str] = []
    cur_vis = ""
    for tok, is_tag in tokens:
        if is_tag:
            cur_buf.append(tok)
            continue
        trial_vis = cur_vis + tok
        if cur_vis and line_length(trial_vis, mode=mode) > max_cpl and len(lines) + 1 < max_lines:
            lines.append("".join(cur_buf).strip())
            cur_buf = [] if tok.isspace() else [tok]
            cur_vis = "" if tok.isspace() else tok
        else:
            cur_buf.append(tok)
            cur_vis = trial_vis
    if cur_buf:
        lines.append("".join(cur_buf).strip())
    return "\n".join(ln for ln in lines if ln)


def _wrap_text_balanced(text: str, max_cpl: int, max_lines: int = 2, mode: str = "chars", balanced: bool = True) -> str:
    """Wrap cue text preserving inline markup tags and 2-speaker dialogue dashes ('- A\n- B')."""
    raw_lines = [ln.strip() for ln in text.replace("\r\n", "\n").split("\n") if ln.strip()]
    if not raw_lines:
        return ""

    # Preserve dialogue speaker lines (lines starting with '- ' or '-')
    if len(raw_lines) >= 2 and all(strip_markup_for_metrics(ln).lstrip().startswith("-") for ln in raw_lines):
        # Keep each speaker on its own line; wrap individual speaker lines only if max_lines allows
        return "\n".join(raw_lines[:max_lines]) if len(raw_lines) > max_lines else "\n".join(raw_lines)

    flat = " ".join(raw_lines)
    return _wrap_single_line_preserving_markup(flat, max_cpl=max_cpl, max_lines=max_lines, mode=mode, balanced=balanced)


def _split_long_cue(
    cue: Cue,
    max_dur_ms: int,
    max_cpl: int,
    max_lines: int,
    min_dur_ms: int = 800,
    min_gap_ms: int = 0,
    mode: str = "chars",
) -> list[Cue]:
    """Deterministically N-way split overly long cues preserving leading ASS tags, min_duration, and min_gap."""
    dur = cue.duration_ms
    lead_m = _LEADING_ASS_TAG_RE.match(cue.text)
    lead_tags = lead_m.group(1) if lead_m else ""
    plain = strip_markup_for_metrics(cue.text).replace("\n", " ").strip()
    vis_w = line_length(plain, mode=mode)
    max_width_fit = max(1, max_cpl * max_lines)

    if dur <= max_dur_ms and vis_w <= max_width_fit:
        return [cue]

    n_by_dur = max(1, math.ceil(dur / max(1, max_dur_ms)))
    n_by_text = max(1, math.ceil(vis_w / max_width_fit))
    n_parts = max(n_by_dur, n_by_text)

    # Cap n_parts so each split respects min_dur_ms and min_gap_ms
    max_feasible = max(1, (dur + min_gap_ms) // max(1, min_dur_ms + min_gap_ms))
    n_parts = min(n_parts, max_feasible)
    if n_parts < 2:
        return [cue]

    # Split plain text into n_parts balancing length at word/punctuation boundaries (or char boundaries for CJK)
    words = plain.split(" ")
    chunks: list[str] = []
    if len(words) >= n_parts:
        target_w = vis_w / n_parts
        cur: list[str] = []
        for idx, w in enumerate(words):
            cur.append(w)
            rem_words = len(words) - (idx + 1)
            rem_parts = n_parts - len(chunks) - 1
            if rem_parts > 0 and (
                line_length(" ".join(cur), mode=mode) >= target_w or rem_words == rem_parts
            ):
                chunks.append(" ".join(cur).strip())
                cur = []
        if cur:
            chunks.append(" ".join(cur).strip())
    else:
        step = max(1, len(plain) // n_parts)
        for i in range(n_parts):
            s = i * step
            e = len(plain) if i == n_parts - 1 else (i + 1) * step
            part = plain[s:e].strip()
            if part:
                chunks.append(part)

    if len(chunks) < 2:
        return [cue]

    total_gap = min_gap_ms * (len(chunks) - 1)
    avail_dur = max(len(chunks) * 100, dur - total_gap)
    weights = [max(1, line_length(ch, mode=mode)) for ch in chunks]
    w_sum = sum(weights)

    out: list[Cue] = []
    cursor = cue.start_ms
    for i, (ch, w) in enumerate(zip(chunks, weights)):
        c = copy.deepcopy(cue)
        c.start_ms = cursor
        if i == len(chunks) - 1:
            c.end_ms = max(cursor + 100, cue.end_ms)
        else:
            seg_dur = max(min_dur_ms, int(round(avail_dur * (w / w_sum))))
            c.end_ms = min(cue.end_ms - min_gap_ms - 100, cursor + seg_dur)
            cursor = c.end_ms + min_gap_ms
        c.text = f"{lead_tags}{ch}" if lead_tags else ch
        out.append(c)
    return out


def _default_fixed_path(src: Path) -> Path:
    return src.with_name(f"{src.stem}.fixed{src.suffix}")


def fix_subtitle(
    path: str,
    output_path: str | None = None,
    allow_overwrite: bool = False,
    dry_run: bool = False,
    profile: str = "youtube",
    operations: dict[str, Any] | None = None,
    target_encoding: str = "utf-8",
    target_line_ending: str = "lf",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        src_resolved = validate_input_path(path)
        cfg = resolve_profile(profile)
        doc = parse_subtitle_file(src_resolved)
        out_target_raw = output_path if output_path else str(_default_fixed_path(src_resolved))
        out_resolved = validate_output_path(
            out_target_raw,
            allowed_extensions={src_resolved.suffix.lower()},
            allow_overwrite=allow_overwrite or dry_run,
        )
    except SubsyncSecurityError as exc:
        return _security_error_response("subsync_fix", exc, t0)
    except ValueError as exc:
        return _security_error_response(
            "subsync_fix", SubsyncSecurityError("SUB_INVALID_ARG", str(exc)), t0
        )

    audit_before_full = audit_document(doc, cfg, strict=False, max_issues=500)
    ops = operations or {}

    cues: list[Cue] = copy.deepcopy(doc.cues)
    changes: dict[str, int] = {
        "cues_before": len(cues),
        "cues_after": len(cues),
        "shifted_ms": 0,
        "overlaps_resolved": 0,
        "gaps_enforced": 0,
        "durations_clamped": 0,
        "lines_rewrapped": 0,
        "cues_split": 0,
        "cues_merged": 0,
        "empty_cues_dropped": 0,
        "reordered_cues": 0,
    }

    # 1. Global shift_ms
    shift_ms = int(ops.get("shift_ms", 0) or 0)
    if shift_ms != 0:
        changes["shifted_ms"] = shift_ms
        for c in cues:
            c.start_ms = max(0, c.start_ms + shift_ms)
            c.end_ms = max(c.start_ms + 1, c.end_ms + shift_ms)

    # 2. FPS scaling (new_ms = round(ms * (source_fps / target_fps)))
    scale_fps = ops.get("scale_fps")
    if isinstance(scale_fps, dict) and scale_fps.get("source_fps") and scale_fps.get("target_fps"):
        src_fps = float(scale_fps["source_fps"])
        tgt_fps = float(scale_fps["target_fps"])
        if src_fps <= 0 or tgt_fps <= 0:
            return _security_error_response(
                "subsync_fix", SubsyncSecurityError("SUB_INVALID_ARG", "FPS values must be positive."), t0
            )
        factor = src_fps / tgt_fps
        for c in cues:
            c.start_ms = max(0, int(round(c.start_ms * factor)))
            c.end_ms = max(c.start_ms + 1, int(round(c.end_ms * factor)))

    # 3. Strip HTML / sanitize & normalize whitespace
    strip_html = bool(ops.get("strip_html_tags", False))
    norm_ws = bool(ops.get("normalize_whitespace", True))
    for c in cues:
        c.text = sanitize_cue_text_for_write(c.text, strip_html=strip_html)
        if norm_ws:
            c.text = _normalize_whitespace_text(c.text)

    # 4. Drop empty cues
    if bool(ops.get("drop_empty_cues", True)):
        kept: list[Cue] = []
        for c in cues:
            if visible_char_count(c.text) == 0:
                changes["empty_cues_dropped"] += 1
            else:
                kept.append(c)
        cues = kept

    # 5. Sort by start_ms
    if bool(ops.get("sort_by_start", True)):
        before_order = [c.index for c in cues]
        cues.sort(key=lambda c: (c.start_ms, c.end_ms))
        after_order = [c.index for c in cues]
        changes["reordered_cues"] = sum(1 for a, b in zip(before_order, after_order) if a != b)

    # 6. Fix negative/zero duration before overlap resolution
    clamp_dur = ops.get("clamp_duration")
    min_dur = cfg.min_duration_ms
    max_dur = cfg.max_duration_ms
    if isinstance(clamp_dur, dict):
        if clamp_dur.get("min_ms") is not None:
            min_dur = int(clamp_dur["min_ms"])
        if clamp_dur.get("max_ms") is not None:
            max_dur = int(clamp_dur["max_ms"])

    for c in cues:
        if c.start_ms < 0:
            c.start_ms = 0
            changes["durations_clamped"] += 1
        if c.end_ms <= c.start_ms:
            c.end_ms = c.start_ms + min_dur
            changes["durations_clamped"] += 1

    # 7. Resolve overlaps
    resolve_mode = str(ops.get("resolve_overlaps", "clamp_prev") or "clamp_prev").lower()
    if resolve_mode in ("clamp_prev", "split_mid"):
        for i in range(len(cues) - 1):
            cur, nxt = cues[i], cues[i + 1]
            if cur.end_ms > nxt.start_ms:
                changes["overlaps_resolved"] += 1
                if resolve_mode == "split_mid":
                    mid = (cur.end_ms + nxt.start_ms) // 2
                    mid = max(cur.start_ms + 100, min(mid, nxt.end_ms - 100))
                    cur.end_ms = mid
                    nxt.start_ms = mid
                else:
                    cur.end_ms = max(cur.start_ms + 100, nxt.start_ms)

    # 8. Enforce minimum gap
    min_gap = ops.get("enforce_min_gap_ms")
    if min_gap is None and cfg.min_gap_ms > 0:
        min_gap = cfg.min_gap_ms
    mg_val = int(min_gap) if min_gap else 0
    if mg_val > 0:
        for i in range(len(cues) - 1):
            cur, nxt = cues[i], cues[i + 1]
            gap = nxt.start_ms - cur.end_ms
            if gap < mg_val:
                target_end = nxt.start_ms - mg_val
                if target_end > cur.start_ms + 200:
                    cur.end_ms = target_end
                    changes["gaps_enforced"] += 1

    # 9. Clamp durations
    if isinstance(clamp_dur, dict) or ops.get("clamp_duration") is True:
        for i, c in enumerate(cues):
            dur = c.duration_ms
            if dur < min_dur:
                max_allowed_end = (cues[i + 1].start_ms - mg_val) if i + 1 < len(cues) else (c.start_ms + min_dur)
                new_end = min(c.start_ms + min_dur, max_allowed_end)
                if new_end > c.end_ms:
                    c.end_ms = new_end
                    changes["durations_clamped"] += 1
            elif dur > max_dur:
                c.end_ms = c.start_ms + max_dur
                changes["durations_clamped"] += 1

    # 10. Clamp to media duration
    clamp_media = ops.get("clamp_to_media_ms")
    if clamp_media is not None and int(clamp_media) > 0:
        cap_ms = int(clamp_media)
        for c in cues:
            if c.end_ms > cap_ms:
                c.end_ms = cap_ms
                if c.start_ms >= c.end_ms:
                    c.start_ms = max(0, c.end_ms - 500)
                changes["durations_clamped"] += 1

    # 11. Optional merge short gaps
    merge_gap = ops.get("merge_short_gaps_ms")
    if merge_gap is not None and int(merge_gap) > 0 and len(cues) >= 2:
        mg_th = int(merge_gap)
        merged: list[Cue] = [cues[0]]
        for c in cues[1:]:
            prev = merged[-1]
            gap = c.start_ms - prev.end_ms
            combined_dur = c.end_ms - prev.start_ms
            if 0 <= gap <= mg_th and combined_dur <= max_dur and prev.style == c.style and prev.speaker == c.speaker:
                prev.end_ms = c.end_ms
                prev.text = f"{prev.text}\n{c.text}"
                changes["cues_merged"] += 1
            else:
                merged.append(c)
        cues = merged

    # 12. Optional split long cues (N-way, preserves ASS leading tags, respects min_dur & min_gap & cpl_mode)
    if bool(ops.get("split_long_cues", False)):
        new_cues: list[Cue] = []
        for c in cues:
            parts = _split_long_cue(
                c,
                max_dur_ms=max_dur,
                max_cpl=cfg.max_cpl,
                max_lines=cfg.max_lines,
                min_dur_ms=min_dur,
                min_gap_ms=mg_val,
                mode=cfg.cpl_mode,
            )
            if len(parts) > 1:
                changes["cues_split"] += len(parts) - 1
            new_cues.extend(parts)
        cues = new_cues

    # 13. Wrap lines
    wrap_cfg = ops.get("wrap_lines")
    if isinstance(wrap_cfg, dict) or wrap_cfg is True:
        w_cpl = int((wrap_cfg or {}).get("max_cpl") or cfg.max_cpl) if isinstance(wrap_cfg, dict) else cfg.max_cpl
        w_lines = int((wrap_cfg or {}).get("max_lines") or cfg.max_lines) if isinstance(wrap_cfg, dict) else cfg.max_lines
        w_bal = bool((wrap_cfg or {}).get("balanced", True)) if isinstance(wrap_cfg, dict) else True
        for c in cues:
            wrapped = _wrap_text_balanced(c.text, max_cpl=w_cpl, max_lines=w_lines, mode=cfg.cpl_mode, balanced=w_bal)
            if wrapped != c.text:
                c.text = wrapped
                changes["lines_rewrapped"] += 1

    # 14. Renumber sequentially
    if bool(ops.get("renumber", True)):
        for idx, c in enumerate(cues, start=1):
            c.index = idx
            c.raw_index = idx

    changes["cues_after"] = len(cues)

    out_bytes = serialize_subtitles(
        cues=cues,
        target_format=doc.format,
        line_ending=target_line_ending,
        encoding=target_encoding,
        ass_header=doc.ass_header,
        vtt_header=doc.vtt_header,
    )

    fixed_doc = SubtitleDocument(
        format=doc.format,
        encoding=target_encoding,
        has_bom=(target_encoding == "utf-8-sig"),
        line_ending=target_line_ending,
        size_bytes=len(out_bytes),
        cues=cues,
        styles=doc.styles,
        ass_header=doc.ass_header,
        vtt_header=doc.vtt_header,
    )
    audit_after_full = audit_document(fixed_doc, cfg, strict=False, max_issues=500)

    if not dry_run:
        atomic_write_bytes(out_resolved, out_bytes, allow_overwrite=allow_overwrite)

    gate_after = audit_after_full["gate"]
    return {
        "schema_version": "1.0",
        "tool": "subsync_fix",
        "status": "ok" if gate_after["passed"] else "fail",
        "dry_run": dry_run,
        "output_path": str(out_resolved),
        "changes": changes,
        "audit_before": {
            "error_count": audit_before_full["summary"]["error_count"],
            "warning_count": audit_before_full["summary"]["warning_count"],
            "verdict": audit_before_full["gate"]["verdict"],
        },
        "audit_after": {
            "error_count": audit_after_full["summary"]["error_count"],
            "warning_count": audit_after_full["summary"]["warning_count"],
            "verdict": gate_after["verdict"],
        },
        "remaining_issues_summary": audit_after_full["summary"]["counts_by_code"],
        "gate": gate_after,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def convert_subtitle(
    path: str,
    target_format: str,
    output_path: str | None = None,
    allow_overwrite: bool = False,
    preserve_styling: bool = True,
    ass_style_preset: dict[str, Any] | None = None,
    target_encoding: str = "utf-8",
    target_line_ending: str = "lf",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    fmt = (target_format or "").strip().lower()
    if fmt not in ("srt", "vtt", "ass"):
        return _security_error_response(
            "subsync_convert",
            SubsyncSecurityError("SUB_INVALID_ARG", f"Unsupported target_format '{target_format}'. Use srt, vtt, or ass."),
            t0,
        )

    try:
        src_resolved = validate_input_path(path)
        doc = parse_subtitle_file(src_resolved)
        default_out = src_resolved.with_suffix(f".{fmt}")
        out_raw = output_path if output_path else str(default_out)
        out_resolved = validate_output_path(
            out_raw,
            allowed_extensions={f".{fmt}"},
            allow_overwrite=allow_overwrite,
        )
    except SubsyncSecurityError as exc:
        return _security_error_response("subsync_convert", exc, t0)

    converted_cues: list[Cue] = []
    dropped_features: set[str] = set()
    for idx, c in enumerate(doc.cues, start=1):
        nc = copy.deepcopy(c)
        nc.index = idx
        nc.raw_index = idx
        new_text, dropped = convert_inline_tags(c.text, doc.format, fmt, preserve_styling=preserve_styling)
        nc.text = new_text
        dropped_features.update(dropped)
        converted_cues.append(nc)

    out_bytes = serialize_subtitles(
        cues=converted_cues,
        target_format=fmt,
        line_ending=target_line_ending,
        encoding=target_encoding,
        ass_header=doc.ass_header if (doc.format == "ass" and fmt == "ass") else "",
        ass_style_preset=ass_style_preset,
        vtt_header=doc.vtt_header if (doc.format == "vtt" and fmt == "vtt") else "WEBVTT",
    )

    atomic_write_bytes(out_resolved, out_bytes, allow_overwrite=allow_overwrite)

    rt_doc = parse_subtitle_file(out_resolved)
    rt_errors = [p for p in rt_doc.parse_issues if p.severity == "error"]
    max_err_ms = 0
    for sc, rc in zip(doc.cues, rt_doc.cues):
        max_err_ms = max(max_err_ms, abs(sc.start_ms - rc.start_ms), abs(sc.end_ms - rc.end_ms))

    roundtrip_ok = (
        len(rt_errors) == 0
        and len(rt_doc.cues) == len(doc.cues)
        and max_err_ms <= 10
    )
    passed = roundtrip_ok and len(doc.cues) > 0
    verdict = "PASS" if passed else "FAIL"

    return {
        "schema_version": "1.0",
        "tool": "subsync_convert",
        "status": "ok" if passed else "fail",
        "source_format": doc.format,
        "target_format": fmt,
        "output_path": str(out_resolved),
        "verification": {
            "source_cue_count": len(doc.cues),
            "output_cue_count": len(rt_doc.cues),
            "max_timecode_rounding_error_ms": max_err_ms,
            "dropped_features": sorted(dropped_features),
            "roundtrip_parse_ok": roundtrip_ok,
        },
        "gate": {
            "passed": passed,
            "verdict": verdict,
            "reason": (
                f"Converted {len(rt_doc.cues)} cues ({doc.format} -> {fmt}) with roundtrip verification."
                if passed
                else "Roundtrip verification failed after conversion."
            ),
        },
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
