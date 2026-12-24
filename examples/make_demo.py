"""Regenerate the synthetic Before/After demo assets for README (no real media is used).

Usage:  python examples/make_demo.py [--out docs/demo]
Needs: ffmpeg/ffprobe on PATH, and the sound-qc package installed (pip install -e .).
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from sound_qc_mcp import v03

ROOT = Path(__file__).resolve().parents[1]

SRT = """1
00:00:02,200 --> 00:00:05,900
Welcome to the synthetic lecture sample

2
00:00:05,500 --> 00:00:05,700
this cue overlaps and is far too short

3
00:00:12,800 --> 00:00:17,000
Today we will check loudness, silence and subtitle timing in one delivery step for a very long caption line

4
00:00:17,200 --> 00:00:21,000
Thanks for watching
"""


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def parse_srt(path: Path) -> list[tuple[float, float, str]]:
    import re
    out = []
    for block in re.split(r"\n\s*\n", path.read_text(encoding="utf-8").strip()):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if idx is None:
            continue
        def sec(t: str) -> float:
            h, m, rest = t.strip().replace(",", ".").split(":")
            return int(h) * 3600 + int(m) * 60 + float(rest)
        a, b = lines[idx].split("-->")
        out.append((sec(a), sec(b), "\n".join(lines[idx + 1:])))
    return out


def panel(video: Path, srt: Path | None, title: str, stats: str, dst: Path, seconds: float) -> None:
    """Video picture (with burned captions) on top, waveform of its audio below, title + stats overlay."""
    chain = "[0:v]scale=640:360"
    # draw captions with drawtext (libass renders nothing on some fontconfig setups)
    for a, b, text in parse_srt(srt) if srt is not None else []:
        safe = text.replace("\\", "").replace("'", "").replace(":", "\\:").replace("%", "\\%")
        lines = safe.split("\n")
        for k, ln in enumerate(lines):
            y = 318 - (len(lines) - 1 - k) * 26
            chain += (f",drawtext=text='{ln}':x=(w-text_w)/2:y={y}:fontsize=20:fontcolor=white:"
                      f"box=1:boxcolor=black@0.55:boxborderw=6:enable='between(t,{a:.3f},{b:.3f})'")
    chain += "[pic]"
    fc = (f"{chain};[0:a]showwaves=s=640x120:mode=cline:colors=0x58a6ff:scale=sqrt,format=yuv420p[wv];"
          f"[pic][wv]vstack=inputs=2,"
          f"drawbox=x=0:y=0:w=640:h=40:color=black@0.6:t=fill,"
          f"drawtext=text='{title}':x=12:y=9:fontsize=22:fontcolor=white,"
          f"pad=640:520:0:0:black,"
          f"drawtext=text='{stats}':x=12:y=490:fontsize=18:fontcolor=white[out]")
    ff("-i", str(video), "-filter_complex", fc, "-map", "[out]", "-t", f"{seconds:.3f}", "-an",
       "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", str(dst))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "docs" / "demo"))
    out = Path(ap.parse_args().out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    src = out / "lecture_sample.mp4"
    srt = out / "lecture_sample.srt"
    ff("-f", "lavfi", "-i", "color=c=0x1f3b57:s=1280x720:r=30:d=24",
       "-f", "lavfi", "-i", "sine=frequency=180:duration=24:sample_rate=48000",
       "-filter_complex", "[1:a]volume='if(lt(t,2.5)+between(t,9,12.5)+gt(t,21.5),0.0005,0.08)':eval=frame,"
                          "tremolo=f=3:d=0.6,aformat=channel_layouts=stereo[a]",
       "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src))
    srt.write_text(SRT, encoding="utf-8")
    r = v03.do_deliver_video_master(str(src), str(srt), output_dir=str(out / "delivery"))
    if not r.get("ok"):
        raise SystemExit(json.dumps(r, ensure_ascii=False))
    b, a = r["audio"]["before"], r["audio"]["after"]
    trim = r["silence_trim"]
    before_stats = f"{b['integrated_lufs']} LUFS   {trim['duration_before_sec']:.1f} s   subtitles FAIL"
    after_stats = (f"{a['integrated_lufs']} LUFS   {trim['duration_after_sec']:.1f} s   "
                   f"subtitles {r['subtitles']['verdict_after']}   QC {r['verdict']}")
    pb, pa = out / "_before.mp4", out / "_after.mp4"
    panel(src, srt, "BEFORE  (source)", before_stats, pb, trim["duration_before_sec"])
    panel(Path(r["delivery_video"]), Path(r["subtitle_sidecar"]), "AFTER  (delivery master)", after_stats, pa,
          trim["duration_after_sec"])
    side = out / "before_after.mp4"
    ff("-i", str(pb), "-i", str(pa), "-filter_complex",
       "[0:v]tpad=stop_mode=clone:stop_duration=10[l];[1:v]tpad=stop_mode=clone:stop_duration=10[r];"
       "[l][r]hstack=inputs=2,trim=duration=24,setpts=PTS-STARTPTS[v]",
       "-map", "[v]", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "22", str(side))
    gif = out / "before_after.gif"
    ff("-i", str(side), "-vf", "fps=6,scale=960:-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=96[p];"
       "[s1][p]paletteuse=dither=bayer", "-loop", "0", str(gif))
    ff("-ss", "6", "-i", str(side), "-frames:v", "1", str(out / "before_after.png"))
    for f in (pb, pa, side):
        f.unlink()
    summary = {"before": before_stats, "after": after_stats, "verdict": r["verdict"],
               "silence_trim": {k: trim.get(k) for k in ("trimmed_sec", "region_count")},
               "subtitles": {k: r["subtitles"].get(k) for k in ("verdict_before", "verdict_after_fix", "verdict_after")}}
    (out / "demo_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
