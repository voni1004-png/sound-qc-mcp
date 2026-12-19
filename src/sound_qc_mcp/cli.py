"""sound-qc command line interface.

  sound-qc presets
  sound-qc analyze <file> [--preset podcast] [--waveform] [--track N]
  sound-qc fix <file> [--preset podcast] [--voice-cleanup] [--output-dir DIR]
                      [--trim-silence] [--silence-threshold-db -40] [--min-silence-sec 0.8]
                      [--preserve-video | --audio-only]
  sound-qc batch <folder> [--mode analyze|fix_failed|fix_all] [--recursive] [--max-files 50] ...
  sound-qc review-link <file> [--preset podcast] [--title T]
  sound-qc credits
  sound-qc serve            (run the MCP server over stdio)

Exit codes: 0 success (batch: gate passed), 1 structured error (batch: gate failed), 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__

PRESETS = ["youtube", "podcast", "vocal_lecture", "broadcast"]


def _emit(obj: dict) -> int:
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return 0 if obj.get("ok") else 1


def _add_fix_options(f: argparse.ArgumentParser) -> None:
    f.add_argument("--voice-cleanup", action="store_true", help="apply speech clean-up before loudness matching")
    g = f.add_mutually_exclusive_group()
    g.add_argument("--preserve-video", dest="preserve_video", action="store_true", default=None,
                   help="video input: keep the picture (stream copy) and replace only the audio (default for video)")
    g.add_argument("--audio-only", dest="preserve_video", action="store_false",
                   help="video input: export only the fixed audio")
    f.add_argument("--trim-silence", action="store_true",
                   help="trim long leading/trailing silence and shorten over-long pauses (audio outputs only for video)")
    f.add_argument("--silence-threshold-db", type=float, default=-40.0, help="silence threshold in dBFS (default -40)")
    f.add_argument("--min-silence-sec", type=float, default=0.8,
                   help="middle pauses longer than this are shortened (default 0.8)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sound-qc",
                                description="Sound QC: audio loudness QC, one-click fix, folder batch gate, review links.")
    p.add_argument("--version", action="version", version=f"sound-qc {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("presets", help="list delivery presets")
    a = sub.add_parser("analyze", help="analyze a local audio/video file")
    a.add_argument("file")
    a.add_argument("--preset", default="youtube", choices=PRESETS)
    a.add_argument("--waveform", action="store_true", help="include waveform peaks")
    a.add_argument("--track", type=int, default=0, help="audio track index (default 0)")
    f = sub.add_parser("fix", help="normalize to the preset (writes a new file)")
    f.add_argument("file")
    f.add_argument("--preset", default="youtube", choices=PRESETS)
    f.add_argument("--output-dir", default=None)
    f.add_argument("--track", type=int, default=0)
    _add_fix_options(f)
    b = sub.add_parser("batch", help="check/fix all media files in a folder and return a pass/fail gate (JSON)")
    b.add_argument("folder")
    b.add_argument("--preset", default="youtube", choices=PRESETS)
    b.add_argument("--mode", default="analyze", choices=["analyze", "fix_failed", "fix_all"])
    b.add_argument("--recursive", action="store_true", help="include subfolders")
    b.add_argument("--max-files", type=int, default=50, help="maximum files to process, 1..200 (default 50)")
    b.add_argument("--output-dir", default=None, help="folder for fixed copies (default <folder>/sound_qc_output)")
    b.add_argument("--track", type=int, default=0)
    _add_fix_options(b)
    r = sub.add_parser("review-link", help="upload to a Sound QC web server and get a client review link")
    r.add_argument("file")
    r.add_argument("--preset", default="youtube", choices=PRESETS)
    r.add_argument("--voice-cleanup", action="store_true")
    r.add_argument("--title", default=None)
    sub.add_parser("credits", help="show local/cloud mode and review server status")
    sub.add_parser("serve", help="run the MCP server over stdio")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from . import server as s
    if args.cmd == "presets":
        return _emit(s.do_list_presets())
    if args.cmd == "analyze":
        return _emit(s.do_analyze(args.file, args.preset, args.waveform, args.track))
    if args.cmd == "fix":
        return _emit(s.do_fix(args.file, args.preset, args.voice_cleanup, args.output_dir, args.track,
                              args.preserve_video, args.trim_silence, args.silence_threshold_db,
                              args.min_silence_sec))
    if args.cmd == "batch":
        obj = s.do_batch(args.folder, args.preset, args.mode, args.recursive, args.max_files, args.voice_cleanup,
                         args.preserve_video, args.trim_silence, args.silence_threshold_db, args.min_silence_sec,
                         args.output_dir, args.track)
        print(json.dumps(obj, ensure_ascii=False, indent=2))
        return 0 if obj.get("ok") and obj.get("gate_passed") else 1
    if args.cmd == "review-link":
        return _emit(s.do_create_review_link(args.file, args.preset, args.voice_cleanup, args.title))
    if args.cmd == "credits":
        return _emit(s.do_check_credits())
    if args.cmd == "serve":
        s.mcp.run(transport="stdio")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
