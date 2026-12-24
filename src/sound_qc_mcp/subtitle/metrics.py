"""Deterministic subtitle text metrics: visible chars, CJK visual width (wcwidth), CPS, CPL."""

from __future__ import annotations

import re
from wcwidth import wcswidth

_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")
_ASS_NEWLINE_RE = re.compile(r"\\[Nn]")


def strip_markup_for_metrics(text: str) -> str:
    """Remove subtitle markup tags (HTML/VTT tags and ASS {...} overrides) for reading metrics."""
    s = _ASS_NEWLINE_RE.sub("\n", text)
    s = _ASS_OVERRIDE_RE.sub("", s)
    s = _HTML_TAG_RE.sub("", s)
    return s


def visible_lines(text: str) -> list[str]:
    plain = strip_markup_for_metrics(text)
    if not plain:
        return []
    return plain.split("\n")


def line_length(line: str, mode: str = "chars") -> int:
    if mode == "visual_width":
        w = wcswidth(line)
        return w if w >= 0 else len(line)
    return len(line)


def visible_char_count(text: str) -> int:
    """Count visible characters excluding markup tags and line breaks."""
    plain = strip_markup_for_metrics(text)
    return len(plain.replace("\n", "").replace("\r", ""))


def cue_cps(text: str, duration_ms: int) -> float:
    if duration_ms <= 0:
        return 0.0
    chars = visible_char_count(text)
    return round(chars / (duration_ms / 1000.0), 2)


def cue_max_cpl(text: str, mode: str = "chars") -> int:
    lines = visible_lines(text)
    if not lines:
        return 0
    return max(line_length(ln, mode=mode) for ln in lines)


def is_unbalanced_two_line_wrap(text: str, mode: str = "chars") -> bool:
    """Flag extreme 2-line imbalance (e.g., orphan short line with ratio >= 4:1 and total >= 16)."""
    lines = [ln.strip() for ln in visible_lines(text) if ln.strip()]
    if len(lines) != 2:
        return False
    l1 = line_length(lines[0], mode=mode)
    l2 = line_length(lines[1], mode=mode)
    if l1 + l2 < 16:
        return False
    shorter = min(l1, l2)
    longer = max(l1, l2)
    if shorter == 0:
        return False
    return (longer / shorter) >= 4.0


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (p / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)
