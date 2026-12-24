"""Data models, profiles, and error/warning taxonomy for subsync-gate-mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Cue:
    index: int
    start_ms: int
    end_ms: int
    text: str
    style: str = "Default"
    layer: int = 0
    speaker: str = ""
    raw_index: int | None = None
    cue_id: str | None = None
    vtt_settings: str = ""
    ass_extra: dict[str, str] = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass
class ParseIssue:
    code: str
    severity: str  # "error" | "warning"
    message: str
    cue_index: int | None = None
    line_number: int | None = None
    measured: dict[str, Any] = field(default_factory=dict)
    threshold: dict[str, Any] = field(default_factory=dict)
    auto_fixable: bool = False


@dataclass
class SubtitleDocument:
    format: str  # "srt" | "vtt" | "ass"
    encoding: str
    has_bom: bool
    line_ending: str  # "lf" | "crlf" | "mixed" | "none"
    size_bytes: int
    cues: list[Cue] = field(default_factory=list)
    styles: list[str] = field(default_factory=list)
    ass_header: str = ""
    vtt_header: str = "WEBVTT"
    parse_issues: list[ParseIssue] = field(default_factory=list)


@dataclass
class AuditProfile:
    name: str
    max_cps: float = 20.0
    min_cps: float | None = None
    max_cpl: int = 42
    cpl_mode: str = "chars"  # "chars" | "visual_width"
    max_lines: int = 2
    min_duration_ms: int = 800
    max_duration_ms: int = 7000
    min_gap_ms: int = 0
    require_utf8_no_bom: bool = False
    media_overflow_tolerance_ms: int = 500


PROFILES: dict[str, AuditProfile] = {
    "youtube": AuditProfile(
        name="youtube",
        max_cps=20.0,
        max_cpl=42,
        cpl_mode="chars",
        max_lines=2,
        min_duration_ms=800,
        max_duration_ms=7000,
        min_gap_ms=0,
    ),
    "netflix_ko": AuditProfile(
        name="netflix_ko",
        max_cps=12.0,
        max_cpl=16,
        cpl_mode="chars",
        max_lines=2,
        min_duration_ms=833,
        max_duration_ms=7000,
        min_gap_ms=83,
    ),
    "netflix_en": AuditProfile(
        name="netflix_en",
        max_cps=20.0,
        max_cpl=42,
        cpl_mode="chars",
        max_lines=2,
        min_duration_ms=833,
        max_duration_ms=7000,
        min_gap_ms=83,
    ),
    "shorts": AuditProfile(
        name="shorts",
        max_cps=22.0,
        max_cpl=22,
        cpl_mode="visual_width",
        max_lines=2,
        min_duration_ms=500,
        max_duration_ms=4000,
        min_gap_ms=0,
    ),
    "bbc": AuditProfile(
        name="bbc",
        max_cps=17.0,
        max_cpl=37,
        cpl_mode="chars",
        max_lines=2,
        min_duration_ms=1000,
        max_duration_ms=6000,
        min_gap_ms=80,
    ),
    "custom": AuditProfile(
        name="custom",
        max_cps=20.0,
        max_cpl=42,
        cpl_mode="chars",
        max_lines=2,
        min_duration_ms=800,
        max_duration_ms=7000,
        min_gap_ms=0,
    ),
}


def resolve_profile(profile_name: str, overrides: dict[str, Any] | None = None) -> AuditProfile:
    key = (profile_name or "youtube").strip().lower()
    if key not in PROFILES:
        raise ValueError(f"Unknown profile '{profile_name}'. Supported: {', '.join(PROFILES)}")
    base = PROFILES[key]
    cfg = AuditProfile(
        name=base.name,
        max_cps=base.max_cps,
        min_cps=base.min_cps,
        max_cpl=base.max_cpl,
        cpl_mode=base.cpl_mode,
        max_lines=base.max_lines,
        min_duration_ms=base.min_duration_ms,
        max_duration_ms=base.max_duration_ms,
        min_gap_ms=base.min_gap_ms,
        require_utf8_no_bom=base.require_utf8_no_bom,
        media_overflow_tolerance_ms=base.media_overflow_tolerance_ms,
    )
    if overrides:
        for k, v in overrides.items():
            if v is None:
                continue
            if k == "max_cps":
                cfg.max_cps = float(v)
            elif k == "min_cps":
                cfg.min_cps = float(v)
            elif k == "max_cpl":
                cfg.max_cpl = int(v)
            elif k == "cpl_mode":
                if v not in ("chars", "visual_width"):
                    raise ValueError("cpl_mode must be 'chars' or 'visual_width'")
                cfg.cpl_mode = str(v)
            elif k == "max_lines":
                cfg.max_lines = int(v)
            elif k == "min_duration_ms":
                cfg.min_duration_ms = int(v)
            elif k == "max_duration_ms":
                cfg.max_duration_ms = int(v)
            elif k == "min_gap_ms":
                cfg.min_gap_ms = int(v)
            elif k == "require_utf8_no_bom":
                cfg.require_utf8_no_bom = bool(v)
    return cfg
