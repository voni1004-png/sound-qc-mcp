"""Pure-Python deterministic parsers & writers for SRT, WebVTT, and ASS/SSA subtitles."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .models import Cue, ParseIssue, SubtitleDocument
from .security import SubsyncSecurityError, get_max_cues, safe_read_bytes

_SRT_TC_RE = re.compile(
    r"^\s*(?P<sneg>-?)(?P<sh>\d{1,3}):(?P<sm>\d{2}):(?P<ss>\d{2})(?P<ssep>[,.])(?P<sms>\d{1,3})"
    r"\s*-->\s*"
    r"(?P<eneg>-?)(?P<eh>\d{1,3}):(?P<em>\d{2}):(?P<es>\d{2})(?P<esep>[,.])(?P<ems>\d{1,3})\s*(?P<rest>.*)$"
)
_VTT_TC_RE = re.compile(
    r"^\s*(?P<sneg>-?)(?:(?P<sh>\d{1,3}):)?(?P<sm>\d{2}):(?P<ss>\d{2})(?P<ssep>[.,])(?P<sms>\d{1,3})"
    r"\s*-->\s*"
    r"(?P<eneg>-?)(?:(?P<eh>\d{1,3}):)?(?P<em>\d{2}):(?P<es>\d{2})(?P<esep>[.,])(?P<ems>\d{1,3})(?:\s+(?P<settings>.*))?$"
)
_ASS_TC_RE = re.compile(r"^(?P<neg>-?)(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})\.(?P<cs>\d{2})$")

# Support WebVTT class chains like <c.colorE5E5E5> and ignore inline timestamps like <00:01.200>
_VTT_INLINE_TS_RE = re.compile(r"<\d{2}:\d{2}(?::\d{2})?\.\d{3}>")
_TAG_TOKEN_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)(?:\.[a-zA-Z0-9_-]+)*(?:\s[^>]*)?(/?)>")
_DANGEROUS_TAG_RE = re.compile(r"<\s*/?\s*(script|iframe|object|embed|style|link|meta)[^>]*>", re.IGNORECASE)
_ALLOWED_INLINE_TAGS = frozenset({"i", "b", "u", "font", "c", "v", "ruby", "rt", "lang"})
_CTRL_NON_WS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _score_decoded_text(text: str, enc: str) -> float:
    """Deterministic script-coherence score for legacy encodings when UTF-8 fails."""
    if not text:
        return 0.0
    bad_ctrl = sum(1 for ch in text if (ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 0x7F)
    if bad_ctrl > 0:
        return -1000.0 * bad_ctrl
    hangul = sum(1 for ch in text if "\uac00" <= ch <= "\ud7a3")
    kana = sum(1 for ch in text if "\u3040" <= ch <= "\u30ff")
    latin_letters = sum(1 for ch in text if 0x00C0 <= ord(ch) <= 0x024F and ch.isalpha())
    latin_punct_sym = sum(1 for ch in text if 0x0080 <= ord(ch) <= 0x00BF)
    if enc == "cp949":
        return hangul * 8.0 - latin_punct_sym * 2.0
    if enc == "shift_jis":
        return kana * 8.0 - latin_punct_sym * 2.0
    if enc == "cp1252":
        return latin_letters * 2.0 - latin_punct_sym * 1.5 + 0.5
    return 0.0


def decode_subtitle_bytes(raw: bytes) -> tuple[str, str, bool]:
    """Deterministic encoding detection: UTF-8-SIG, UTF-32 BOM, UTF-16 BOM, UTF-8, then scored CP949/Shift-JIS/CP1252."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text = raw.decode("utf-8-sig")
            if "\ufffd" not in text:
                return text, "utf-8-sig", True
        except UnicodeDecodeError:
            pass

    # Check UTF-32 BOM strictly BEFORE UTF-16 BOM (FF FE 00 00 starts with FF FE)
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        try:
            text = raw.decode("utf-32")
            if "\ufffd" not in text:
                return text, "utf-32", True
        except UnicodeDecodeError:
            pass

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
            if "\ufffd" not in text:
                return text, "utf-16", True
        except UnicodeDecodeError:
            pass

    try:
        text = raw.decode("utf-8")
        if "\ufffd" not in text:
            return text, "utf-8", False
    except UnicodeDecodeError:
        pass

    # Legacy fallback candidates scored deterministically
    candidates: list[tuple[float, str, str]] = []
    for enc in ("cp949", "shift_jis", "cp1252"):
        try:
            decoded = raw.decode(enc)
            if "\ufffd" not in decoded:
                score = _score_decoded_text(decoded, enc)
                candidates.append((score, enc, decoded))
        except UnicodeDecodeError:
            continue

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        best_score, best_enc, best_text = candidates[0]
        if best_score >= 0:
            return best_text, best_enc, False

    raise ValueError("Unable to decode subtitle bytes with supported encodings.")


def detect_line_ending(text: str) -> str:
    has_crlf = "\r\n" in text
    without_crlf = text.replace("\r\n", "")
    has_lf = "\n" in without_crlf
    has_cr = "\r" in without_crlf
    kinds = sum([has_crlf, has_lf, has_cr])
    if kinds > 1:
        return "mixed"
    if has_crlf:
        return "crlf"
    if has_lf:
        return "lf"
    if has_cr:
        return "cr"
    return "none"


def _parse_hms_ms(neg: bool, h: int, m: int, s: int, ms_str: str) -> tuple[int, bool]:
    """Return (milliseconds, valid_range), preserving negative sign even when h == 0."""
    if len(ms_str) == 1:
        ms = int(ms_str) * 100
    elif len(ms_str) == 2:
        ms = int(ms_str) * 10
    else:
        ms = int(ms_str[:3])
    valid = (m < 60) and (s < 60) and (ms < 1000)
    sign = -1 if neg else 1
    total = sign * ((h * 3600 + m * 60 + s) * 1000 + ms)
    return total, valid


def format_srt_ms(ms: int) -> str:
    ms = max(0, int(round(ms)))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_vtt_ms(ms: int) -> str:
    ms = max(0, int(round(ms)))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def format_ass_ms(ms: int) -> str:
    ms = max(0, int(round(ms)))
    cs_total = int(round(ms / 10.0))
    hours, rem = divmod(cs_total, 360_000)
    minutes, rem = divmod(rem, 6_000)
    seconds, cs = divmod(rem, 100)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}.{cs:02d}"


def detect_format(path: Path, text: str) -> str:
    ext = path.suffix.lower()
    stripped = text.lstrip()
    if stripped.startswith("WEBVTT"):
        return "vtt"
    if "[Script Info]" in stripped[:500] or "[Events]" in stripped[:4000]:
        return "ass"
    if ext == ".vtt":
        return "vtt"
    if ext in (".ass", ".ssa"):
        return "ass"
    return "srt"


def has_unclosed_markup(text: str) -> bool:
    """Detect unclosed HTML/VTT inline tags or unclosed ASS {...} override blocks."""
    # Check ASS braces
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return True
    if depth != 0:
        return True

    # Strip valid WebVTT inline timestamp tags like <00:01.200> before tag balance check
    cleaned = _VTT_INLINE_TS_RE.sub("", text)

    stack: list[str] = []
    for m in _TAG_TOKEN_RE.finditer(cleaned):
        is_close = bool(m.group(1))
        tag = m.group(2).lower()
        self_close = bool(m.group(3))
        if tag in ("br", "hr", "img") or self_close:
            continue
        if tag not in _ALLOWED_INLINE_TAGS and tag not in ("span", "div", "p", "script"):
            continue
        if not is_close:
            stack.append(tag)
        else:
            if not stack or stack[-1] != tag:
                return True
            stack.pop()
    return len(stack) > 0


def parse_subtitle_file(path: Path) -> SubtitleDocument:
    raw = safe_read_bytes(path)
    size_bytes = len(raw)
    max_cues = get_max_cues()

    try:
        text, encoding, has_bom = decode_subtitle_bytes(raw)
    except ValueError as exc:
        doc = SubtitleDocument(
            format=path.suffix.lower().lstrip(".") or "srt",
            encoding="unknown",
            has_bom=False,
            line_ending="none",
            size_bytes=size_bytes,
        )
        doc.parse_issues.append(
            ParseIssue(
                code="SUB_E002_ENCODING_DECODE_FAIL",
                severity="error",
                message=str(exc),
                auto_fixable=False,
            )
        )
        return doc

    line_ending = detect_line_ending(text)
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    fmt = detect_format(path, norm_text)

    doc = SubtitleDocument(
        format=fmt,
        encoding=encoding,
        has_bom=has_bom,
        line_ending=line_ending,
        size_bytes=size_bytes,
    )

    if fmt == "srt":
        _parse_srt(norm_text, doc, max_cues)
    elif fmt == "vtt":
        _parse_vtt(norm_text, doc, max_cues)
    elif fmt == "ass":
        _parse_ass(norm_text, doc, max_cues)
    else:
        doc.parse_issues.append(
            ParseIssue(
                code="SUB_E001_INVALID_FORMAT",
                severity="error",
                message=f"Unsupported subtitle format '{fmt}'.",
            )
        )

    if len(doc.cues) > max_cues:
        raise SubsyncSecurityError(
            "SUB_SEC_TOO_MANY_CUES",
            f"Cue count ({len(doc.cues)}) exceeds limit ({max_cues}).",
            "Adjust SUBSYNC_GATE_MAX_CUES if needed.",
        )

    return doc


def _parse_srt(text: str, doc: SubtitleDocument, max_cues: int) -> None:
    blocks = re.split(r"\n\s*\n", text.strip()) if text.strip() else []
    cue_seq = 0
    for block in blocks:
        lines = block.split("\n")
        if not lines or all(not ln.strip() for ln in lines):
            continue

        raw_index: int | None = None
        tc_line_idx = 0
        if lines[0].strip().isdigit():
            raw_index = int(lines[0].strip())
            tc_line_idx = 1

        if tc_line_idx >= len(lines):
            doc.parse_issues.append(
                ParseIssue(
                    code="SUB_E004_MALFORMED_TIMECODE",
                    severity="error",
                    message="SRT block missing timecode line.",
                    cue_index=cue_seq + 1,
                )
            )
            continue

        tc_line = lines[tc_line_idx]
        m = _SRT_TC_RE.match(tc_line)
        if not m:
            if "-->" in tc_line or re.search(r"\d{2}:\d{2}:\d{2}", tc_line):
                doc.parse_issues.append(
                    ParseIssue(
                        code="SUB_E004_MALFORMED_TIMECODE",
                        severity="error",
                        message="Malformed SRT timecode line.",
                        cue_index=cue_seq + 1,
                    )
                )
            else:
                doc.parse_issues.append(
                    ParseIssue(
                        code="SUB_E001_INVALID_FORMAT",
                        severity="error",
                        message="Unrecognized SRT block structure.",
                        cue_index=cue_seq + 1,
                    )
                )
            continue

        start_ms, valid_s = _parse_hms_ms(
            bool(m.group("sneg")), int(m.group("sh")), int(m.group("sm")), int(m.group("ss")), m.group("sms")
        )
        end_ms, valid_e = _parse_hms_ms(
            bool(m.group("eneg")), int(m.group("eh")), int(m.group("em")), int(m.group("es")), m.group("ems")
        )
        cue_seq += 1
        if not valid_s or not valid_e:
            doc.parse_issues.append(
                ParseIssue(
                    code="SUB_E004_MALFORMED_TIMECODE",
                    severity="error",
                    message=f"Cue #{cue_seq} has out-of-range timecode components (minutes/seconds >= 60).",
                    cue_index=cue_seq,
                )
            )
        cue_text = "\n".join(lines[tc_line_idx + 1 :])
        doc.cues.append(
            Cue(
                index=cue_seq,
                start_ms=start_ms,
                end_ms=end_ms,
                text=cue_text,
                raw_index=raw_index,
            )
        )
        if len(doc.cues) > max_cues:
            return


def _parse_vtt(text: str, doc: SubtitleDocument, max_cues: int) -> None:
    stripped = text.strip()
    if not stripped.startswith("WEBVTT"):
        doc.parse_issues.append(
            ParseIssue(
                code="SUB_E001_INVALID_FORMAT",
                severity="error",
                message="WebVTT file must start with 'WEBVTT' header.",
            )
        )
        return

    blocks = re.split(r"\n\s*\n", stripped)
    doc.vtt_header = blocks[0]
    cue_seq = 0

    for block in blocks[1:]:
        lines = block.split("\n")
        if not lines or all(not ln.strip() for ln in lines):
            continue
        first = lines[0].strip()
        if first.startswith(("NOTE", "STYLE", "REGION")):
            continue

        cue_id: str | None = None
        tc_line_idx = 0
        if "-->" not in lines[0] and len(lines) >= 2 and "-->" in lines[1]:
            cue_id = lines[0].strip()
            tc_line_idx = 1

        tc_line = lines[tc_line_idx]
        m = _VTT_TC_RE.match(tc_line)
        if not m:
            doc.parse_issues.append(
                ParseIssue(
                    code="SUB_E004_MALFORMED_TIMECODE",
                    severity="error",
                    message="Malformed WebVTT timecode line.",
                    cue_index=cue_seq + 1,
                )
            )
            continue

        sh = int(m.group("sh")) if m.group("sh") is not None else 0
        eh = int(m.group("eh")) if m.group("eh") is not None else 0
        start_ms, valid_s = _parse_hms_ms(bool(m.group("sneg")), sh, int(m.group("sm")), int(m.group("ss")), m.group("sms"))
        end_ms, valid_e = _parse_hms_ms(bool(m.group("eneg")), eh, int(m.group("em")), int(m.group("es")), m.group("ems"))
        cue_seq += 1
        bad_vtt_syntax = (
            m.group("ssep") != "."
            or m.group("esep") != "."
            or len(m.group("sms")) != 3
            or len(m.group("ems")) != 3
        )
        if not valid_s or not valid_e or bad_vtt_syntax:
            doc.parse_issues.append(
                ParseIssue(
                    code="SUB_E004_MALFORMED_TIMECODE",
                    severity="error",
                    message=f"Cue #{cue_seq} has invalid WebVTT timecode syntax or out-of-range components.",
                    cue_index=cue_seq,
                    auto_fixable=bad_vtt_syntax and valid_s and valid_e,
                )
            )
        cue_text = "\n".join(lines[tc_line_idx + 1 :])
        doc.cues.append(
            Cue(
                index=cue_seq,
                start_ms=start_ms,
                end_ms=end_ms,
                text=cue_text,
                cue_id=cue_id,
                vtt_settings=(m.group("settings") or "").strip(),
            )
        )
        if len(doc.cues) > max_cues:
            return


def _parse_ass_tc(tc: str) -> tuple[int | None, bool]:
    m = _ASS_TC_RE.match(tc.strip())
    if not m:
        return None, False
    neg = bool(m.group("neg"))
    h = int(m.group("h"))
    mi = int(m.group("m"))
    s = int(m.group("s"))
    cs = int(m.group("cs"))
    valid = (mi < 60) and (s < 60) and (cs < 100)
    sign = -1 if neg else 1
    total = sign * ((h * 3600 + mi * 60 + s) * 1000 + cs * 10)
    return total, valid


def _parse_ass(text: str, doc: SubtitleDocument, max_cues: int) -> None:
    lines = text.split("\n")
    section = ""
    header_lines: list[str] = []
    event_fields: list[str] = [
        "Layer", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text"
    ]
    cue_seq = 0
    in_events = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.lower()
            if section == "[events]":
                in_events = True
            else:
                in_events = False
                header_lines.append(line)
            continue

        if not in_events:
            header_lines.append(line)
            if section in ("[v4+ styles]", "[v4 styles]") and stripped.startswith("Style:"):
                style_name = stripped[6:].split(",", 1)[0].strip()
                if style_name and style_name not in doc.styles:
                    doc.styles.append(style_name)
            continue

        if stripped.startswith("Format:"):
            event_fields = [f.strip() for f in stripped[7:].split(",")]
            continue

        if stripped.startswith("Dialogue:"):
            raw_vals = stripped[9:].strip()
            parts = raw_vals.split(",", len(event_fields) - 1)
            if len(parts) < len(event_fields):
                doc.parse_issues.append(
                    ParseIssue(
                        code="SUB_E001_INVALID_FORMAT",
                        severity="error",
                        message="Malformed ASS Dialogue line (too few columns).",
                        cue_index=cue_seq + 1,
                    )
                )
                continue
            row = dict(zip(event_fields, parts))
            start_ms, valid_s = _parse_ass_tc(row.get("Start", ""))
            end_ms, valid_e = _parse_ass_tc(row.get("End", ""))
            cue_seq += 1
            if start_ms is None or end_ms is None or not valid_s or not valid_e:
                doc.parse_issues.append(
                    ParseIssue(
                        code="SUB_E004_MALFORMED_TIMECODE",
                        severity="error",
                        message=f"Cue #{cue_seq} has invalid ASS timecode.",
                        cue_index=cue_seq,
                    )
                )
                if start_ms is None or end_ms is None:
                    continue
            try:
                layer = int(row.get("Layer", "0").strip() or "0")
            except ValueError:
                layer = 0
            text_val = row.get("Text", "").replace("\\N", "\n").replace("\\n", "\n")
            doc.cues.append(
                Cue(
                    index=cue_seq,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=text_val,
                    style=row.get("Style", "Default").strip() or "Default",
                    layer=layer,
                    speaker=row.get("Name", "").strip(),
                    ass_extra={
                        "MarginL": row.get("MarginL", "0").strip(),
                        "MarginR": row.get("MarginR", "0").strip(),
                        "MarginV": row.get("MarginV", "0").strip(),
                        "Effect": row.get("Effect", "").strip(),
                    },
                )
            )
            if len(doc.cues) > max_cues:
                return

    doc.ass_header = "\n".join(header_lines).strip()


def sanitize_cue_text_for_write(text: str, strip_html: bool = False) -> str:
    cleaned = _CTRL_NON_WS_RE.sub("", text)
    cleaned = _DANGEROUS_TAG_RE.sub("", cleaned)
    if strip_html:
        cleaned = re.sub(r"</?[a-zA-Z][^>]*>", "", cleaned)
        cleaned = re.sub(r"\{[^}]*\}", "", cleaned)
    return cleaned


def convert_inline_tags(text: str, source_fmt: str, target_fmt: str, preserve_styling: bool) -> tuple[str, list[str]]:
    """Map basic inline styling (italic/bold/underline) across SRT/VTT/ASS."""
    dropped: list[str] = []
    cleaned = _DANGEROUS_TAG_RE.sub("", _CTRL_NON_WS_RE.sub("", text))

    if not preserve_styling:
        stripped = re.sub(r"\{[^}]*\}", "", cleaned)
        stripped = re.sub(r"</?[a-zA-Z][^>]*>", "", stripped)
        if stripped != cleaned:
            dropped.append("inline_styling")
        return stripped, dropped

    if source_fmt == "ass" and target_fmt in ("srt", "vtt"):
        out = cleaned
        if re.search(r"\{\\k[fo]?\d+", out, re.IGNORECASE):
            dropped.append("ass_karaoke_tags")
        if re.search(r"\{\\pos\(|\\move\(|\\an\d", out, re.IGNORECASE):
            dropped.append("ass_positioning_tags")
        out = re.sub(r"\{\\i1\}", "<i>", out)
        out = re.sub(r"\{\\i0\}", "</i>", out)
        out = re.sub(r"\{\\b1\}", "<b>", out)
        out = re.sub(r"\{\\b0\}", "</b>", out)
        out = re.sub(r"\{\\u1\}", "<u>", out)
        out = re.sub(r"\{\\u0\}", "</u>", out)
        rem = re.sub(r"\{[^}]*\}", "", out)
        if rem != out:
            dropped.append("ass_override_tags")
        return rem, dropped

    if source_fmt in ("srt", "vtt") and target_fmt == "ass":
        out = cleaned
        out = re.sub(r"<i>", lambda _: "{\\i1}", out, flags=re.IGNORECASE)
        out = re.sub(r"</i>", lambda _: "{\\i0}", out, flags=re.IGNORECASE)
        out = re.sub(r"<b>", lambda _: "{\\b1}", out, flags=re.IGNORECASE)
        out = re.sub(r"</b>", lambda _: "{\\b0}", out, flags=re.IGNORECASE)
        out = re.sub(r"<u>", lambda _: "{\\u1}", out, flags=re.IGNORECASE)
        out = re.sub(r"</u>", lambda _: "{\\u0}", out, flags=re.IGNORECASE)
        rem = re.sub(r"</?[a-zA-Z][^>]*>", "", out)
        if rem != out:
            dropped.append("html_extended_tags")
        return rem, dropped

    return cleaned, dropped


def serialize_subtitles(
    cues: list[Cue],
    target_format: str,
    line_ending: str = "lf",
    encoding: str = "utf-8",
    ass_header: str = "",
    ass_style_preset: dict[str, Any] | None = None,
    vtt_header: str = "WEBVTT",
) -> bytes:
    nl = "\r\n" if line_ending == "crlf" else "\n"
    fmt = target_format.lower()

    if fmt == "srt":
        blocks: list[str] = []
        for idx, cue in enumerate(cues, start=1):
            num = cue.index if cue.index > 0 else idx
            body = cue.text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
            blocks.append(f"{num}{nl}{format_srt_ms(cue.start_ms)} --> {format_srt_ms(cue.end_ms)}{nl}{body}")
        content = (nl + nl).join(blocks) + nl
    elif fmt == "vtt":
        header = (vtt_header or "WEBVTT").strip()
        if not header.startswith("WEBVTT"):
            header = "WEBVTT"
        blocks = [header]
        for cue in cues:
            settings = f" {cue.vtt_settings}" if cue.vtt_settings else ""
            body = cue.text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
            tc = f"{format_vtt_ms(cue.start_ms)} --> {format_vtt_ms(cue.end_ms)}{settings}"
            if cue.cue_id:
                blocks.append(f"{cue.cue_id}{nl}{tc}{nl}{body}")
            else:
                blocks.append(f"{tc}{nl}{body}")
        content = (nl + nl).join(blocks) + nl
    elif fmt == "ass":
        preset = ass_style_preset or {}
        play_x = int(preset.get("play_res_x", 1920))
        play_y = int(preset.get("play_res_y", 1080))
        font_name = str(preset.get("font_name", "Pretendard"))
        font_size = int(preset.get("font_size", 58))
        margin_v = int(preset.get("margin_v", 60))

        if ass_header.strip():
            header = ass_header.strip().replace("\r\n", "\n").replace("\n", nl)
        else:
            header = nl.join([
                "[Script Info]",
                "ScriptType: v4.00+",
                f"PlayResX: {play_x}",
                f"PlayResY: {play_y}",
                "WrapStyle: 0",
                "ScaledBorderAndShadow: yes",
                "",
                "[V4+ Styles]",
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
                f"Style: Default,{font_name},{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,40,40,{margin_v},1",
            ])

        event_lines = [
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
        for cue in cues:
            ass_text = cue.text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
            ml = cue.ass_extra.get("MarginL", "0")
            mr = cue.ass_extra.get("MarginR", "0")
            mv = cue.ass_extra.get("MarginV", "0")
            eff = cue.ass_extra.get("Effect", "")
            style = cue.style or "Default"
            speaker = cue.speaker or ""
            # Guarantee non-zero ASS duration (>=10ms) if source cue had positive duration
            start_s = format_ass_ms(cue.start_ms)
            end_ms_eff = cue.end_ms
            if cue.duration_ms > 0 and format_ass_ms(end_ms_eff) == start_s:
                end_ms_eff = cue.start_ms + 10
            event_lines.append(
                f"Dialogue: {cue.layer},{start_s},{format_ass_ms(end_ms_eff)},{style},{speaker},{ml},{mr},{mv},{eff},{ass_text}"
            )
        content = header + nl + nl + nl.join(event_lines) + nl
    else:
        raise ValueError(f"Unsupported target format: {target_format}")

    enc = "utf-8-sig" if encoding == "utf-8-sig" else "utf-8"
    return content.encode(enc)
