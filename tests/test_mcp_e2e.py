"""End-to-end test over the real MCP stdio JSON-RPC protocol.

Run:  pytest -q tests/test_mcp_e2e.py
Env:  SOUND_QC_TEST_FILE  path to a media file (default: tests/fixtures sample generated with ffmpeg)
      SOUND_QC_API_URL    review server (default http://127.0.0.1:8765); review-link step is skipped if unreachable
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {"sound_qc_list_presets", "sound_qc_analyze", "sound_qc_fix", "sound_qc_batch",
                  "sound_qc_create_review_link", "sound_qc_check_credits"}


def _sample(tmp: Path) -> Path:
    env = os.environ.get("SOUND_QC_TEST_FILE")
    if env and Path(env).is_file():
        dst = tmp / Path(env).name
        shutil.copy(env, dst)
        return dst
    dst = tmp / "sample_quiet.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=6",
                    "-af", "volume=-24dB", "-ar", "44100", str(dst)], check=True)
    return dst


def _payload(result) -> dict:
    if getattr(result, "structuredContent", None):
        sc = result.structuredContent
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


async def _run() -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="sqc_e2e_"))
    try:
        src = _sample(tmp)
        before_hash = src.read_bytes()
        env = dict(os.environ)
        env.pop("SOUND_QC_API_KEY", None)
        params = StdioServerParameters(command=sys.executable, args=["-m", "sound_qc_mcp"], env=env, cwd=str(tmp))
        report: dict = {}
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                init = await s.initialize()
                report["server"] = f"{init.serverInfo.name} {init.serverInfo.version}"
                tools = (await s.list_tools()).tools
                names = {t.name for t in tools}
                assert names == EXPECTED_TOOLS | {"deliver_video_master"}, names
                report["tools"] = sorted(names)

                p = _payload(await s.call_tool("sound_qc_list_presets", {}))
                assert p["ok"] and set(p["presets"]) == {"youtube", "podcast", "vocal_lecture", "broadcast"}

                a = _payload(await s.call_tool("sound_qc_analyze", {"file_path": str(src), "preset": "podcast"}))
                assert a["ok"], a
                assert "waveform" not in a
                report["analyze"] = a["metrics"]

                f = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(src), "preset": "podcast",
                                                             "voice_cleanup": True}))
                assert f["ok"], f
                out = Path(f["output_path"])
                assert out.is_file() and out != src
                assert src.read_bytes() == before_hash, "source file was modified"
                report["fix"] = {"output": out.name, "passed": f["passed"], "before": f["before"]["integrated_lufs"],
                                 "after": f["after"]["integrated_lufs"], "score": [f["before"]["score"], f["after"]["score"]]}

                v = _payload(await s.call_tool("sound_qc_analyze", {"file_path": str(out), "preset": "podcast"}))
                assert v["ok"]

                # error handling: missing file, traversal outside allow-list is tested separately below
                e = _payload(await s.call_tool("sound_qc_analyze", {"file_path": str(tmp / "nope.wav")}))
                assert e["ok"] is False and e["error"] == "file_not_found", e

                c = _payload(await s.call_tool("sound_qc_check_credits", {}))
                assert c["ok"] and c["mode"] == "local_free"
                report["credits"] = c["mode"]

                base = os.environ.get("SOUND_QC_API_URL", "http://127.0.0.1:8765").rstrip("/")
                try:
                    reachable = httpx.get(f"{base}/api/health", timeout=3).status_code < 500
                except Exception:
                    reachable = False
                rl = _payload(await s.call_tool("sound_qc_create_review_link",
                                               {"file_path": str(out), "preset": "podcast", "title": "MCP E2E"}))
                if reachable:
                    assert rl["ok"], rl
                    rv = httpx.get(rl["review_url"], timeout=10)
                    rp = httpx.get(rl["report_url"], timeout=10)
                    assert rv.status_code == 200 and rp.status_code == 200, (rv.status_code, rp.status_code)
                    report["review_link"] = {"review_url": rl["review_url"], "review_status": rv.status_code,
                                             "report_status": rp.status_code, "mode": rl["server_mode"]}
                else:
                    assert rl["ok"] is False and rl["error"] == "review_server_unreachable", rl
                    report["review_link"] = "skipped (server unreachable, fallback returned)"
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_mcp_stdio_e2e():
    report = asyncio.run(_run())
    print(json.dumps(report, ensure_ascii=False, indent=2))


async def _allowlist() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sqc_allow_"))
    try:
        allowed = tmp / "allowed"
        allowed.mkdir()
        outside = tmp / "outside.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=2",
                        str(outside)], check=True)
        (allowed / "link.wav").symlink_to(outside)
        env = dict(os.environ, SOUND_QC_ALLOWED_DIRS=str(allowed))
        params = StdioServerParameters(command=sys.executable, args=["-m", "sound_qc_mcp"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                for fp in (str(outside), str(allowed / ".." / "outside.wav"), str(allowed / "link.wav")):
                    r = _payload(await s.call_tool("sound_qc_analyze", {"file_path": fp}))
                    assert r["ok"] is False and r["error"] == "path_not_allowed", (fp, r)
                r = _payload(await s.call_tool("sound_qc_analyze", {"file_path": "https://example.com/a.wav"}))
                assert r["error"] == "invalid_path", r
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_allowed_dirs_blocks_traversal_and_symlinks():
    asyncio.run(_allowlist())


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_run()), ensure_ascii=False, indent=2))
    asyncio.run(_allowlist())
    print("allowlist checks PASS")


# ---------------------------------------------------------------------------
# v0.2.0: batch gate, lossless video audio replacement, silence trimming
# ---------------------------------------------------------------------------
# Optional folder of real sample media for v0.2 tests (env override); synthetic ffmpeg media is used otherwise.
REAL = Path(os.environ.get("SOUND_QC_TEST_SAMPLES") or Path(__file__).resolve().parent / "samples_real")


def _sha(p: Path) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def _probe_streams(p: Path) -> list[dict]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height",
                          "-of", "json", str(p)], check=True, capture_output=True, text=True).stdout
    return json.loads(out)["streams"]


def _video_md5(p: Path) -> str:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:V", "-c", "copy", "-f", "md5", "-"],
                          check=True, capture_output=True, text=True).stdout.strip()


def _speech(tmp: Path) -> Path:
    src = REAL / "02_korean_wiki_narration.mp3"
    dst = tmp / "speech.mp3"
    if src.is_file():
        shutil.copy(src, dst)
    else:
        _ff("-f", "lavfi", "-i", "sine=frequency=300:duration=8", "-af", "volume=-12dB", str(dst))
    return dst


def _make_media(tmp: Path) -> dict:
    speech = _speech(tmp)
    padded = tmp / "padded_speech.wav"
    _ff("-i", str(speech), "-af", "adelay=2000:all=1,apad=pad_dur=2", "-ar", "44100", str(padded))
    quiet = tmp / "quiet.wav"
    q = REAL / "05_conference_plenary_quiet.wav"
    if q.is_file():
        shutil.copy(q, quiet)
    else:
        _ff("-f", "lavfi", "-i", "sine=frequency=220:duration=6", "-af", "volume=-24dB", str(quiet))
    vids = {}
    for ext in ("mp4", "mov", "mkv"):
        v = tmp / f"dub_quiet.{ext}"
        _ff("-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30", "-i", str(quiet), "-t", "12",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-shortest", str(v))
        vids[ext] = v
    return {"speech": speech, "padded": padded, "quiet": quiet, **vids}


async def _v02() -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="sqc_v02_"))
    report: dict = {}
    try:
        m = _make_media(tmp)
        hashes = {k: _sha(v) for k, v in m.items()}
        env = dict(os.environ)
        env.pop("SOUND_QC_API_KEY", None)
        params = StdioServerParameters(command=sys.executable, args=["-m", "sound_qc_mcp"], env=env, cwd=str(tmp))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                init = await s.initialize()
                assert init.serverInfo.version == "0.3.0", init.serverInfo.version
                tools = (await s.list_tools()).tools
                names = {t.name for t in tools}
                assert names == EXPECTED_TOOLS | {"sound_qc_batch", "deliver_video_master"}, names
                fix_tool = next(t for t in tools if t.name == "sound_qc_fix")
                props = fix_tool.inputSchema["properties"]
                for k in ("preserve_video", "trim_silence", "silence_threshold_db", "min_silence_sec"):
                    assert k in props, k
                report["tools"] = sorted(names)

                # 1) silence trimming on padded speech
                t = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(m["padded"]), "preset": "podcast",
                                                             "trim_silence": True, "output_dir": str(tmp / "trim")}))
                assert t["ok"], t
                assert t["trimmed_sec"] > 3.0, t
                assert t["duration_after_sec"] < t["duration_before_sec"], t
                assert t["passed"] is True, t
                assert Path(t["output_path"]).name.endswith("_trim.wav")
                report["trim"] = {k: t[k] for k in ("duration_before_sec", "duration_after_sec", "trimmed_sec", "passed")}
                report["trim"]["after_lufs"] = t["after"]["integrated_lufs"]

                # invalid silence params
                bad_res = await s.call_tool("sound_qc_fix", {"file_path": str(m["padded"]), "trim_silence": True,
                                                          "silence_threshold_db": -200})
                # rejected by the schema (-80..-10) or returned as a structured error; never processed
                assert getattr(bad_res, "isError", False) or _payload(bad_res).get("ok") is False, bad_res

                # 2) video: lossless video stream copy + fixed audio (mp4, mov, mkv)
                report["video"] = {}
                for ext in ("mp4", "mov", "mkv"):
                    src = m[ext]
                    vmd5 = _video_md5(src)
                    f = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(src), "preset": "youtube",
                                                                 "output_dir": str(tmp / "video")}))
                    assert f["ok"], f
                    out = Path(f["output_path"])
                    assert out.suffix == f".{ext}", out
                    assert f["video_preserved"] is True and f["video"]["video_stream_copied_identical"] is True, f
                    st = _probe_streams(out)
                    vs = [x for x in st if x["codec_type"] == "video"]
                    au = [x for x in st if x["codec_type"] == "audio"]
                    assert vs and vs[0]["codec_name"] == "h264" and (vs[0]["width"], vs[0]["height"]) == (1280, 720), st
                    assert au and au[0]["codec_name"] == "aac", st
                    assert _video_md5(out) == vmd5, "video packets changed"
                    assert f["passed"] is True and abs(f["after"]["integrated_lufs"] - (-14.0)) <= 1.0, f["after"]
                    report["video"][ext] = {"before_lufs": f["before"]["integrated_lufs"],
                                            "after_lufs": f["after"]["integrated_lufs"], "passed": f["passed"],
                                            "video_md5_same": True}

                # explicit preserve_video=false -> audio only
                ao = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(m["mp4"]), "preserve_video": False,
                                                              "output_dir": str(tmp / "video")}))
                assert ao["ok"] and ao["video_preserved"] is False, ao
                assert all(x["codec_type"] != "video" for x in _probe_streams(Path(ao["output_path"])))

                # 3) video + trim_silence with video kept -> refused (A/V sync protection)
                c = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(m["mp4"]), "trim_silence": True,
                                                             "output_dir": str(tmp / "video")}))
                assert c["ok"] is False and c["error"] == "av_sync_conflict" and c.get("hint"), c
                c2 = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(m["mp4"]), "trim_silence": True,
                                                              "preserve_video": True, "output_dir": str(tmp / "video")}))
                assert c2["ok"] is False and c2["error"] == "av_sync_conflict", c2
                # audio-only export from video may trim
                c3 = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(m["mp4"]), "trim_silence": True,
                                                              "preserve_video": False, "output_dir": str(tmp / "video")}))
                assert c3["ok"] and "trimmed_sec" in c3, c3
                report["video_trim_conflict"] = c["error"]

                # 4) batch gate
                b = tmp / "batch"
                b.mkdir()
                ok_src = REAL / "10_korean_speech_lee.wav"
                if ok_src.is_file():
                    shutil.copy(ok_src, b / "ok_speech.wav")
                else:
                    shutil.copy(m["speech"], b / "ok_speech.wav")
                shutil.copy(m["quiet"], b / "quiet.wav")
                shutil.copy(m["mp4"], b / "dub_quiet.mp4")
                (b / "notes.txt").write_text("not media")
                (b / "link.wav").symlink_to(m["quiet"])
                b_hash = {p.name: _sha(p) for p in b.iterdir() if p.is_file() and not p.is_symlink()}

                a = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(b), "preset": "podcast"}))
                assert a["ok"], a
                assert set(a["summary"]) == {"total", "passed", "failed", "fixed", "errors"}, a["summary"]
                assert a["summary"]["total"] == 3 and a["summary"]["failed"] >= 2, a["summary"]
                assert a["gate_passed"] is False
                assert a["skipped"]["symlinks"] == 1 and a["skipped"]["unsupported"] == 1, a["skipped"]
                assert not (b / "sound_qc_output").exists(), "analyze mode must not create outputs"

                fx = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(b), "preset": "podcast",
                                                                "mode": "fix_failed", "voice_cleanup": True}))
                assert fx["ok"], fx
                assert fx["summary"]["fixed"] >= 2, fx
                for it in fx["items"]:
                    if it.get("output_path"):
                        assert "_qc_fixed" in Path(it["output_path"]).name and Path(it["output_path"]).is_file(), it
                        if it["file"].endswith(".mp4"):
                            assert it["output_path"].endswith(".mp4") and it.get("video_preserved") is True, it
                            assert _video_md5(Path(it["output_path"])) == _video_md5(b / "dub_quiet.mp4")
                for name, h in b_hash.items():
                    assert _sha(b / name) == h, f"original changed: {name}"
                report["batch"] = {"analyze": a["summary"], "analyze_gate": a["gate_passed"],
                                   "fix_failed": fx["summary"], "fix_failed_gate": fx["gate_passed"]}
                if ok_src.is_file():
                    assert fx["gate_passed"] is True and fx["summary"]["failed"] == 0, fx
                    skipped_ok = [i for i in fx["items"] if i["action"] == "skipped_already_passed"]
                    assert len(skipped_ok) == 1, fx["items"]

                # fix_all + recursive flag accepted; batch trim on video -> per-file av_sync_conflict error
                fa = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(b), "mode": "fix_all",
                                                                "recursive": True, "trim_silence": True,
                                                                "output_dir": str(tmp / "batch_all")}))
                assert fa["ok"], fa
                vid_items = [i for i in fa["items"] if i["file"].endswith(".mp4")]
                assert vid_items and vid_items[0]["status"] == "error" and vid_items[0]["error"] == "av_sync_conflict", fa
                assert fa["gate_passed"] is False

                tr = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(b), "max_files": 1}))
                assert tr["ok"] and tr["truncated"] is True and tr["gate_passed"] is False, tr
                for args, code in (({"dir_path": str(b), "max_files": 500}, "invalid_max_files"),
                                   ({"dir_path": str(b), "mode": "delete_all"}, None),
                                   ({"dir_path": "https://example.com/x"}, "invalid_path"),
                                   ({"dir_path": str(b / "quiet.wav")}, "not_a_folder")):
                    r = await s.call_tool("sound_qc_batch", args)
                    if code is None or getattr(r, "isError", False):
                        assert getattr(r, "isError", False) or _payload(r).get("ok") is False, r
                        continue
                    p = _payload(r)
                    assert p["ok"] is False and p["error"] == code, (args, p)
                link_dir = tmp / "batch_link"
                link_dir.symlink_to(b)
                p = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(link_dir)}))
                assert p["ok"] is False and p["error"] == "symlink_not_allowed", p

        for k, v in m.items():
            assert _sha(v) == hashes[k], f"source modified: {k}"
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_mcp_v02_batch_video_trim():
    report = asyncio.run(_v02())
    print(json.dumps(report, ensure_ascii=False, indent=2))


async def _v02_allowlist() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sqc_v02_allow_"))
    try:
        allowed = tmp / "allowed"
        allowed.mkdir()
        outside = tmp / "outside"
        outside.mkdir()
        _ff("-f", "lavfi", "-i", "sine=frequency=220:duration=3", str(outside / "a.wav"))
        (allowed / "linked_dir").symlink_to(outside)
        env = dict(os.environ, SOUND_QC_ALLOWED_DIRS=str(allowed))
        params = StdioServerParameters(command=sys.executable, args=["-m", "sound_qc_mcp"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                for d in (str(outside), str(allowed / ".." / "outside"), str(allowed / "linked_dir")):
                    r = _payload(await s.call_tool("sound_qc_batch", {"dir_path": d, "mode": "fix_all"}))
                    assert r["ok"] is False and r["error"] in ("path_not_allowed", "symlink_not_allowed"), (d, r)
                r = _payload(await s.call_tool("sound_qc_batch", {"dir_path": str(allowed), "mode": "fix_all",
                                                               "output_dir": str(outside / "out")}))
                assert r["ok"] is False and r["error"] == "path_not_allowed", r
                assert not (outside / "out").exists()
                r = _payload(await s.call_tool("sound_qc_fix", {"file_path": str(outside / "a.wav"),
                                                             "trim_silence": True}))
                assert r["ok"] is False and r["error"] == "path_not_allowed", r
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_v02_batch_allowed_dirs_blocks_escape():
    asyncio.run(_v02_allowlist())
