"""Sound QC MCP server (stdio) built on the official MCP Python SDK (FastMCP).

Six agent-facing tools:
  sound_qc_list_presets, sound_qc_analyze, sound_qc_fix, sound_qc_batch,
  sound_qc_create_review_link, sound_qc_check_credits

Local analysis and fixing run fully offline and never need an API key.
Review links are created by uploading to a Sound QC web server (SOUND_QC_API_URL).
"""
from __future__ import annotations

import logging
import ipaddress
import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, engine

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
log = logging.getLogger("sound_qc_mcp")

Preset = Literal["youtube", "podcast", "vocal_lecture", "broadcast"]
SUPPORTED_EXTS = engine.AUDIO_EXTS | engine.VIDEO_EXTS
DEFAULT_API_URL = "http://127.0.0.1:8765"
MAX_PATH_LEN = 4096

mcp = FastMCP(
    "sound-qc",
    instructions=(
        "Sound QC checks and fixes audio loudness for delivery. Recommended order: "
        "sound_qc_list_presets (if platform unknown) -> sound_qc_analyze -> sound_qc_fix (or sound_qc_batch for a folder) -> "
        "sound_qc_analyze on the output to verify -> sound_qc_create_review_link only if a client "
        "review link is requested. Local analyze/fix are free, offline and never modify the source file."
    ),
)
try:
    mcp._mcp_server.version = __version__  # report the package version instead of the SDK version
except Exception:
    pass


# --------------------------------------------------------------------------- errors
class ToolInputError(Exception):
    """User/agent input problem with an actionable message."""

    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def _err(e: Exception) -> dict:
    if isinstance(e, ToolInputError):
        out = {"ok": False, "error": e.code, "message": e.message}
        if e.hint:
            out["hint"] = e.hint
        return out
    if isinstance(e, engine.MediaError):
        return {"ok": False, "error": "unreadable_media",
                "message": "The file could not be read as audio/video by FFmpeg.",
                "hint": "Check that the file is a valid, non-corrupt audio or video file with an audio track."}
    if isinstance(e, FileNotFoundError):
        fn = os.path.basename(str(getattr(e, "filename", "") or "")).lower()
        if fn.startswith(("ffmpeg", "ffprobe")) or str(getattr(e, "filename", "")) in (engine.FFMPEG, engine.FFPROBE):
            return {"ok": False, "error": "ffmpeg_missing", "message": "ffmpeg/ffprobe was not found.",
                    "hint": "Install FFmpeg and make sure ffmpeg and ffprobe are on PATH."}
        return {"ok": False, "error": "file_not_found", "message": "A file needed for processing was not found.",
                "hint": "Check that file_path and output_dir still exist, then retry."}
    if isinstance(e, PermissionError):
        return {"ok": False, "error": "permission_denied", "message": "Permission denied while reading or writing a file.",
                "hint": "Check file and folder permissions, or choose a writable output_dir."}
    log.exception("unexpected error")
    return {"ok": False, "error": "internal_error", "message": f"{type(e).__name__}: processing failed."}


def _jsonable(obj: Any) -> Any:
    """Make engine output JSON-safe (numpy scalars, NaN/inf -> None)."""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if hasattr(obj, "item") and not isinstance(obj, (str, bytes)):
        try:
            obj = obj.item()
        except Exception:
            return str(obj)
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


# --------------------------------------------------------------------------- config / paths
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _allowed_roots() -> list[Path] | None:
    """None = unrestricted. If SOUND_QC_ALLOWED_DIRS is set but empty/invalid, deny everything (fail closed)."""
    if "SOUND_QC_ALLOWED_DIRS" not in os.environ:
        return None
    raw = os.environ.get("SOUND_QC_ALLOWED_DIRS", "")
    return [Path(p.strip()).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _is_unc(raw: str) -> bool:
    r = raw.strip()
    return r.startswith(("\\", "//"))


def _within(p: Path, roots: list[Path] | None) -> bool:
    if roots is None:
        return True
    return any(p == r or r in p.parents for r in roots)


def _check_ffmpeg() -> None:
    missing = [n for n, b in (("ffmpeg", engine.FFMPEG), ("ffprobe", engine.FFPROBE))
               if shutil.which(b) is None and not Path(b).is_file()]
    if missing:
        raise ToolInputError("ffmpeg_missing", f"{' and '.join(missing)} not found on this machine.",
                             "Install FFmpeg (e.g. 'brew install ffmpeg', 'apt install ffmpeg', "
                             "'winget install ffmpeg') or set FFMPEG/FFPROBE to its path.")


def resolve_input(file_path: str, require_ffmpeg: bool = True) -> Path:
    if not isinstance(file_path, str) or not file_path.strip():
        raise ToolInputError("invalid_path", "file_path is empty.", "Pass the absolute path of a local audio/video file.")
    if len(file_path) > MAX_PATH_LEN or "\x00" in file_path:
        raise ToolInputError("invalid_path", "file_path is invalid (too long or contains NUL).")
    if "://" in file_path:
        raise ToolInputError("invalid_path", "Only local file paths are supported, not URLs.",
                             "Download the file first, then pass its local path.")
    if _is_unc(file_path):
        raise ToolInputError("invalid_path", "Network (UNC) paths are not supported.",
                             "Copy the file to a local folder and pass that local path.")
    p = Path(file_path.strip()).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    roots = _allowed_roots()
    try:
        # Pre-check the normalized (not yet symlink-resolved) path so files outside the allow-list
        # get the same answer whether or not they exist (no existence oracle).
        if not _within(Path(os.path.normpath(str(p))), roots):
            raise ToolInputError("path_not_allowed",
                                 "This file is outside the folders allowed by SOUND_QC_ALLOWED_DIRS.",
                                 "Move the file into an allowed folder or ask the user to extend SOUND_QC_ALLOWED_DIRS.")
        rp = p.resolve(strict=True)  # resolves symlinks and '..' before the final allow-list check
    except ToolInputError:
        raise
    except (FileNotFoundError, RuntimeError, OSError):
        raise ToolInputError("file_not_found", f"File not found: {file_path}",
                             "Check the path and use an absolute path.")
    if not _within(rp, roots):
        raise ToolInputError("path_not_allowed", "This file is outside the folders allowed by SOUND_QC_ALLOWED_DIRS.",
                             "Move the file into an allowed folder or ask the user to extend SOUND_QC_ALLOWED_DIRS.")
    if rp.is_dir():
        raise ToolInputError("not_a_file", f"Path is a directory, not a media file: {file_path}",
                             "Pass the path of one media file inside that directory.")
    if not rp.is_file():
        raise ToolInputError("not_a_file", f"Path is not a regular file: {file_path}")
    ext = rp.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise ToolInputError("unsupported_format", f"Unsupported file extension '{ext or '(none)'}'.",
                             "Supported: " + ", ".join(sorted(SUPPORTED_EXTS)))
    try:
        size = rp.stat().st_size
    except PermissionError:
        raise ToolInputError("permission_denied", "Permission denied while reading the file.")
    if size == 0:
        raise ToolInputError("empty_file", "The file is empty (0 bytes).", "Ask the user for a valid media file.")
    max_mb = _env_float("SOUND_QC_MAX_FILE_MB", 2048.0)
    if size > max_mb * 1024 * 1024:
        raise ToolInputError("file_too_large", f"File is {size / 1048576:.1f} MB; limit is {max_mb:.0f} MB.",
                             "Split the file or raise SOUND_QC_MAX_FILE_MB.")
    if require_ffmpeg:
        _check_ffmpeg()
    return rp


def _check_preset(preset: str) -> str:
    if not isinstance(preset, str) or preset not in engine.PRESETS:
        raise ToolInputError("unknown_preset", f"Unknown preset '{preset}'.", "Use one of: " + ", ".join(engine.PRESETS))
    return preset


def _check_track(track: int) -> int:
    if isinstance(track, bool) or not isinstance(track, int) or track < 0 or track > 31:
        raise ToolInputError("invalid_track", "audio_track must be an integer between 0 and 31.")
    return track


def resolve_output_dir(src: Path, output_dir: str | None) -> Path:
    if output_dir is not None and (not isinstance(output_dir, str) or "\x00" in output_dir
                                   or len(output_dir) > MAX_PATH_LEN):
        raise ToolInputError("invalid_output_dir", "output_dir is invalid.")
    if output_dir and _is_unc(output_dir):
        raise ToolInputError("invalid_output_dir", "Network (UNC) paths are not supported for output_dir.")
    if output_dir:
        output_dir = output_dir.strip() or None
    if output_dir:
        d = Path(output_dir).expanduser()
    elif os.environ.get("SOUND_QC_OUTPUT_DIR"):
        d = Path(os.environ["SOUND_QC_OUTPUT_DIR"]).expanduser()
    else:
        d = src.parent / "sound_qc_output"
    if not d.is_absolute():
        d = Path.cwd() / d
    try:
        d = d.resolve()
    except (OSError, RuntimeError):
        raise ToolInputError("invalid_output_dir", "output_dir could not be resolved.")
    roots = _allowed_roots()
    if not _within(d, roots):
        raise ToolInputError("path_not_allowed", "output_dir is outside the folders allowed by SOUND_QC_ALLOWED_DIRS.",
                             "Omit output_dir to use <source folder>/sound_qc_output, or choose a folder inside the allowed dirs.")
    if d.exists() and not d.is_dir():
        raise ToolInputError("invalid_output_dir", f"output_dir exists and is not a directory: {output_dir}",
                             "Pass a directory path, or omit output_dir to use <source folder>/sound_qc_output.")
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ToolInputError("invalid_output_dir", f"Cannot create output_dir ({e.strerror}).")
    if not os.access(d, os.W_OK):
        raise ToolInputError("invalid_output_dir", "output_dir is not writable.")
    return d


_WIN_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM\d|LPT\d)$", re.IGNORECASE)


def _safe_stem(src: Path) -> str:
    stem = re.sub(r"[^\w\-. ]+", "_", src.stem, flags=re.UNICODE).strip("-. ") or "audio"
    if _WIN_RESERVED.match(stem):
        stem = "_" + stem
    return stem[:80]


# --------------------------------------------------------------------------- core ops
def _metrics(a: dict) -> dict:
    m = a.get("metrics") or {}
    issues = a.get("issues") or []
    bg = m.get("background_type") or m.get("background") or m.get("background_class")
    return {
        "integrated_lufs": a.get("integrated_lufs"),
        "true_peak_dbtp": a.get("true_peak_dbtp"),
        "lra_lu": a.get("lra_lu"),
        "noise_floor_db": a.get("noise_floor_db"),
        "clip_event_count": a.get("clip_event_count"),
        "silent": a.get("silent"),
        "background": bg,
        "score": a.get("score"),
        "grade": a.get("grade"),
        "issue_count": len(issues),
        "warning_or_error_count": sum(1 for i in issues if i.get("severity") in ("warning", "error")),
    }


def _delta(before: dict, after: dict) -> dict:
    out = {}
    for k in ("integrated_lufs", "true_peak_dbtp", "lra_lu", "noise_floor_db", "score"):
        b, a = before.get(k), after.get(k)
        if isinstance(b, (int, float)) and isinstance(a, (int, float)):
            out[k] = round(a - b, 2)
    return out


def do_analyze(file_path: str, preset: str = "youtube", include_waveform: bool = False, audio_track: int = 0) -> dict:
    try:
        src = resolve_input(file_path)
        _check_preset(preset)
        _check_track(audio_track)
        a = engine.analyze(str(src), preset, audio_track)
        a.pop("waveform", None) if not include_waveform else None
        P = engine.PRESETS[preset]
        keys = ("type", "issue_type", "severity", "message_en", "message_ko", "start_sec", "end_sec",
                "measured_value", "threshold_value", "deduction_points")
        issues = [{k: i.get(k) for k in keys if i.get(k) is not None} for i in a.get("issues", [])]
        passes = a.get("score", 0) >= 85 and not any(i.get("severity") == "error" for i in a.get("issues", []))
        return _jsonable({
            "ok": True,
            "file": str(src),
            "preset": preset,
            "preset_targets": {"target_lufs": P["target_lufs"], "tolerance_lu": P["tol"],
                               "true_peak_max_dbtp": P["tp_max"]},
            "duration_sec": round(a.get("duration_sec") or 0, 3),
            "media": {k: a["meta"].get(k) for k in ("media_type", "audio_codec", "sample_rate", "channels")}
                     | {"audio_tracks": len(a["meta"].get("tracks") or [])},
            "metrics": _metrics(a),
            "passes_spec": bool(passes),
            "issues": issues,
            "summary_en": a.get("summary_en"),
            "summary_ko": a.get("summary_ko"),
            "next_step": ("Specs look fine; no fix needed unless the user wants changes." if passes else
                          "Issues found: call sound_qc_fix with the same file_path and preset "
                          "(voice_cleanup=true for noisy speech)."),
            **({"waveform": a.get("waveform")} if include_waveform else {}),
        })
    except Exception as e:  # structured, actionable errors for agents
        return _err(e)


def _do_fix_v01(file_path: str, preset: str = "youtube", voice_cleanup: bool = False, output_dir: str | None = None,
           audio_track: int = 0) -> dict:
    tmp = None
    try:
        src = resolve_input(file_path)
        _check_preset(preset)
        _check_track(audio_track)
        out_dir = resolve_output_dir(src, output_dir)
        before = engine.analyze(str(src), preset, audio_track)
        tmp = Path(tempfile.mkdtemp(prefix=".sqc_", dir=out_dir))
        res = engine.normalize(str(src), preset, str(tmp), analysis=before, track=audio_track,
                               voice_cleanup=bool(voice_cleanup))
        if res.get("skipped"):
            return {"ok": False, "error": "skipped", "reason": res.get("reason"), "file": str(src),
                    "message": "The file is silent or shorter than 0.4 s, so no correction was applied."}
        produced = Path(res["output_path"])
        suffix = f"_{preset}_fixed" + ("_vc" if voice_cleanup else "")
        final = out_dir / f"{_safe_stem(src)}{suffix}{produced.suffix}"
        n = 2
        while final.exists() or final.resolve() == src:
            final = out_dir / f"{_safe_stem(src)}{suffix}_{n}{produced.suffix}"
            n += 1
        shutil.move(str(produced), str(final))
        after = res["after"]
        mb, ma = _metrics(before), _metrics(after)
        return _jsonable({
            "ok": True,
            "source_file": str(src),
            "output_path": str(final),
            "original_preserved": True,
            "preset": preset,
            "voice_cleanup": bool(voice_cleanup),
            "mode": res.get("mode"),
            "passed": bool(res.get("passed")),
            "passes_spec": bool(res.get("passed")),
            "before": mb,
            "after": ma,
            "delta": _delta(mb, ma),
            "notes": res.get("notes"),
            "remaining_issues": [{"issue_type": i.get("type") or i.get("issue_type"), "severity": i.get("severity"),
                                  "message_en": i.get("message_en")}
                                 for i in after.get("issues", []) if i.get("severity") in ("warning", "error")],
            "next_step": ("Output meets the preset. Offer sound_qc_create_review_link only if the user wants to share "
                          "it with a client." if res.get("passed") else
                          "Output did not fully meet the preset; inspect remaining_issues and report them."),
        })
    except Exception as e:
        return _err(e)
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def do_list_presets() -> dict:
    return {"ok": True, "default": "youtube", "presets": {
        k: {"label": v["label_en"], "label_ko": v["label_ko"], "target_lufs": v["target_lufs"],
            "tolerance_lu": v["tol"], "true_peak_max_dbtp": v["tp_max"], "lra_range_lu": list(v["lra"])}
        for k, v in engine.PRESETS.items()},
        "usage": "Pass the preset name to sound_qc_analyze / sound_qc_fix."}


# --------------------------------------------------------------------------- remote (review server / cloud)
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")


class _Resp:
    def __init__(self, status_code: int, body: bytes):
        self.status_code, self._body = status_code, body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", "replace")

    def json(self):
        import json
        return json.loads(self._body.decode("utf-8"))

def _api_base() -> str:
    raw = (os.environ.get("SOUND_QC_API_URL") or DEFAULT_API_URL).strip().rstrip("/")
    u = urlparse(raw)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ToolInputError("invalid_api_url", "SOUND_QC_API_URL must be an http(s) URL without embedded credentials.")
    host = u.hostname.lower()
    if host == "169.254.169.254" or host.startswith("169.254.") or host == "metadata.google.internal":
        raise ToolInputError("invalid_api_url", "SOUND_QC_API_URL points to a link-local/metadata address, which is not allowed.")
    if not _is_local(raw) and u.scheme != "https":
        raise ToolInputError("invalid_api_url", "Remote SOUND_QC_API_URL must use https (plain http is allowed only for localhost).",
                             "Use an https URL, or run a local Sound QC server on http://127.0.0.1:8765.")
    return raw


def _is_local(base: str) -> bool:
    host = (urlparse(base).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _api_key() -> str | None:
    return (os.environ.get("SOUND_QC_API_KEY") or "").strip() or None


def _headers(base: str) -> dict:
    """Attach the API key only to https servers, or to localhost when explicitly allowed."""
    h = {"User-Agent": f"sound-qc-mcp/{__version__}"}
    key = _api_key()
    if key:
        local_ok = os.environ.get("SOUND_QC_SEND_KEY_TO_LOCAL", "").strip() == "1"
        if (not _is_local(base) and urlparse(base).scheme == "https") or (_is_local(base) and local_ok):
            h["Authorization"] = f"Bearer {key}"
    return h


def _redact(text: str) -> str:
    key = _api_key()
    return text.replace(key, "***") if key else text


def do_create_review_link(file_path: str, preset: str = "youtube", voice_cleanup: bool = False,
                          title: str | None = None) -> dict:
    import httpx
    try:
        src = resolve_input(file_path, require_ffmpeg=False)
        _check_preset(preset)
        base = _api_base()
        if title is not None:
            title = re.sub(r"[\x00-\x1f]", " ", str(title))[:120]
        timeout = httpx.Timeout(_env_float("SOUND_QC_HTTP_TIMEOUT", 600.0), connect=5.0)
        data = {"preset": preset, "voice_cleanup": "true" if voice_cleanup else "false"}
        if title:
            data["title"] = title
        limit = int(_env_float("SOUND_QC_MAX_RESPONSE_MB", 8.0) * 1024 * 1024)
        with httpx.Client(timeout=timeout, headers=_headers(base), follow_redirects=False, trust_env=False) as c:
            with open(src, "rb") as f:
                with c.stream("POST", f"{base}/api/jobs", data=data,
                              files={"file": (src.name, f, "application/octet-stream")}) as resp:
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf += chunk
                        if len(buf) > limit:
                            return {"ok": False, "error": "response_too_large",
                                    "message": "Sound QC server response exceeded the size limit."}
                    status = resp.status_code
        r = _Resp(status, bytes(buf))
        if 300 <= r.status_code < 400:
            return {"ok": False, "error": "unexpected_redirect", "status_code": r.status_code,
                    "message": "The Sound QC server redirected the request; redirects are not followed.",
                    "hint": "Set SOUND_QC_API_URL to the final server URL."}
        if r.status_code in (401, 403):
            return {"ok": False, "error": "unauthorized", "message": "The Sound QC server rejected the API key.",
                    "hint": "Check SOUND_QC_API_KEY, or use local sound_qc_analyze / sound_qc_fix which need no key."}
        if r.status_code == 402:
            return {"ok": False, "error": "insufficient_credits", "message": "Not enough Sound QC cloud credits.",
                    "hint": "Use local sound_qc_fix, or ask the user to top up credits."}
        if r.status_code == 413:
            return {"ok": False, "error": "file_too_large", "message": "The Sound QC server rejected the file as too large.",
                    "hint": "Use local sound_qc_fix, or upload a smaller file."}
        if r.status_code >= 400:
            return {"ok": False, "error": "server_error", "status_code": r.status_code,
                    "message": f"Sound QC server returned HTTP {r.status_code}."}
        try:
            p = r.json()
        except ValueError:
            p = None
        if not isinstance(p, dict):
            return {"ok": False, "error": "unexpected_response", "message": "Server response was not a JSON object."}
        job = p.get("job") if isinstance(p.get("job"), dict) else {}
        share = p.get("share") if isinstance(p.get("share"), dict) else {}
        job_id = job.get("id") or p.get("job_id")
        token = share.get("share_token") or p.get("share_token") or job.get("share_token")
        if not job_id or not token:
            return {"ok": False, "error": "unexpected_response", "message": "Server response had no job id or share token."}
        if not (_ID_RE.match(str(job_id)) and _ID_RE.match(str(token))):
            return {"ok": False, "error": "unexpected_response",
                    "message": "Server returned a job id or share token with an unexpected format."}
        rep = p.get("report") if isinstance(p.get("report"), dict) else {}
        return _jsonable({
            "ok": True,
            "server": base,
            "server_mode": "local_self_hosted" if _is_local(base) else "remote",
            "job_id": job_id,
            "preset": preset,
            "review_url": f"{base}/review/{token}",
            "report_url": f"{base}/report/{job_id}",
            "score_before": rep.get("pass_score"),
            "score_after": rep.get("normalized_score"),
            "expires_at": share.get("share_expires_at") if isinstance(share.get("share_expires_at"), str) else None,
            "note": "Anyone with review_url can open it (unless a PIN is set in the web app). "
                    "Share only with intended reviewers.",
        })
    except ToolInputError as e:
        return _err(e)
    except Exception as e:
        if type(e).__name__ in ("ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "TimeoutException",
                                "RemoteProtocolError", "NetworkError", "PoolTimeout"):
            base = os.environ.get("SOUND_QC_API_URL") or DEFAULT_API_URL
            return {"ok": False, "error": "review_server_unreachable",
                    "message": f"No Sound QC review server answered at {base} ({type(e).__name__}).",
                    "fallback": "Run sound_qc_fix locally and deliver the output_path file directly.",
                    "hint": "Start the self-hosted Sound QC web server, or set SOUND_QC_API_URL to a running server. "
                            "Hosted permanent review links and PDF reports are a planned cloud feature."}
        return _err(e)


def do_check_credits() -> dict:
    import httpx
    key = _api_key()
    try:
        base = _api_base()
    except ToolInputError as e:
        return _err(e)
    out: dict[str, Any] = {
        "ok": True,
        "mode": "cloud_credits" if key else "local_free",
        "api_key_configured": bool(key),
        "review_server": base,
        "free_local_capabilities": ["sound_qc_list_presets", "sound_qc_analyze",
                                    "sound_qc_fix (including voice_cleanup)",
                                    "review links on a self-hosted Sound QC server"],
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=3.0), headers=_headers(base), follow_redirects=False,
                          trust_env=False) as c:
            h = c.get(f"{base}/api/health")
            out["review_server_reachable"] = h.status_code < 500
            if key:
                cr = c.get(f"{base}/api/credits")
                if cr.status_code == 200:
                    body = cr.json()
                    out["credits"] = {k: body.get(k) for k in ("plan", "credits_remaining", "credits") if k in body}
                elif cr.status_code in (401, 403):
                    out["credits"] = "invalid_api_key"
                else:
                    out["credits"] = "not_available_on_this_server"
    except Exception:
        out["review_server_reachable"] = False
    out["message"] = ("SOUND_QC_API_KEY is configured; the key itself is never returned." if key else
                      "Running in free local mode: analysis, fixes and voice cleanup are unlimited and offline. "
                      "SOUND_QC_API_KEY is only needed for hosted cloud features (planned).")
    return out


# ===========================================================================
# v0.2.0: fix with silence trimming / video preservation, and folder batch gate
# ===========================================================================
from . import pipeline  # noqa: E402

BATCH_MODES = ("analyze", "fix_failed", "fix_all")


def _pipeline_err(e: Exception) -> dict | None:
    if isinstance(e, pipeline.PipelineError):
        out = {"ok": False, "error": e.code, "message": e.message}
        if e.hint:
            out["hint"] = e.hint
        return out
    if isinstance(e, engine.MediaError) and str(e).startswith("audio track"):
        return {"ok": False, "error": "invalid_track", "message": "The requested audio track does not exist."}
    return None


def _check_silence_params(threshold_db: float, min_silence_sec: float) -> tuple[float, float]:
    try:
        t, m = float(threshold_db), float(min_silence_sec)
    except (TypeError, ValueError):
        raise ToolInputError("invalid_silence_params", "silence_threshold_db and min_silence_sec must be numbers.")
    if not (math.isfinite(t) and math.isfinite(m)):
        raise ToolInputError("invalid_silence_params", "silence_threshold_db and min_silence_sec must be finite numbers.")
    if not (-80.0 <= t <= -10.0):
        raise ToolInputError("invalid_silence_params", f"silence_threshold_db={t} is out of range.",
                             "Use a value between -80 and -10 dBFS (default -40).")
    if not (0.2 <= m <= 10.0):
        raise ToolInputError("invalid_silence_params", f"min_silence_sec={m} is out of range.",
                             "Use a value between 0.2 and 10 seconds (default 0.8).")
    return t, m


def _check_disk_space(out_dir: Path, src: Path) -> None:
    """Require free space for roughly 3x the source size (fixed output + temporary PCM files)."""
    try:
        free = shutil.disk_usage(out_dir).free
        need = max(64 * 1024 * 1024, 3 * src.stat().st_size)
    except OSError:
        return
    if free < need:
        raise ToolInputError("insufficient_disk_space",
                             f"Only {free / 1048576:.0f} MB free in the output folder; about {need / 1048576:.0f} MB is needed.",
                             "Free disk space or choose another output_dir.")


def _passes(a: dict) -> bool:
    return bool(a.get("score", 0) >= 85 and not any(i.get("severity") == "error" for i in a.get("issues", [])))


def _unique_path(out_dir: Path, stem: str, suffix: str, ext: str, src: Path) -> Path:
    final = out_dir / f"{stem}{suffix}{ext}"
    n = 2
    while final.exists() or final.is_symlink() or final.resolve() == src.resolve():
        final = out_dir / f"{stem}{suffix}_{n}{ext}"
        n += 1
    return final


def _fix_core(src: Path, preset: str, voice_cleanup: bool, out_dir: Path, audio_track: int,
              preserve_video: bool | None, trim_silence: bool, silence_threshold_db: float,
              min_silence_sec: float, name_tag: str = "fixed") -> dict:
    """Fix one already-resolved file. Raises ToolInputError / PipelineError / MediaError."""
    meta = engine.probe(str(src))
    is_video = meta.get("media_type") == "video"
    keep_video = (is_video if preserve_video is None else bool(preserve_video)) and is_video
    if is_video and keep_video and trim_silence:
        raise ToolInputError(
            "av_sync_conflict",
            "trim_silence=true cannot be combined with keeping the video on a video file, because cutting "
            "audio would break A/V sync.",
            "Set preserve_video=false to export trimmed, fixed audio only, or set trim_silence=false to keep "
            "the video with its timing unchanged.")
    thr, min_sil = _check_silence_params(silence_threshold_db, min_silence_sec)
    tracks = meta.get("tracks") or []
    if audio_track >= len(tracks):
        raise ToolInputError("invalid_track", f"audio_track {audio_track} does not exist (file has {len(tracks)} audio track(s)).",
                             "Use audio_track=0 for the first audio track.")
    pipeline.check_duration_limit(str(src))
    _check_disk_space(out_dir, src)
    before = engine.analyze(str(src), preset, audio_track)
    tmp = Path(tempfile.mkdtemp(prefix=".sqc_", dir=out_dir))
    try:
        work, work_track = src, audio_track
        trim_info = None
        if trim_silence:
            tw = tmp / "trimmed.wav"
            trim_info = pipeline.trim_silence_to_wav(str(src), str(tw), audio_track, thr, min_sil)
            work, work_track = tw, 0
        elif is_video and not keep_video and audio_track != 0:
            ew = tmp / "track.wav"
            pipeline.extract_audio_track(str(src), str(ew), audio_track)
            work, work_track = ew, 0
        norm_dir = tmp / "norm"
        norm_dir.mkdir()
        res = engine.normalize(str(work), preset, str(norm_dir), analysis=None if work != src else before,
                               track=work_track, voice_cleanup=bool(voice_cleanup))
        if res.get("skipped"):
            raise ToolInputError("skipped", "The file is silent or shorter than 0.4 s, so no correction was applied.")
        produced = Path(res["output_path"])
        video_info = None
        if is_video and keep_video:
            fixed_audio = produced
            if pipeline.is_video_file(produced) or engine.probe(str(produced)).get("media_type") == "video":
                fa = tmp / "fixed_audio.wav"
                pipeline.extract_audio_track(str(produced), str(fa), 0)
                fixed_audio = fa
            out_ext = pipeline.choose_video_container(src.suffix, pipeline.media_streams(str(src))["video_codecs"])
            remuxed = tmp / ("remux" + out_ext)
            video_info = pipeline.remux_fixed_audio(str(src), str(fixed_audio), str(remuxed), audio_track)
            produced = remuxed
        elif is_video and not keep_video and engine.probe(str(produced)).get("media_type") == "video":
            fa = tmp / "fixed_audio.wav"
            pipeline.extract_audio_track(str(produced), str(fa), 0)
            produced = fa
        suffix = f"_{preset}_{name_tag}" + ("_vc" if voice_cleanup else "") + ("_trim" if trim_silence else "")
        final = _unique_path(out_dir, _safe_stem(src), suffix, produced.suffix, src)
        shutil.move(str(produced), str(final))
        after = engine.analyze(str(final), preset, 0)
        mb, ma = _metrics(before), _metrics(after)
        out = {
            "ok": True,
            "source_file": str(src),
            "output_path": str(final),
            "original_preserved": True,
            "media_type": "video" if is_video else "audio",
            "output_media_type": "video" if (is_video and keep_video) else "audio",
            "preset": preset,
            "voice_cleanup": bool(voice_cleanup),
            "mode": res.get("mode"),
            "passed": bool(res.get("passed")),  # same meaning as v0.1: loudness + true peak within preset
            "passes_spec": _passes(after),  # full QC: score >= 85 and no error-level issue
            "before": mb,
            "after": ma,
            "delta": _delta(mb, ma),
            "notes": res.get("notes"),
            "remaining_issues": [{"issue_type": i.get("type") or i.get("issue_type"), "severity": i.get("severity"),
                                  "message_en": i.get("message_en")}
                                 for i in after.get("issues", []) if i.get("severity") in ("warning", "error")],
        }
        if is_video:
            out["video_preserved"] = bool(keep_video)
            if video_info:
                out["video"] = video_info
                extra = []
                if video_info["source_audio_tracks"] > 1:
                    extra.append("other_audio_tracks_dropped")
                if video_info.get("subtitles_dropped"):
                    extra.append("subtitles_dropped")
                if extra:
                    out["notes"] = sorted(set((out["notes"] or []) + extra))
        if trim_silence:
            out["silence_trim"] = trim_info
            out["duration_before_sec"] = trim_info["duration_before_sec"]
            out["duration_after_sec"] = round(float(after.get("duration_sec") or trim_info["duration_after_sec"]), 3)
            out["trimmed_sec"] = trim_info["trimmed_sec"]
        out["next_step"] = ("Output meets the preset. Offer sound_qc_create_review_link only if the user wants to share "
                            "it with a client." if out["passed"] else
                            "Output did not fully meet the preset; inspect remaining_issues and report them.")
        return _jsonable(out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def do_fix(file_path: str, preset: str = "youtube", voice_cleanup: bool = False, output_dir: str | None = None,
           audio_track: int = 0, preserve_video: bool | None = None, trim_silence: bool = False,
           silence_threshold_db: float = -40.0, min_silence_sec: float = 0.8) -> dict:
    try:
        src = resolve_input(file_path)
        _check_preset(preset)
        _check_track(audio_track)
        if preserve_video is not None and not isinstance(preserve_video, bool):
            raise ToolInputError("invalid_parameter", "preserve_video must be true, false or omitted.")
        out_dir = resolve_output_dir(src, output_dir)
        return _fix_core(src, preset, bool(voice_cleanup), out_dir, audio_track, preserve_video, bool(trim_silence),
                         silence_threshold_db, min_silence_sec)
    except Exception as e:
        if isinstance(e, ToolInputError) and str(e.code) == "skipped":
            return {"ok": False, "error": "skipped", "reason": "silent_or_too_short", "file": file_path,
                    "message": e.message}
        pe = _pipeline_err(e)
        return pe if pe else _err(e)


# --------------------------------------------------------------------------- batch
def resolve_input_dir(dir_path: str) -> Path:
    if not isinstance(dir_path, str) or not dir_path.strip():
        raise ToolInputError("invalid_path", "dir_path is empty.", "Pass the absolute path of a local folder.")
    if len(dir_path) > MAX_PATH_LEN or "\x00" in dir_path:
        raise ToolInputError("invalid_path", "dir_path is invalid (too long or contains NUL).")
    if "://" in dir_path:
        raise ToolInputError("invalid_path", "Only local folder paths are supported, not URLs.")
    if _is_unc(dir_path):
        raise ToolInputError("invalid_path", "Network (UNC) paths are not supported.",
                             "Copy the folder to a local disk and pass that local path.")
    p = Path(dir_path.strip()).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    roots = _allowed_roots()
    if not _within(Path(os.path.normpath(str(p))), roots):
        raise ToolInputError("path_not_allowed", "This folder is outside the folders allowed by SOUND_QC_ALLOWED_DIRS.",
                             "Use a folder inside the allowed dirs or ask the user to extend SOUND_QC_ALLOWED_DIRS.")
    if p.is_symlink():
        raise ToolInputError("symlink_not_allowed", "dir_path is a symbolic link.",
                             "Pass the real folder path instead of a link.")
    try:
        rp = p.resolve(strict=True)
    except (FileNotFoundError, RuntimeError, OSError):
        raise ToolInputError("folder_not_found", f"Folder not found: {dir_path}", "Check the path and use an absolute path.")
    if not _within(rp, roots):
        raise ToolInputError("path_not_allowed", "This folder is outside the folders allowed by SOUND_QC_ALLOWED_DIRS.")
    if not rp.is_dir():
        raise ToolInputError("not_a_folder", f"Path is not a folder: {dir_path}",
                             "For a single file use sound_qc_analyze or sound_qc_fix.")
    return rp


def resolve_batch_output_dir(root: Path, output_dir: str | None) -> Path:
    if output_dir is None or (isinstance(output_dir, str) and not output_dir.strip()):
        target = root / "sound_qc_output"
        return resolve_output_dir(root / "_placeholder", str(target))
    return resolve_output_dir(root / "_placeholder", output_dir)


def _is_link_like(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        # Windows: only symlinks (0xA000000C) and junctions/mount points (0xA0000003); cloud placeholder
        # files (OneDrive etc.) also carry FILE_ATTRIBUTE_REPARSE_POINT and must not be skipped.
        tag = getattr(st, "st_reparse_tag", 0)
        if tag in (0xA000000C, 0xA0000003):
            return True
    except OSError:
        return True
    return False


def scan_media_folder(root: Path, recursive: bool, exclude_dirs: list[Path]) -> dict:
    files: list[Path] = []
    skipped = {"symlinks": 0, "unsupported": 0, "previous_outputs": 0, "output_dirs": 0}
    scanned = 0
    truncated_scan = False

    def excluded(d: Path) -> bool:
        try:
            rd = d.resolve()
        except OSError:
            return True
        return any(rd == e or e in rd.parents for e in exclude_dirs)

    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            scanned += 1
            if scanned > pipeline.BATCH_MAX_SCAN_ENTRIES:
                truncated_scan = True
                stack.clear()
                break
            p = Path(e.path)
            if _is_link_like(e):
                skipped["symlinks"] += 1
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name in pipeline.OUTPUT_DIR_NAMES or e.name.endswith("_qc_fixed") or excluded(p):
                        skipped["output_dirs"] += 1
                        continue
                    if recursive and depth < pipeline.BATCH_MAX_DEPTH:
                        stack.append((p, depth + 1))
                    elif recursive:
                        try:
                            if any(Path(c.path).suffix.lower() in SUPPORTED_EXTS for c in os.scandir(p)):
                                truncated_scan = True
                                skipped["depth_limited_dirs"] = skipped.get("depth_limited_dirs", 0) + 1
                        except OSError:
                            pass
                    continue
                if not e.is_file(follow_symlinks=False):
                    skipped["unsupported"] += 1
                    continue
            except OSError:
                continue
            if p.suffix.lower() not in SUPPORTED_EXTS:
                skipped["unsupported"] += 1
                continue
            if p.stem.endswith("_qc_fixed") or "_qc_fixed_" in p.stem:
                skipped["previous_outputs"] += 1
                continue
            if excluded(p):
                skipped["output_dirs"] += 1
                continue
            files.append(p)
    files.sort(key=lambda p: str(p.relative_to(root)).lower())
    return {"files": files, "skipped": skipped, "scan_limit_reached": truncated_scan}


def _item_metrics(a: dict) -> dict:
    m = _metrics(a)
    return {"score": m["score"], "grade": m["grade"], "integrated_lufs": m["integrated_lufs"],
            "true_peak_dbtp": m["true_peak_dbtp"]}


def do_batch(dir_path: str, preset: str = "youtube", mode: str = "analyze", recursive: bool = False,
             max_files: int = pipeline.BATCH_DEFAULT_MAX_FILES, voice_cleanup: bool = False,
             preserve_video: bool | None = None, trim_silence: bool = False, silence_threshold_db: float = -40.0,
             min_silence_sec: float = 0.8, output_dir: str | None = None, audio_track: int = 0) -> dict:
    import time
    t0 = time.perf_counter()
    try:
        root = resolve_input_dir(dir_path)
        _check_preset(preset)
        _check_track(audio_track)
        if mode not in BATCH_MODES:
            raise ToolInputError("invalid_mode", f"Unknown mode '{mode}'.", "Use one of: analyze, fix_failed, fix_all.")
        if isinstance(max_files, bool) or not isinstance(max_files, int) or not (1 <= max_files <= pipeline.BATCH_HARD_MAX_FILES):
            raise ToolInputError("invalid_max_files", "max_files must be an integer between 1 and 200.",
                                 "Default is 50. Split very large folders into several runs.")
        _check_silence_params(silence_threshold_db, min_silence_sec)
        _check_ffmpeg()
        out_dir = None
        exclude = [root / "sound_qc_output"]
        if os.environ.get("SOUND_QC_OUTPUT_DIR"):
            try:
                exclude.append(Path(os.environ["SOUND_QC_OUTPUT_DIR"]).expanduser().resolve())
            except OSError:
                pass
        if mode != "analyze" or output_dir:
            out_dir = resolve_batch_output_dir(root, output_dir)
            exclude.append(out_dir)
        scan = scan_media_folder(root, bool(recursive), exclude)
        found = scan["files"]
        selected = found[:max_files]
        truncated = len(found) > len(selected) or scan["scan_limit_reached"]
        # (total input size limit is applied while processing; see stopped_total_limit)
        items: list[dict] = []
        summary = {"total": 0, "passed": 0, "failed": 0, "fixed": 0, "errors": 0}
        max_mb = _env_float("SOUND_QC_MAX_FILE_MB", 2048.0)
        total_limit = _env_float("SOUND_QC_BATCH_MAX_TOTAL_MB", 20480.0) * 1024 * 1024
        total_bytes = 0
        stopped_total_limit = False
        for p in selected:
            try:
                p_size = p.stat(follow_symlinks=False).st_size
            except OSError:
                p_size = 0
            if total_bytes + p_size > total_limit and summary["total"] > 0:
                stopped_total_limit = True
                break
            total_bytes += p_size
            rel = str(p.relative_to(root))
            item: dict = {"file": rel, "status": "error", "action": "none"}
            summary["total"] += 1
            try:
                st = p.stat(follow_symlinks=False)
                if not stat_is_regular(st):
                    raise ToolInputError("not_a_file", "Not a regular file.")
                if st.st_size == 0:
                    raise ToolInputError("empty_file", "The file is empty (0 bytes).")
                if st.st_size > max_mb * 1024 * 1024:
                    raise ToolInputError("file_too_large", f"File exceeds {max_mb:.0f} MB.")
                rp = p.resolve(strict=True)
                if root != rp and root not in rp.parents:
                    raise ToolInputError("path_not_allowed", "File resolves outside the batch folder.")
                a = engine.analyze(str(rp), preset, audio_track)
                ok_before = _passes(a)
                item.update({"media_type": (a.get("meta") or {}).get("media_type"), "before": _item_metrics(a),
                             "passes_spec_before": ok_before,
                             "issues_before": [i.get("type") or i.get("issue_type") for i in a.get("issues", [])
                                               if i.get("severity") in ("warning", "error")][:8]})
                want_fix = mode == "fix_all" or (mode == "fix_failed" and not ok_before)
                if not want_fix:
                    item["action"] = "skipped_already_passed" if (mode == "fix_failed" and ok_before) else "none"
                    item["status"] = "passed" if ok_before else "failed"
                    item["passed_final"] = ok_before
                else:
                    rel_parent = p.parent.relative_to(root)
                    target_dir = out_dir / rel_parent
                    if target_dir.is_symlink() or not _within(target_dir.resolve(), [out_dir.resolve()]):
                        raise ToolInputError("path_not_allowed", "Output subfolder is a link or resolves outside output_dir.")
                    target_dir.mkdir(parents=True, exist_ok=True)
                    if not _within(target_dir.resolve(), [out_dir.resolve()]):
                        raise ToolInputError("path_not_allowed", "Output subfolder resolves outside output_dir.")
                    r = _fix_core(rp, preset, bool(voice_cleanup), target_dir, audio_track, preserve_video,
                                  bool(trim_silence), silence_threshold_db, min_silence_sec, name_tag="qc_fixed")
                    item["action"] = "fixed"
                    item["output_path"] = r["output_path"]
                    item["after"] = {k: r["after"].get(k) for k in ("score", "grade", "integrated_lufs", "true_peak_dbtp")}
                    item["passed_final"] = bool(r["passes_spec"])
                    item["loudness_ok"] = bool(r["passed"])
                    item["status"] = "fixed" if r["passes_spec"] else "failed"
                    if r.get("video_preserved") is not None:
                        item["video_preserved"] = r["video_preserved"]
                    if trim_silence and "trimmed_sec" in r:
                        item["trimmed_sec"] = r["trimmed_sec"]
                    summary["fixed"] += 1
                if item["passed_final"]:
                    summary["passed"] += 1
                else:
                    summary["failed"] += 1
            except Exception as e:  # per-file isolation: one bad file never aborts the batch
                info = _pipeline_err(e) or _err(e)
                item.update({"status": "error", "passed_final": False, "error": info.get("error"),
                             "message": info.get("message")})
                summary["errors"] += 1
            items.append(item)
        truncated = truncated or stopped_total_limit
        gate = summary["total"] > 0 and summary["failed"] == 0 and summary["errors"] == 0 and not truncated
        result = {
            "ok": True,
            "dir_path": str(root),
            "preset": preset,
            "mode": mode,
            "recursive": bool(recursive),
            "gate_passed": bool(gate),
            "summary": summary,
            "files_found": len(found),
            "truncated": bool(truncated),
            "skipped": scan["skipped"],
            "output_dir": str(out_dir) if (out_dir and mode != "analyze") else None,
            "items": items,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }
        if summary["total"] == 0:
            result["hint"] = "No supported audio/video files found. Check dir_path, or set recursive=true to include subfolders."
        elif stopped_total_limit:
            result["truncated_reason"] = "total_size_limit"
            result["hint"] = ("Stopped because the total input size limit (SOUND_QC_BATCH_MAX_TOTAL_MB) was reached; "
                              "gate_passed is false. Process the folder in smaller parts.")
        elif truncated:
            result["hint"] = (f"{len(found)} files found but max_files={max_files}; only the first {len(selected)} were "
                              "checked, so gate_passed is false. Raise max_files (max 200) or split the folder.")
        elif not gate:
            bad = [i["file"] for i in items if not i.get("passed_final")]
            result["failing_files"] = bad[:50]
            result["hint"] = ("Some files do not meet the preset. Use mode='fix_failed' to correct only those files."
                              if mode == "analyze" else
                              "Some files still fail or could not be processed; inspect items with status failed/error.")
        else:
            result["hint"] = "All checked files meet the preset."
        return _jsonable(result)
    except Exception as e:
        pe = _pipeline_err(e)
        return pe if pe else _err(e)


def stat_is_regular(st) -> bool:
    import stat as _stat
    return _stat.S_ISREG(st.st_mode)


# --------------------------------------------------------------------------- MCP tools
PresetArg = Annotated[Preset, Field(description="Delivery preset: youtube (-14 LUFS, -1 dBTP), podcast (-16 LUFS, -1 dBTP, podcast/dialogue), "
                                                "vocal_lecture (-16 LUFS, -1.5 dBTP, solo voice/online lecture), "
                                                "broadcast (-24 LUFS, -2 dBTP, EBU R128). Default youtube.")]
FileArg = Annotated[str, Field(description="Path to a local audio/video file (absolute path recommended). "
                                           "Supported: wav, mp3, m4a, flac, aac, ogg, opus, aiff, mp4, mov, m4v, mkv, webm.")]
TrackArg = Annotated[int, Field(description="Zero-based audio track index for files with multiple audio tracks. Default 0.",
                                ge=0, le=31)]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def sound_qc_list_presets() -> dict:
    """List Sound QC delivery presets (youtube, podcast, vocal_lecture, broadcast) with target LUFS, tolerance and True Peak ceiling. Call first when the target platform is unknown or the user asks which loudness spec applies. Free, local, no API key."""
    return _with_schema(do_list_presets())


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def sound_qc_analyze(
    file_path: FileArg,
    preset: PresetArg = "youtube",
    include_waveform: Annotated[bool, Field(description="Include downsampled waveform peaks. Keep false unless plotting, to save tokens.")] = False,
    audio_track: TrackArg = 0,
) -> dict:
    """Check a local audio or video file for loudness and delivery problems: integrated LUFS, True Peak, LRA, noise floor, clipping, silences, background music/noise, 0-100 score and grade, and a list of issues with timecodes. Use when the user says the audio is too quiet/loud, asks to check loudness/LUFS, clipping, noise, or to QC before upload/delivery. Call before sound_qc_fix. Re-running it on the fixed file is optional: sound_qc_fix already returns after-metrics and `passed`. Response field `passes_spec` says whether the file meets the preset. Free, offline, never modifies the file."""
    return _with_schema(do_analyze(file_path, preset, include_waveform, audio_track))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def sound_qc_fix(
    file_path: FileArg,
    preset: PresetArg = "youtube",
    voice_cleanup: Annotated[bool, Field(description="Also clean speech: 80 Hz high-pass, adaptive FFT denoise, 300 Hz mud cut, 3.2 kHz presence, 6.8 kHz de-ess, light compression. Use for podcasts, lectures, voice-overs, AI dubbing; usually keep false for music.")] = False,
    output_dir: Annotated[str | None, Field(description="Folder for the new file. Default: <source folder>/sound_qc_output (or SOUND_QC_OUTPUT_DIR).")] = None,
    audio_track: TrackArg = 0,
    preserve_video: Annotated[bool | None, Field(description="Video inputs (mp4, mov, mkv, m4v, webm) only. true/omitted: keep the picture untouched (video stream copy, -c:v copy) and replace only the audio with the fixed AAC 192k track, output as a new video file. false: export the fixed audio only (e.g. .wav). Ignored for audio files.")] = None,
    trim_silence: Annotated[bool, Field(description="Remove long silence at the start/end and shorten over-long pauses in the middle (keeps 0.15 s lead, 0.25 s tail and 0.35 s pause padding, with short fades). Use for TTS, AI dubbing, podcasts, lectures with dead air. Result includes duration_before_sec, duration_after_sec, trimmed_sec. Not allowed together with keeping video (A/V sync): set preserve_video=false for trimmed audio from a video.")] = False,
    silence_threshold_db: Annotated[float, Field(description="Level below which audio counts as silence, in dBFS (-80..-10). Default -40. Lower (e.g. -50) if quiet speech gets trimmed.", ge=-80, le=-10)] = -40.0,
    min_silence_sec: Annotated[float, Field(description="Middle pauses longer than this (seconds, 0.2..10) are shortened to 0.35 s. Default 0.8.", ge=0.2, le=10)] = 0.8,
) -> dict:
    """Fix ONE local audio/video file: normalize loudness to the preset (LUFS target + True Peak limiting), optional voice_cleanup, optional trim_silence. Use to normalize, make louder/quieter, fix clipping, clean noisy speech, remove dead air/long silences, or fix the audio of a single dubbed/AI video. Video inputs keep their picture by default (lossless video stream copy, only audio replaced) unless preserve_video=false. Never overwrites the original: writes a new file and returns output_path, before/after metrics, deltas and `passed`. On video files, trim_silence=true requires preserve_video=false (audio-only output); combining trim_silence with keeping the video returns av_sync_conflict. To cut silences from video AND audio together (A/V stays in sync) and merge corrected subtitles, use deliver_video_master. For a FOLDER or several files use sound_qc_batch instead. Free and local."""
    return _with_schema(do_fix(file_path, preset, voice_cleanup, output_dir, audio_track, preserve_video,
                             trim_silence, silence_threshold_db, min_silence_sec))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def sound_qc_batch(
    dir_path: Annotated[str, Field(description="Local folder containing audio/video files (absolute path recommended). Not a URL, not a file.")],
    preset: PresetArg = "youtube",
    mode: Annotated[Literal["analyze", "fix_failed", "fix_all"], Field(description="analyze: check only (read-only). fix_failed: check all, then fix only files that fail the preset (delivery gate). fix_all: fix every file (e.g. 'make all loudness the same').")] = "analyze",
    recursive: Annotated[bool, Field(description="Also scan subfolders (never follows symlinks; skips sound_qc_output folders). Default false.")] = False,
    max_files: Annotated[int, Field(description="Maximum files to process, 1..200. Default 50. If more files are found, the result is truncated and gate_passed=false.", ge=1, le=200)] = 50,
    voice_cleanup: Annotated[bool, Field(description="For fix modes: also clean speech (denoise, de-mud, presence, de-ess).")] = False,
    output_dir: Annotated[str | None, Field(description="Folder for fixed copies. Default: <dir_path>/sound_qc_output. Fixed files get a _qc_fixed suffix; originals are never modified.")] = None,
    preserve_video: Annotated[bool | None, Field(description="For fix modes on video files: omitted/true keeps the picture (lossless stream copy) and replaces only audio; false exports fixed audio only.")] = None,
    trim_silence: Annotated[bool, Field(description="For fix modes: trim leading/trailing silence and over-long pauses. Only for audio outputs: on video files set preserve_video=false, otherwise those videos return av_sync_conflict.")] = False,
    silence_threshold_db: Annotated[float, Field(description="Silence threshold in dBFS (-80..-10), default -40.", ge=-80, le=-10)] = -40.0,
    min_silence_sec: Annotated[float, Field(description="Middle pauses longer than this are shortened (0.2..10 s), default 0.8.", ge=0.2, le=10)] = 0.8,
    audio_track: TrackArg = 0,
) -> dict:
    """Batch-check or batch-fix ALL audio/video files in a FOLDER and return a pass/fail delivery gate. Use when the user names a folder, a batch, 'all files', 'every clip', AI-dubbed mp4s in a folder, or asks which files fail. mode='analyze' audits, 'fix_failed' fixes only files below spec, 'fix_all' normalizes every file. Returns gate_passed (true only if every checked file meets the preset after processing and nothing was truncated by max_files, the depth limit or the scan cap), summary {total, passed, failed, fixed, errors}, and per-file items with before/after scores and output_path. Originals are never modified; symlinks and paths outside allowed folders are skipped/blocked. Set recursive=true to include subfolders (up to depth 8); raise max_files (default 50, max 200) for larger folders. Video files keep their picture losslessly by default; for trimmed audio from videos set preserve_video=false. Check items[*].passed_final for remaining failures. For one file use sound_qc_analyze / sound_qc_fix. Free and local."""
    return _with_schema(do_batch(dir_path, preset, mode, recursive, max_files, voice_cleanup, preserve_video, trim_silence,
                    silence_threshold_db, min_silence_sec, output_dir, audio_track))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def sound_qc_create_review_link(
    file_path: FileArg,
    preset: PresetArg = "youtube",
    voice_cleanup: Annotated[bool, Field(description="Apply voice cleanup to the processed version shown on the review page.")] = False,
    title: Annotated[str | None, Field(description="Optional title shown on the client review page (defaults to the file name).", max_length=120)] = None,
) -> dict:
    """Create a login-free client review link (waveform, timecode comments, before/after A/B) and a QC report URL by uploading a local audio/video file to a Sound QC web server (SOUND_QC_API_URL, default http://127.0.0.1:8765). Pass the ORIGINAL source file as file_path, not a sound_qc_fix output, because the server analyzes and corrects the upload itself to build the before/after comparison. Use only when the user wants to share results with a client or team for feedback/approval, not for offline checks. Uploads the file to that server. If no server is reachable, returns a local fallback (sound_qc_fix) and guidance."""
    return _with_schema(do_create_review_link(file_path, preset, voice_cleanup, title))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def sound_qc_check_credits() -> dict:
    """Report whether Sound QC runs in free local mode or cloud credit mode (SOUND_QC_API_KEY), and whether the review server is reachable. Call when the user asks about API keys, credits, plans, or before cloud features. The API key value is never returned."""
    return _with_schema(do_check_credits())




# ===========================================================================
# v0.3.0: delivery master (default toolset) + optional subtitle toolset
# ===========================================================================
SCHEMA_VERSION = "1.0"


def _toolsets_from_argv(argv: list[str] | None = None) -> str | None:
    """Parse --toolsets. Raises ValueError on unknown flags or a missing value."""
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help", "-V", "--version") for a in argv):
        return None
    ap = argparse.ArgumentParser(prog="sound-qc-mcp", add_help=False, exit_on_error=False)
    ap.add_argument("--toolsets", default=None)
    try:
        ns, extra = ap.parse_known_args(argv)
    except argparse.ArgumentError as e:
        raise ValueError(f"--toolsets needs a value ({e})")
    if extra:
        raise ValueError(f"unknown argument(s): {' '.join(extra)}")
    return ns.toolsets if ns.toolsets is not None else os.environ.get("SOUND_QC_TOOLSETS")


def register_v03_tools(toolsets: tuple[str, ...] | None = None) -> list[str]:
    """Register v0.3 tools. deliver_video_master is always registered; subtitle_* only with the subtitle toolset."""
    from . import v03
    if toolsets is None:
        toolsets = v03.parse_toolsets(_toolsets_from_argv())
    registered = set(mcp._tool_manager._tools.keys()) if hasattr(mcp, "_tool_manager") else set()

    if "deliver_video_master" not in registered:
        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                              openWorldHint=False))
        def deliver_video_master(
            video_path: Annotated[str, Field(description="Path to ONE local video file (mp4, mov, m4v, mkv, webm).")],
            subtitle_path: Annotated[str | None, Field(description="Optional external subtitle file (.srt, .vtt, .ass) timed to the source video. If omitted, the first embedded text subtitle track is used when present.")] = None,
            preset: PresetArg = "youtube",
            subtitle_profile: Annotated[Literal["youtube", "netflix_ko", "netflix_en", "shorts", "bbc", "custom"] | None, Field(description="Subtitle QA profile: youtube, netflix_ko, netflix_en, shorts, bbc, custom. Default youtube.")] = None,
            trim_silence: Annotated[bool, Field(description="Cut long leading/trailing silence and shorten long pauses in BOTH video and audio (video is re-encoded with libx264 only when cuts happen) and retime subtitles to stay in sync. Default true.")] = True,
            voice_cleanup: Annotated[bool, Field(description="Apply speech clean-up before loudness matching. Default false.")] = False,
            silence_threshold_db: Annotated[float, Field(description="Silence threshold in dBFS (-80..-10). Default -40.", ge=-80, le=-10)] = -40.0,
            min_silence_sec: Annotated[float, Field(description="Middle pauses longer than this (seconds, 0.2..10) are shortened. Default 1.5 for delivery masters.", ge=0.2, le=10)] = 1.5,
            subtitle_offset_sec: Annotated[float, Field(description="Shift applied to subtitle times before retiming, in seconds (positive = later). Use if the subtitle file is offset from the video.")] = 0.0,
            fix_subtitles: Annotated[bool, Field(description="Auto-repair subtitles (overlaps, durations, wrapping, numbering, UTF-8) before merging. Default true.")] = True,
            embed_subtitles: Annotated[bool, Field(description="Also mux the corrected subtitles into the delivery MP4 as a soft mov_text track. A sidecar .srt is always written when subtitles exist. Default true.")] = True,
            use_embedded_subtitles: Annotated[bool, Field(description="When subtitle_path is omitted, use the video's embedded text subtitle track if present. Default true.")] = True,
            audio_track: TrackArg = 0,
            output_dir: Annotated[str | None, Field(description="Folder for outputs. Default <video folder>/sound_qc_output.")] = None,
            crf: Annotated[int, Field(description="libx264 quality when silence cuts require re-encoding (0..51, lower = better). Default 18.", ge=0, le=51)] = 18,
            report_language: Annotated[Literal["ko", "en"], Field(description="Language of the HTML QC report. Default ko.")] = "ko",
        ) -> dict:
            """Make a delivery-ready MP4 from ONE video in a single call: normalize audio loudness to the preset, optionally cut long silences from video AND audio together (A/V stays in sync), auto-repair and retime subtitles (external .srt/.vtt/.ass or embedded), write the corrected .srt sidecar, soft-embed subtitles into the MP4, and produce a QC report (성적서) as JSON + HTML. Use when the user wants a finished deliverable video: '납품용으로 만들어줘', '영상 음량이랑 자막 정리해서 납품본 만들어줘', 'make a delivery master', 'normalize and add corrected subtitles'. Never modifies the source. Returns delivery_video, subtitle_sidecar, qc_report_json, qc_report_html, verdict (PASS/WARN/FAIL) and checks. Free, local, offline."""
            return v03.do_deliver_video_master(
                video_path, subtitle_path, preset, subtitle_profile, trim_silence, voice_cleanup,
                silence_threshold_db, min_silence_sec, subtitle_offset_sec, fix_subtitles, embed_subtitles,
                use_embedded_subtitles, audio_track, output_dir, crf, report_language)

    if "subtitle" in toolsets and "subtitle_audit" not in registered:
        _register_subtitle_tools(v03)
    return sorted(mcp._tool_manager._tools.keys())


_SubPath = Annotated[str, Field(description="Path to a local subtitle file (.srt, .vtt, .ass, .ssa).")]
_SubProfile = Annotated[Literal["youtube", "netflix_ko", "netflix_en", "shorts", "bbc", "custom"], Field(description="QA profile: youtube, netflix_ko, netflix_en, shorts, bbc, custom. Default youtube.")]


def _register_subtitle_tools(v03) -> None:
    RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    RW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    @mcp.tool(annotations=RO)
    def subtitle_inspect(path: _SubPath,
                         media_path: Annotated[str | None, Field(description="Optional media file to compare subtitle end time with media duration.")] = None,
                         sample_cues: int = 5, include_styles: bool = True) -> dict:
        """Inspect an SRT/VTT/ASS subtitle file: format, encoding, line endings, cue count, CPS/CPL stats, overlaps and short safe previews. Read-only. (Subtitle toolset, from subsync-gate.)"""
        return v03.do_subtitle_inspect(path, media_path, sample_cues, include_styles)

    @mcp.tool(annotations=RO)
    def subtitle_audit(path: _SubPath, profile: _SubProfile = "youtube",
                       media_path: Annotated[str | None, Field(description="Optional media file for overflow-past-end checks.")] = None,
                       overrides: Annotated[dict | None, Field(description="Optional profile overrides, e.g. {\"max_cps\": 17}.")] = None,
                       strict: bool = False, max_issues: int = 100) -> dict:
        """Deterministic subtitle QA gate: returns PASS/WARN/FAIL with issue codes (overlaps, too fast CPS, long lines, short/long durations, ordering, encoding). Read-only. Use for '자막 검사', 'subtitle QA', 'check subtitles'."""
        return v03.do_subtitle_audit(path, profile, media_path, overrides, strict, max_issues)

    @mcp.tool(annotations=RW)
    def subtitle_fix(path: _SubPath,
                     output_path: Annotated[str | None, Field(description="Output path (default <stem>.fixed.<ext> next to the input).")] = None,
                     allow_overwrite: bool = False,
                     dry_run: Annotated[bool, Field(description="Preview changes without writing. Recommended first.")] = False,
                     profile: _SubProfile = "youtube",
                     operations: Annotated[dict | None, Field(description="Optional operations: shift_ms, scale_fps {source_fps,target_fps}, wrap_lines, split_long_cues, clamp_duration, strip_html_tags, resolve_overlaps, enforce_min_gap_ms. Defaults: sort, resolve overlaps, normalize whitespace, drop empty cues, renumber.")] = None,
                     ) -> dict:
        """Auto-repair subtitle defects and re-audit (before/after verdict). Writes a new file; never overwrites unless allow_overwrite=true. Use for '자막 보정해줘', 'fix subtitles', 'shift subtitles'."""
        return v03.do_subtitle_fix(path, output_path, allow_overwrite, dry_run, profile, operations)

    @mcp.tool(annotations=RW)
    def subtitle_convert(path: _SubPath,
                         target_format: Annotated[Literal["srt", "vtt", "ass"], Field(description="Target format.")],
                         output_path: str | None = None, allow_overwrite: bool = False,
                         preserve_styling: bool = True) -> dict:
        """Convert subtitles between SRT, WebVTT and ASS with inline tag mapping and roundtrip verification. Writes a new file."""
        return v03.do_subtitle_convert(path, target_format, output_path, allow_overwrite, preserve_styling)

    @mcp.tool(annotations=RO)
    def subtitle_diff_sync(source_path: _SubPath,
                           target_path: Annotated[str, Field(description="Translated/edited subtitle to compare.")],
                           max_drift_ms: int = 100, max_cps_ratio: float = 1.6,
                           check_exact_cue_count: bool = True, max_mismatches: int = 100) -> dict:
        """Compare source and translated/edited subtitles: cue count mismatch, per-cue timing drift and CPS expansion ratio. Read-only."""
        return v03.do_subtitle_diff_sync(source_path, target_path, max_drift_ms, max_cps_ratio,
                                         check_exact_cue_count, max_mismatches)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print("sound-qc-mcp: Sound QC MCP server over stdio. Options: --toolsets audio[,subtitle] "
              "(or env SOUND_QC_TOOLSETS). For terminal use run 'sound-qc --help'.")
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("-V", "--version"):
        print(__version__)
        return
    try:
        register_v03_tools()
    except ValueError as e:
        print(f"sound-qc-mcp: {e}", file=sys.stderr)
        sys.exit(2)
    mcp.run(transport="stdio")


def _with_schema(obj):
    """v0.3: every MCP tool result carries schema_version; errors also carry next_step."""
    if isinstance(obj, dict):
        obj = {"schema_version": SCHEMA_VERSION, **obj}
        if obj.get("ok") is False:
            obj.setdefault("next_step", obj.get("hint") or "Check the error code and message, fix the input, then retry.")
    return obj


if __name__ == "__main__":
    main()
