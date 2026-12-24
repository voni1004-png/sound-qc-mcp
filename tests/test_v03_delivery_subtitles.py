"""v0.3.0 tests: delivery master, optional subtitle toolset, CLI. Synthetic media only (generated with ffmpeg)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sound_qc_mcp import delivery, v03

DEFAULT_TOOLS = {"sound_qc_list_presets", "sound_qc_analyze", "sound_qc_fix", "sound_qc_batch",
                 "sound_qc_create_review_link", "sound_qc_check_credits", "deliver_video_master"}
SUBTITLE_TOOLS = {"subtitle_inspect", "subtitle_audit", "subtitle_fix", "subtitle_convert", "subtitle_diff_sync"}

BAD_SRT = """1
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


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def make_video(tmp: Path, name: str = "lecture.mp4") -> Path:
    dst = tmp / name
    _ff("-f", "lavfi", "-i", "color=c=0x1f3b57:s=640x360:r=30:d=24",
        "-f", "lavfi", "-i", "sine=frequency=180:duration=24:sample_rate=48000",
        "-filter_complex", "[1:a]volume='if(lt(t,2.5)+between(t,9,12.5)+gt(t,21.5),0.0005,0.08)':eval=frame,"
                           "tremolo=f=3:d=0.6,aformat=channel_layouts=stereo[a]",
        "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(dst))
    return dst


def probe(p: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def payload(result) -> dict:
    if getattr(result, "structuredContent", None):
        sc = result.structuredContent
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


# --------------------------------------------------------------------------- unit: timeline mapping
def test_map_time_and_remap_cues():
    segs = [(2.0, 9.0), (12.0, 21.0)]
    assert delivery.map_time(0.5, segs) == 0.0
    assert delivery.map_time(3.0, segs) == pytest.approx(1.0)
    assert delivery.map_time(10.0, segs) == pytest.approx(7.0)  # inside cut -> snaps to boundary
    assert delivery.map_time(13.0, segs) == pytest.approx(8.0)
    assert delivery.map_time(30.0, segs) == pytest.approx(16.0)

    class C:
        def __init__(self, i, s, e):
            self.index, self.start_ms, self.end_ms, self.text = i, s, e, f"c{i}"

    cues = [C(1, 2200, 5900), C(2, 9500, 11000), C(3, 12800, 17000), C(4, 21500, 23000)]
    out, info = delivery.remap_cues(cues, segs)
    assert info["dropped_in_removed_silence"] == 2
    assert [(c.start_ms, c.end_ms) for c in out] == [(200, 3900), (7800, 12000)]
    assert cues[0].start_ms == 2200  # inputs not mutated


def test_parse_toolsets():
    assert v03.parse_toolsets(None) == ("audio",)
    assert v03.parse_toolsets("audio,subtitle") == ("audio", "subtitle")
    assert v03.parse_toolsets("subtitle") == ("audio", "subtitle")
    assert v03.parse_toolsets("all") == ("audio", "subtitle")
    with pytest.raises(ValueError):
        v03.parse_toolsets("video")


# --------------------------------------------------------------------------- delivery core
def test_deliver_with_subtitles_trims_and_retimes(tmp_path: Path):
    video = make_video(tmp_path)
    srt = tmp_path / "lecture.srt"
    srt.write_text(BAD_SRT, encoding="utf-8")
    src_bytes, srt_bytes = video.read_bytes(), srt.read_bytes()

    r = v03.do_deliver_video_master(str(video), str(srt))
    assert r["ok"], r
    assert r["schema_version"] == "1.0"
    out = Path(r["delivery_video"])
    assert out.suffix == ".mp4" and out.is_file()
    assert video.read_bytes() == src_bytes and srt.read_bytes() == srt_bytes, "originals must not change"

    st = probe(out)
    kinds = [s["codec_type"] for s in st["streams"]]
    assert "video" in kinds and "audio" in kinds and "subtitle" in kinds, kinds
    v = next(s for s in st["streams"] if s["codec_type"] == "video")
    assert v["codec_name"] == "h264" and (v["width"], v["height"]) == (640, 360)
    assert next(s for s in st["streams"] if s["codec_type"] == "audio")["codec_name"] == "aac"

    trim = r["silence_trim"]
    assert trim["changed"] and trim["video_reencoded"]
    assert float(st["format"]["duration"]) < 20.0
    assert abs(float(st["format"]["duration"]) - trim["duration_after_sec"]) < 0.3

    a = r["audio"]["after"]
    assert abs(a["integrated_lufs"] - (-14.0)) <= 1.0, a
    assert a["true_peak_dbtp"] <= -0.95, a

    side = Path(r["subtitle_sidecar"])
    text = side.read_text(encoding="utf-8")
    assert "Thanks for watching" in text
    # first cue started at 2.2 s; leading silence (~2.36 s) removed -> retimed near 0
    first = [ln for ln in text.splitlines() if "-->" in ln][0]
    assert first.startswith("00:00:00,"), first
    assert r["subtitles"]["verdict_before"] == "FAIL"
    assert r["subtitles"]["embedded_in_mp4"] is True
    assert Path(r["qc_report_json"]).is_file() and Path(r["qc_report_html"]).is_file()
    rep = json.loads(Path(r["qc_report_json"]).read_text(encoding="utf-8"))
    assert rep["report_type"] == "delivery_video_master_qc" and rep["verdict"] == r["verdict"]
    assert "QC 성적서" in Path(r["qc_report_html"]).read_text(encoding="utf-8")

    # second run never overwrites the first delivery
    r2 = v03.do_deliver_video_master(str(video), str(srt))
    assert r2["ok"] and r2["delivery_video"] != r["delivery_video"]


def test_deliver_without_trim_copies_video_and_without_subtitles(tmp_path: Path):
    video = make_video(tmp_path)
    r = v03.do_deliver_video_master(str(video), trim_silence=False, report_language="en")
    assert r["ok"], r
    assert r["silence_trim"]["video_reencoded"] is False
    out = Path(r["delivery_video"])
    md5 = lambda p: subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"],
                                   check=True, capture_output=True, text=True).stdout.strip()
    assert md5(video) == md5(out)
    assert r["subtitle_sidecar"] is None
    assert "Delivery Video QC Report" in Path(r["qc_report_html"]).read_text(encoding="utf-8")
    kinds = [s["codec_type"] for s in probe(out)["streams"]]
    assert "subtitle" not in kinds


def test_deliver_uses_embedded_subtitles(tmp_path: Path):
    video = make_video(tmp_path)
    srt = tmp_path / "lecture.srt"
    srt.write_text(BAD_SRT, encoding="utf-8")
    muxed = tmp_path / "with_subs.mp4"
    _ff("-i", str(video), "-i", str(srt), "-map", "0", "-map", "1:s:0", "-c", "copy", "-c:s", "mov_text", str(muxed))
    r = v03.do_deliver_video_master(str(muxed))
    assert r["ok"], r
    assert r["subtitles"]["source"] == "embedded"
    assert r["subtitle_sidecar"] and Path(r["subtitle_sidecar"]).is_file()


def test_deliver_errors(tmp_path: Path):
    wav = tmp_path / "a.wav"
    _ff("-f", "lavfi", "-i", "sine=frequency=220:duration=3", str(wav))
    r = v03.do_deliver_video_master(str(wav))
    assert r["ok"] is False and r["error"] == "not_a_video" and r["schema_version"] == "1.0"
    video = make_video(tmp_path)
    r = v03.do_deliver_video_master(str(video), str(tmp_path / "missing.srt"))
    assert r["ok"] is False and r["error"] == "subtitle_not_found", r
    r = v03.do_deliver_video_master(str(video), subtitle_profile="nope")
    assert r["ok"] is False and r["error"] == "unknown_subtitle_profile", r
    assert not list(tmp_path.glob("sound_qc_output/*.mp4"))


# --------------------------------------------------------------------------- MCP stdio
async def _list_and_call(tmp: Path, extra_args: list[str], env_extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env.pop("SOUND_QC_TOOLSETS", None)
    env.update(env_extra or {})
    params = StdioServerParameters(command=sys.executable, args=["-m", "sound_qc_mcp", *extra_args], env=env, cwd=str(tmp))
    res: dict = {}
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            res["version"] = init.serverInfo.version
            res["tools"] = {t.name for t in (await s.list_tools()).tools}
            if "subtitle_audit" in res["tools"]:
                res["audit"] = payload(await s.call_tool("subtitle_audit", {"path": "lecture.srt"}))
                res["convert"] = payload(await s.call_tool("subtitle_convert", {"path": "lecture.srt", "target_format": "vtt"}))
            video = tmp / "lecture.mp4"
            if video.is_file():
                res["deliver"] = payload(await s.call_tool("deliver_video_master",
                                                           {"video_path": str(video), "subtitle_path": str(tmp / "lecture.srt")}))
            res["presets"] = payload(await s.call_tool("sound_qc_list_presets", {}))
            res["missing"] = payload(await s.call_tool("sound_qc_analyze", {"file_path": str(tmp / "nope.wav")}))
    return res


def test_mcp_default_toolset_and_deliver(tmp_path: Path):
    make_video(tmp_path)
    (tmp_path / "lecture.srt").write_text(BAD_SRT, encoding="utf-8")
    r = asyncio.run(_list_and_call(tmp_path, []))
    assert r["version"] == "0.3.0"
    assert r["tools"] == DEFAULT_TOOLS, r["tools"]
    assert len(r["tools"]) <= 8
    assert r["deliver"]["ok"], r["deliver"]
    assert r["deliver"]["verdict"] in ("PASS", "WARN")
    assert r["presets"]["schema_version"] == "1.0"
    assert r["missing"]["ok"] is False and r["missing"]["schema_version"] == "1.0" and r["missing"].get("next_step")


def test_mcp_subtitle_toolset_flag_and_env(tmp_path: Path):
    (tmp_path / "lecture.srt").write_text(BAD_SRT, encoding="utf-8")
    r = asyncio.run(_list_and_call(tmp_path, ["--toolsets", "audio,subtitle"]))
    assert r["tools"] == DEFAULT_TOOLS | SUBTITLE_TOOLS, r["tools"]
    assert r["audit"]["tool"] == "subtitle_audit" and r["audit"]["status"] == "fail"
    assert r["convert"]["ok"] is True and (tmp_path / "lecture.vtt").is_file()
    r2 = asyncio.run(_list_and_call(tmp_path, [], {"SOUND_QC_TOOLSETS": "all"}))
    assert r2["tools"] == DEFAULT_TOOLS | SUBTITLE_TOOLS


# --------------------------------------------------------------------------- CLI
def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "sound_qc_mcp.cli", *args], cwd=str(cwd), capture_output=True, text=True)


def test_cli_deliver_and_subtitle(tmp_path: Path):
    make_video(tmp_path)
    (tmp_path / "lecture.srt").write_text(BAD_SRT, encoding="utf-8")
    p = _cli("deliver", "lecture.mp4", "--subtitle", "lecture.srt", "--report-language", "en", cwd=tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    obj = json.loads(p.stdout)
    assert obj["ok"] and obj["schema_version"] == "1.0" and Path(obj["delivery_video"]).is_file()
    p = _cli("subtitle", "audit", "lecture.srt", cwd=tmp_path)
    assert p.returncode == 1  # FAIL gate -> exit 1
    assert json.loads(p.stdout)["tool"] == "subtitle_audit"
    p = _cli("subtitle", "fix", "lecture.srt", "--wrap", "--clamp-duration", cwd=tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (tmp_path / "lecture.fixed.srt").is_file()
    p = _cli("subtitle", "convert", "lecture.srt", "--to", "ass", cwd=tmp_path)
    assert p.returncode == 0 and (tmp_path / "lecture.ass").is_file(), p.stdout + p.stderr
    p = _cli("presets", cwd=tmp_path)
    assert json.loads(p.stdout)["schema_version"] == "1.0"


def test_subtitle_allowlist(tmp_path: Path, monkeypatch):
    inside = tmp_path / "in"
    outside = tmp_path / "out"
    inside.mkdir()
    outside.mkdir()
    (outside / "x.srt").write_text(BAD_SRT, encoding="utf-8")
    monkeypatch.setenv("SOUND_QC_ALLOWED_DIRS", str(inside))
    r = v03.do_subtitle_audit(str(outside / "x.srt"))
    assert r["ok"] is False and r.get("error_code") == "SUB_SEC_OUTSIDE_ALLOWED_DIRS", r
    video = make_video(inside)
    r = v03.do_deliver_video_master(str(video), str(outside / "x.srt"))
    assert r["ok"] is False and r["error"] == "path_not_allowed", r
