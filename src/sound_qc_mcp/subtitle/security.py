"""Security guards: path confinement, anti-traversal, symlink/junction blocking, TOCTOU-safe reads, atomic writes, safe ffprobe."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable

SUBTITLE_EXTENSIONS = frozenset({".srt", ".vtt", ".ass", ".ssa"})
MEDIA_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".opus",
})

_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_DATA_URI_RE = re.compile(r"^data:", re.IGNORECASE)
_WIN_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:[/\\]")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class SubsyncSecurityError(ValueError):
    """Structured security error without leaking sensitive host paths."""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def get_max_file_bytes() -> int:
    raw = os.environ.get("SUBSYNC_GATE_MAX_FILE_BYTES", "10485760").strip()
    try:
        val = int(raw)
        return max(1024, min(val, 200 * 1024 * 1024))
    except ValueError:
        return 10 * 1024 * 1024


def get_max_cues() -> int:
    raw = os.environ.get("SUBSYNC_GATE_MAX_CUES", "50000").strip()
    try:
        val = int(raw)
        return max(100, min(val, 500_000))
    except ValueError:
        return 50_000


def get_allowed_dirs() -> list[Path]:
    # Sound QC policy: SOUND_QC_ALLOWED_DIRS (if defined) governs every tool, including subtitles.
    # Otherwise SUBSYNC_GATE_ALLOWED_DIRS is honoured for compatibility. If neither is set, subtitle
    # paths are unrestricted like the audio tools (sound-qc v0.2 behaviour), unlike standalone subsync-gate.
    var = "SOUND_QC_ALLOWED_DIRS"
    raw_env = os.environ.get(var)
    if raw_env is None:
        var = "SUBSYNC_GATE_ALLOWED_DIRS"
        raw_env = os.environ.get(var)
        if raw_env == "":
            raw_env = None
    if raw_env is None:
        return []  # empty list = unrestricted (checked by callers)
    dirs: list[Path] = []
    for part in raw_env.split(os.pathsep):
        p = part.strip()
        if p:
            resolved = Path(os.path.realpath(os.path.expanduser(p)))
            if resolved.exists() and resolved.is_dir():
                dirs.append(resolved)
    if not dirs:
        raise SubsyncSecurityError(
            "SUB_SEC_INVALID_ALLOWED_DIRS",
            f"{var} is set but contains no valid existing directories (fail-closed).",
            "Provide one or more existing directories separated by the OS path separator.",
        )
    return dirs


def _check_raw_path_tokens(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise SubsyncSecurityError("SUB_SEC_EMPTY_PATH", "Path must be a non-empty string.")
    if raw_path != raw_path.strip():
        raise SubsyncSecurityError("SUB_SEC_WHITESPACE_PATH", "Path must not have leading or trailing whitespace.")
    if "\x00" in raw_path or _CTRL_RE.search(raw_path):
        raise SubsyncSecurityError("SUB_SEC_CONTROL_CHAR", "Path contains illegal NUL or control characters.")
    if _URL_SCHEME_RE.match(raw_path) or _DATA_URI_RE.match(raw_path):
        raise SubsyncSecurityError(
            "SUB_SEC_URL_BLOCKED",
            "Remote URLs and URI schemes are not permitted.",
            "Pass a local file path inside SUBSYNC_GATE_ALLOWED_DIRS.",
        )
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        raise SubsyncSecurityError(
            "SUB_SEC_UNC_BLOCKED",
            "UNC/network share paths are not permitted.",
        )
    if raw_path.endswith("/") or raw_path.endswith("\\"):
        raise SubsyncSecurityError("SUB_SEC_TRAILING_SEP", "File path must not end with a directory separator.")

    # Block NTFS ADS ':' and drive-relative paths like 'C:foo.srt' (allow only 'C:\' or 'C:/')
    check_colon = raw_path[2:] if _WIN_DRIVE_PREFIX_RE.match(raw_path) else raw_path
    if ":" in check_colon:
        raise SubsyncSecurityError(
            "SUB_SEC_COLON_BLOCKED",
            "Colons (NTFS ADS, URI schemes, or drive-relative paths) are not permitted.",
        )

    normalized_seps = raw_path.replace("\\", "/")
    parts = [seg for seg in normalized_seps.split("/") if seg]
    for i, seg in enumerate(parts):
        if i == 0 and re.match(r"^[a-zA-Z]:$", seg):
            continue
        if seg in ("..", "."):
            raise SubsyncSecurityError(
                "SUB_SEC_TRAVERSAL",
                "Relative path segments ('.' or '..') are not permitted.",
            )
        if seg.endswith((" ", ".")):
            raise SubsyncSecurityError(
                "SUB_SEC_INVALID_SEGMENT",
                "Path segments must not end with a space or dot.",
            )
        stem = seg.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise SubsyncSecurityError(
                "SUB_SEC_RESERVED_NAME",
                f"Reserved device name '{stem}' is not permitted in file paths.",
            )
    return raw_path


def _is_within(child: Path, parent: Path) -> bool:
    try:
        c = os.path.normcase(str(child))
        p = os.path.normcase(str(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _is_link_or_junction(p: Path) -> bool:
    if p.is_symlink():
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            if is_junc(p):
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(p)
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return True
        except OSError:
            pass
    return False


def _has_symlink_below_root(candidate: Path, allowed_roots: list[Path]) -> bool:
    """Check only path components strictly below the matched allowed root (avoids macOS /tmp -> /private/tmp false positive)."""
    if _is_link_or_junction(candidate):
        return True

    # Find matching allowed root via candidate's real parent or real path
    matched_root: Path | None = None
    cand_parent_real = Path(os.path.realpath(candidate.parent))
    for root in allowed_roots:
        if _is_within(cand_parent_real, root):
            matched_root = root
            break
    if matched_root is None:
        if allowed_roots:
            return False
        matched_root = Path(candidate.anchor or os.sep)  # unrestricted mode: inspect every component

    # Walk down from matched_root along relative components of candidate
    try:
        # Express candidate relative to either matched_root or its non-realpath alias
        if _is_within(candidate, matched_root):
            rel = candidate.relative_to(matched_root)
            cur = matched_root
        else:
            rel = (cand_parent_real / candidate.name).relative_to(matched_root)
            cur = matched_root
        for part in rel.parts:
            cur = cur / part
            if _is_link_or_junction(cur):
                return True
    except ValueError:
        pass
    return False


def validate_input_path(
    raw_path: str,
    allowed_extensions: Iterable[str] = SUBTITLE_EXTENSIONS,
    check_size: bool = True,
) -> Path:
    clean = _check_raw_path_tokens(raw_path)
    allowed_roots = get_allowed_dirs()
    candidate = Path(clean).expanduser()
    if not candidate.is_absolute():
        candidate = Path(os.getcwd()) / candidate

    if _has_symlink_below_root(candidate, allowed_roots):
        raise SubsyncSecurityError(
            "SUB_SEC_SYMLINK_BLOCKED",
            "Symlinks and directory junctions are not permitted.",
        )

    resolved = Path(os.path.realpath(candidate))
    if allowed_roots and not any(_is_within(resolved, root) for root in allowed_roots):
        raise SubsyncSecurityError(
            "SUB_SEC_OUTSIDE_ALLOWED_DIRS",
            "Access denied: path is outside allowed workspace directories.",
            "Set SUBSYNC_GATE_ALLOWED_DIRS or use a path within the current working directory.",
        )

    ext = resolved.suffix.lower()
    allowed_ext_set = {e.lower() for e in allowed_extensions}
    if ext not in allowed_ext_set:
        raise SubsyncSecurityError(
            "SUB_SEC_DISALLOWED_EXT",
            f"Unsupported file extension '{ext or '(none)'}'.",
            f"Allowed extensions: {', '.join(sorted(allowed_ext_set))}",
        )

    if not resolved.exists() or not resolved.is_file():
        raise SubsyncSecurityError("SUB_SEC_NOT_FOUND", "Input file does not exist or is not a regular file.")

    if check_size:
        size = resolved.stat().st_size
        max_bytes = get_max_file_bytes()
        if size > max_bytes:
            raise SubsyncSecurityError(
                "SUB_SEC_FILE_TOO_LARGE",
                f"File size ({size} bytes) exceeds limit ({max_bytes} bytes).",
                "Adjust SUBSYNC_GATE_MAX_FILE_BYTES if needed.",
            )

    return resolved


def safe_read_bytes(resolved: Path) -> bytes:
    """TOCTOU-hardened bounded file read using O_NOFOLLOW when available."""
    max_bytes = get_max_file_bytes()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(resolved), flags)
    except OSError as exc:
        raise SubsyncSecurityError("SUB_SEC_OPEN_FAILED", f"Could not safely open input file: {exc.strerror or 'OS error'}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SubsyncSecurityError("SUB_SEC_NOT_REGULAR", "Target is not a regular file.")
        if st.st_size > max_bytes:
            raise SubsyncSecurityError(
                "SUB_SEC_FILE_TOO_LARGE",
                f"File size ({st.st_size} bytes) exceeds limit ({max_bytes} bytes).",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1  # owned by fh now
            data = fh.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise SubsyncSecurityError(
                    "SUB_SEC_FILE_TOO_LARGE",
                    f"File exceeded maximum read cap ({max_bytes} bytes).",
                )
            return data
    finally:
        if fd >= 0:
            os.close(fd)


def validate_output_path(
    raw_path: str,
    allowed_extensions: Iterable[str] = SUBTITLE_EXTENSIONS,
    allow_overwrite: bool = False,
) -> Path:
    clean = _check_raw_path_tokens(raw_path)
    allowed_roots = get_allowed_dirs()
    candidate = Path(clean).expanduser()
    if not candidate.is_absolute():
        candidate = Path(os.getcwd()) / candidate

    if _has_symlink_below_root(candidate, allowed_roots):
        raise SubsyncSecurityError(
            "SUB_SEC_SYMLINK_BLOCKED",
            "Symlinks and directory junctions are not permitted for output paths.",
        )

    parent_real = Path(os.path.realpath(candidate.parent))
    if allowed_roots and not any(_is_within(parent_real, root) for root in allowed_roots):
        raise SubsyncSecurityError(
            "SUB_SEC_OUTSIDE_ALLOWED_DIRS",
            "Output path is outside allowed workspace directories.",
        )

    resolved = parent_real / candidate.name
    ext = resolved.suffix.lower()
    allowed_ext_set = {e.lower() for e in allowed_extensions}
    if ext not in allowed_ext_set:
        raise SubsyncSecurityError(
            "SUB_SEC_DISALLOWED_EXT",
            f"Unsupported output extension '{ext or '(none)'}'.",
        )

    if not parent_real.exists() or not parent_real.is_dir():
        raise SubsyncSecurityError("SUB_SEC_PARENT_MISSING", "Output parent directory does not exist.")

    if resolved.exists() or _is_link_or_junction(resolved):
        if _is_link_or_junction(resolved) or not resolved.is_file():
            raise SubsyncSecurityError("SUB_SEC_INVALID_TARGET", "Output target is not a regular file.")
        if not allow_overwrite:
            raise SubsyncSecurityError(
                "SUB_SEC_OVERWRITE_BLOCKED",
                "Output file already exists and allow_overwrite is false.",
                "Specify a new output_path or set allow_overwrite=true explicitly.",
            )

    return resolved


def atomic_write_bytes(target: Path, data: bytes, allow_overwrite: bool = False) -> None:
    """Write bytes atomically using a temporary file in the same directory + os.replace (or O_EXCL when non-overwrite)."""
    max_bytes = get_max_file_bytes()
    if len(data) > max_bytes:
        raise SubsyncSecurityError(
            "SUB_SEC_OUTPUT_TOO_LARGE",
            f"Output size ({len(data)} bytes) exceeds limit ({max_bytes} bytes).",
        )
    if not allow_overwrite and target.exists():
        raise SubsyncSecurityError(
            "SUB_SEC_OVERWRITE_BLOCKED",
            "Output file already exists and allow_overwrite is false.",
        )

    parent = target.parent
    fd, tmp_name = tempfile.mkstemp(prefix=".subsync_tmp_", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not allow_overwrite and target.exists():
            raise SubsyncSecurityError(
                "SUB_SEC_OVERWRITE_BLOCKED",
                "Output file appeared concurrently while allow_overwrite is false.",
            )
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sanitize_preview_text(text: str, max_len: int = 120) -> str:
    """Strip ANSI escape sequences and control chars, then truncate for prompt-injection hygiene."""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _CTRL_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def probe_media_duration_ms(media_path: str) -> tuple[int | None, str | None]:
    """Safely probe media duration in ms via ffprobe (-i <abs_path>, shell=False, timeout=10s)."""
    enabled = os.environ.get("SUBSYNC_GATE_ENABLE_MEDIA_PROBE", "1").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return None, "Media probing disabled via SUBSYNC_GATE_ENABLE_MEDIA_PROBE=0."

    validated = validate_input_path(media_path, allowed_extensions=MEDIA_EXTENSIONS, check_size=False)
    resolved_str = str(validated)
    if resolved_str.startswith("-"):
        raise SubsyncSecurityError("SUB_SEC_INVALID_MEDIA_PATH", "Media path cannot start with '-'.")

    ffprobe_bin = os.environ.get("SUBSYNC_GATE_FFPROBE_BIN", "").strip() or shutil.which("ffprobe")
    if not ffprobe_bin:
        return None, "ffprobe binary not found in PATH."

    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        "-i", resolved_str,
    ]
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "ffprobe timed out after 10 seconds."
    except OSError:
        return None, "Failed to invoke ffprobe."

    if proc.returncode != 0:
        return None, "ffprobe could not read media duration."

    try:
        payload = json.loads(proc.stdout or "{}")
        dur_sec = float(payload.get("format", {}).get("duration"))
        if dur_sec <= 0:
            return None, "Media duration reported as non-positive."
        return int(round(dur_sec * 1000)), None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None, "Failed to parse ffprobe duration output."
