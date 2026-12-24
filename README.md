<!-- mcp-name: io.github.voni1004-png/sound-qc-mcp -->
# Sound QC MCP

[![Sound QC MCP on Glama](https://glama.ai/mcp/servers/voni1004-png/sound-qc-mcp/badges/score.svg)](https://glama.ai/mcp/servers/voni1004-png/sound-qc-mcp)

**Free, local-first MCP server, Agent Skill and CLI that acts as the final audio QC and fixing gate for AI video, dubbing and podcast pipelines** — folder batch pass/fail gates, loudness normalization (LUFS / True Peak), lossless video audio replacement (video stream copy), safe silence trimming, voice cleanup, and login-free client timecode review links.

> Status: pre-release v0.3.0 (working copy). Not yet published to PyPI or any MCP registry. Install from source or GitHub until then.

**New in v0.3:** `deliver_video_master` turns ONE video into a delivery MP4 (loudness normalized, long silences cut from video and audio together, corrected subtitles retimed and soft-embedded) plus a QC report (성적서, JSON + HTML). Subtitle QA / repair / conversion from subsync-gate is available as an optional toolset (`--toolsets audio,subtitle`).

## For AI Agents (Instant Run via GitHub)

PyPI publication is pending, so run the server straight from GitHub (requires [`uv`](https://docs.astral.sh/uv/)):

```bash
# MCP server over stdio (works now, no PyPI needed)
uvx --from git+https://github.com/voni1004-png/sound-qc-mcp.git sound-qc-mcp

# CLI
uvx --from git+https://github.com/voni1004-png/sound-qc-mcp.git sound-qc --help
```

MCP client config (Cursor / Claude Desktop / Claude Code):

```json
{
  "mcpServers": {
    "sound-qc": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/voni1004-png/sound-qc-mcp.git", "sound-qc-mcp"]
    }
  }
}
```

After the PyPI release: `uvx sound-qc-mcp`. To enable subtitle tools, add `--toolsets`, `audio,subtitle` to the server arguments, or set `SOUND_QC_TOOLSETS=audio,subtitle`. Machine-readable metadata: [`llms.txt`](llms.txt), [`server.json`](server.json) (registry name `io.github.voni1004-png/sound-qc-mcp`), [`smithery.yaml`](smithery.yaml), [`mcp.json`](mcp.json), Agent Skill [`skills/sound-qc/SKILL.md`](skills/sound-qc/SKILL.md).

## Before / After (synthetic sample)

![Before/After: quiet source with long silences and broken subtitles vs. delivery master](docs/demo/before_after.gif)

One call, `sound-qc deliver docs/demo/lecture_sample.mp4 --subtitle docs/demo/lecture_sample.srt`: loudness -46.9 → -13.9 LUFS, 24.0 s → 16.3 s (leading, middle and trailing silence cut from picture and sound together), subtitles FAIL → repaired and retimed to the cuts, QC report written. Sample files: [`docs/demo/`](docs/demo/) (regenerate with `python examples/make_demo.py`).

## Why agents choose it
- **One call per folder, not per file**: `sound_qc_batch` scans a folder, checks every audio/video file and returns a CI-friendly gate (`gate_passed`, `summary`, `items`). `fix_failed` fixes only the files below spec.
- **Video stays untouched**: for mp4 / mov / mkv inputs the picture is stream-copied (`-c:v copy`, bit-identical packets) and only the audio track is replaced with the fixed AAC 192k track.
- **Safe dead-air removal**: `trim_silence` removes long leading/trailing silence and shortens over-long pauses while keeping padding around speech, and reports before/after durations.
- **Zero-friction local core**: runs offline over `stdio`; analysis, fixes, batch, trimming and voice cleanup need **no API key**.
- **Deterministic & safe**: structured JSON, FFmpeg called with argument lists (no shell), the source file is **never modified**.
- **Delivery in one call (v0.3)**: `deliver_video_master` = normalize + silence cut (A/V in sync) + subtitle repair/retime + MP4 with soft subtitles + QC report.
- **Self-describing errors**: every failure returns `ok: false`, an `error` code and a `hint` so the agent can recover. Every result carries `schema_version`.

## Features
- **4 delivery presets**: `youtube` (-14 LUFS / -1 dBTP), `podcast` (-16 / -1), `vocal_lecture` (-16 / -1.5), `broadcast` (-24 / -2, EBU R128).
- **Deep local QC**: integrated LUFS, True Peak, LRA, noise floor, clipping, silences, background music/noise classification, L/R balance, phase.
- **One-click fix + voice cleanup**: spec normalization with True Peak limiting; optional speech clean-up.
- **Folder batch gate (v0.2)**: `analyze` / `fix_failed` / `fix_all`, optional recursion, `max_files` 1..200 (default 50).
- **Lossless video audio replacement (v0.2)**: `preserve_video` (default for video inputs); `preserve_video=false` exports fixed audio only.
- **Silence trimming (v0.2)**: `trim_silence`, `silence_threshold_db` (default -40), `min_silence_sec` (default 0.8).
- **Client review links**: login-free timecode review page + QC report via a self-hosted Sound QC web server (`SOUND_QC_API_URL`).
- **Delivery master (v0.3)**: `deliver_video_master(video_path, subtitle_path?, preset, trim_silence=true, ...)`. Subtitles: external `.srt`/`.vtt`/`.ass`, or the video's embedded text subtitle track when omitted.
- **Subtitle toolset (v0.3, optional)**: `subtitle_inspect`, `subtitle_audit`, `subtitle_fix`, `subtitle_convert`, `subtitle_diff_sync` (vendored from subsync-gate-mcp, MIT). Enable with `--toolsets audio,subtitle` or `SOUND_QC_TOOLSETS=audio,subtitle`.
- Audio and video inputs: wav, mp3, m4a, flac, aac, ogg, opus, aiff, mp4, mov, m4v, mkv, webm.

## Install

From source (now):
```bash
git clone https://github.com/voni1004-png/sound-qc-mcp && cd sound-qc-mcp
uv venv && uv pip install -e .        # or: pip install -e .
```

After the PyPI release (upcoming — not yet published):
```bash
uvx sound-qc-mcp          # run the MCP server instantly (recommended)
pip install sound-qc-mcp  # installs both sound-qc-mcp and the sound-qc CLI
```

## MCP configuration (Cursor / Claude Desktop / Claude Code / Antigravity)

After PyPI release:
```json
{
  "mcpServers": {
    "sound-qc": {
      "command": "uvx",
      "args": ["sound-qc-mcp"],
      "env": { "SOUND_QC_API_URL": "http://127.0.0.1:8765" }
    }
  }
}
```

From a local checkout:
```json
{
  "mcpServers": {
    "sound-qc": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/sound-qc-mcp", "sound-qc-mcp"]
    }
  }
}
```
See `mcp.json` for a full sample.

### Agent Skill
Copy `skills/sound-qc/` into your client's skills folder (e.g. `.claude/skills/`, `.cursor/skills/`, or your agent's skills directory).

## Examples for AI video / dubbing / podcast pipelines

**1. Folder batch gate** — "Check every AI-dubbed clip in this folder and fix only the ones below spec":
```bash
sound-qc batch ./dubbed_clips --preset youtube --mode analyze
sound-qc batch ./dubbed_clips --preset youtube --mode fix_failed --voice-cleanup
```
```json
{
  "gate_passed": true,
  "summary": { "total": 4, "passed": 4, "failed": 0, "fixed": 3, "errors": 0 },
  "items": [
    { "file": "clip_01.mp4", "status": "fixed", "action": "fixed", "passed_final": true,
      "output_path": ".../sound_qc_output/clip_01_youtube_qc_fixed_vc.mp4", "video_preserved": true }
  ]
}
```
`sound-qc batch` exits with code 0 only when `gate_passed` is true, so it can be used directly as a CI / pipeline gate. `gate_passed` is true only if every checked file meets the preset (score >= 85 and no error-level issue) after processing, no file errored, and no file was left unchecked by `max_files`.

MCP equivalent: `sound_qc_batch(dir_path, preset, mode="fix_failed")`.

**2. MP4 lossless audio replacement** — fix loudness of a dubbed video without touching the picture:
```bash
sound-qc fix dubbed.mp4 --preset youtube                 # video kept (default for video inputs)
sound-qc fix dubbed.mp4 --preset youtube --audio-only    # export fixed audio only
```
The output keeps the source container and video codec/resolution; the result includes `video.video_stream_copied_identical`, `video.same_resolution` and `video.av_offset_diff_sec`.

**3. Silence trimming** — remove dead air from TTS / dubbing / podcast audio:
```bash
sound-qc fix narration.wav --preset podcast --trim-silence
sound-qc fix narration.wav --preset podcast --trim-silence --silence-threshold-db -45 --min-silence-sec 1.0
```
Keeps 0.15 s before the first sound, 0.25 s after the last sound, and shortens middle pauses longer than `min_silence_sec` to 0.35 s, with 15 ms fades at cuts. Returns `duration_before_sec`, `duration_after_sec`, `trimmed_sec` and the trimmed regions.

**A/V sync safety (`sound_qc_fix` / `sound_qc_batch`)**: trimming changes audio timing, so `trim_silence=true` on a video file while the video is kept is refused with `av_sync_conflict`. Use `preserve_video=false` (`--audio-only`) to get trimmed audio from a video. To cut silences from **video and audio together** (A/V stays in sync) use `deliver_video_master` / `sound-qc deliver`, where `trim_silence` is on by default and `min_silence_sec` defaults to 1.5 (`sound_qc_fix`: 0.8).

**4. Delivery master (v0.3)** — "이 강의 영상을 납품용으로 만들어줘. 자막도 같이 정리해줘":
```bash
sound-qc deliver lecture.mp4 --subtitle lecture.srt --preset vocal_lecture
sound-qc deliver lecture.mp4                       # uses embedded text subtitles if the video has them
sound-qc deliver lecture.mp4 --no-trim-silence      # keep timing; picture is stream-copied losslessly
```
Outputs in `<video folder>/sound_qc_output/` (never overwrites):
- `<name>_<preset>_delivery.mp4` — normalized AAC audio; long silences cut from video **and** audio together (video re-encoded with libx264, CRF 18, only when cuts happen); corrected subtitles soft-embedded as `mov_text`.
- `<name>_<preset>_delivery.srt` — corrected subtitle sidecar, retimed to the silence cuts.
- `<name>_<preset>_delivery_qc_report.json` and `.html` — QC report (성적서): before/after loudness, silence cuts, subtitle verdicts, checks, SHA-256 of source and delivery.

`verdict` is `PASS` (all checks OK), `WARN` (delivery written, review subtitle warnings, unreadable subtitle blocks or dropped cues) or `FAIL` (loudness or duration check failed). The CLI exits 1 on `FAIL` or error.

**5. Subtitles (v0.3, CLI always available)**
```bash
sound-qc subtitle audit lecture.srt --profile youtube     # exit 0 only on PASS
sound-qc subtitle fix lecture.srt --wrap --clamp-duration  # writes lecture.fixed.srt
sound-qc subtitle convert lecture.srt --to vtt
sound-qc subtitle diff-sync source_en.srt translated.srt
```

## CLI
```bash
sound-qc presets
sound-qc analyze input.wav --preset podcast
sound-qc fix input.wav --preset podcast --voice-cleanup
sound-qc fix input.wav --trim-silence
sound-qc fix dubbed.mp4 --preserve-video
sound-qc batch ./folder --mode fix_failed [--recursive] [--max-files 50]
sound-qc review-link input.wav --title "Episode 12"
sound-qc credits
sound-qc deliver lecture.mp4 --subtitle lecture.srt [--preset vocal_lecture] [--no-trim-silence]
sound-qc subtitle audit|inspect|fix|convert|diff-sync ...
sound-qc serve [--toolsets audio,subtitle]   # MCP server over stdio (same as sound-qc-mcp)
```
All commands print JSON. Exit code is 0 on success, 1 on a structured error (batch: gate failed).

## MCP tools
| Tool | What it does | Cost |
| :--- | :--- | :--- |
| `sound_qc_list_presets` | Returns specs for `youtube`, `podcast`, `vocal_lecture`, `broadcast`. | Free, local |
| `sound_qc_analyze` | Local QC report for one file: LUFS, True Peak, LRA, noise floor, clipping, silence, background type, score/grade, issues. | Free, local |
| `sound_qc_fix` | Non-destructive loudness fix for one file; optional `voice_cleanup`, `trim_silence`, `preserve_video`. Returns `output_path`, before/after metrics, `passed` and `passes_spec`. | Free, local |
| `sound_qc_batch` | Folder batch check/fix with pass/fail gate: `gate_passed`, `summary {total, passed, failed, fixed, errors}`, `items`. | Free, local |
| `sound_qc_create_review_link` | Uploads to the Sound QC web server at `SOUND_QC_API_URL` and returns a login-free review link + report URL (local fallback guidance if unreachable). | Free on a self-hosted server |
| `sound_qc_check_credits` | Reports free local mode vs cloud credit mode (`SOUND_QC_API_KEY`) and review server reachability. | Free |
| `deliver_video_master` (v0.3) | One video → delivery MP4 + corrected `.srt` sidecar + QC report JSON/HTML. Returns `verdict`, `checks` and output paths. | Free, local |
| `subtitle_inspect` / `subtitle_audit` / `subtitle_fix` / `subtitle_convert` / `subtitle_diff_sync` (v0.3, only with `--toolsets audio,subtitle`) | Subtitle metadata, QA gate (PASS/WARN/FAIL), auto-repair, SRT ↔ VTT ↔ ASS conversion, translation drift check. | Free, local |

Default toolset `audio` exposes 7 tools; with the subtitle toolset, 12. The subtitle CLI commands work regardless of toolsets.

### Result fields
- `sound_qc_analyze` → `passes_spec`: score >= 85 and no error-level issue.
- `sound_qc_fix` → `passed`: loudness and True Peak within the preset; `passes_spec`: full QC result (same rule as analyze).
- `sound_qc_batch` → `gate_passed` and per-item `passed_final` use the `passes_spec` rule.
- `deliver_video_master` → `verdict` (`PASS` / `WARN` / `FAIL`), `checks`, `delivery_video`, `subtitle_sidecar`, `qc_report_json`, `qc_report_html`.
- Every result includes `schema_version`; errors include `error` (code), `message`, `hint` and `next_step`.

## Environment variables
| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SOUND_QC_API_URL` | `http://127.0.0.1:8765` | Sound QC web server used for review links. |
| `SOUND_QC_API_KEY` | unset | Optional key for hosted cloud features (planned). Never printed by any tool. |
| `SOUND_QC_ALLOWED_DIRS` | unset (no restriction) | Optional allow-list of folders (separated by the OS path separator). Symlinks and `..` are resolved before checking. |
| `SOUND_QC_OUTPUT_DIR` | `<source folder>/sound_qc_output` | Default folder for fixed files. |
| `SOUND_QC_MAX_FILE_MB` | `2048` | Maximum input size. |
| `SOUND_QC_MAX_DURATION_SEC` | `7200` | Maximum media duration for `sound_qc_fix` (memory guard). |
| `SOUND_QC_BATCH_MAX_TOTAL_MB` | `20480` | Maximum total input size per batch run; beyond it the batch stops and `gate_passed` is false. |
| `FFMPEG`, `FFPROBE` | `ffmpeg`, `ffprobe` | Override FFmpeg binary paths. |
| `SOUND_QC_TOOLSETS` | `audio` | MCP toolsets to expose: `audio`, `audio,subtitle` or `all`. `--toolsets` overrides it. |
| `SUBSYNC_GATE_ALLOWED_DIRS` | unset | Legacy subtitle allow-list, used only when `SOUND_QC_ALLOWED_DIRS` is not defined. |
| `SUBSYNC_GATE_MAX_FILE_BYTES` | `10485760` | Maximum subtitle file size. |

## Safety limits (batch)
- Only regular files are processed; symbolic links (and Windows junctions) inside the folder are skipped and counted in `skipped.symlinks`. A `dir_path` that is itself a symlink is refused.
- `sound_qc_output` folders and earlier `*_qc_fixed*` outputs are skipped, so re-running a batch does not re-process results.
- Recursive scans stop at depth 8 and 20,000 directory entries; if that happens the result is marked `truncated` and `gate_passed` is false.
- Fixed files are written to `output_dir` (default `<folder>/sound_qc_output`), mirroring subfolders in recursive mode, and never overwrite existing files.

## Free local vs hosted cloud
*Cloud plans are **planned** and not on sale.*

| Capability | Free local OSS (now) | Hosted cloud (`SOUND_QC_API_KEY`, planned) |
| :--- | :--- | :--- |
| Analyze / fix / batch / trim / voice cleanup / CLI | Unlimited, offline | High-speed parallel batch processing |
| Client review link | Self-hosted Sound QC web server | Permanent hosted review links, branded PDF reports |
| Team | Single user | Team sharing, shared presets |
| Price | $0 (MIT) | Planned: Free $0 (+100 starter credits), Starter $15/mo, Pro $49/mo, Team $149/mo, pay-as-you-go $20 = 1,800 credits |

## Requirements
- Python 3.10+
- FFmpeg 5.1 or newer (`ffmpeg` and `ffprobe`) on `PATH` (uses `-fps_mode`)

## Development
```bash
uv pip install -e ".[dev]"
pytest -q tests/
```

## License
MIT — see [LICENSE](LICENSE).

---

## 한국어 요약
**Sound QC MCP**는 **AI 영상·더빙·팟캐스트 파이프라인용 무료 오디오 검수·보정 MCP**입니다. 납품 직전 마지막 게이트로서 폴더 단위 배치 검수·보정(pass/fail JSON 게이트), 영상(mp4·mov·mkv)의 화질 손실 없는 오디오 트랙 교체(비디오 스트림 복사), 앞뒤·중간 과도한 무음 정리, 음량(LUFS·True Peak) 보정, 보이스 클린업을 제공합니다(FFmpeg 필요, MIT).

- 로컬 분석·보정·배치·무음 정리·보이스 클린업·CLI는 **무료·오프라인·무제한**이며 API 키가 필요 없습니다.
- 원본 파일은 절대 덮어쓰지 않고 새 파일로 결과를 저장합니다.
- `sound_qc_fix`/`sound_qc_batch`에서 영상 파일의 영상을 유지한 채 무음을 자르면 A/V 싱크가 깨지므로 `av_sync_conflict`로 거부합니다. 무음을 정리하려면 `preserve_video=false`로 오디오만 내보내세요.
- 클라이언트 리뷰 링크는 직접 운영하는 Sound QC 웹 서버(`SOUND_QC_API_URL`)로 만들 수 있습니다.
- 고속 배치·영구 리뷰 링크·PDF 리포트·팀 공유 같은 호스팅 클라우드 플랜은 **계획 단계이며 아직 판매하지 않습니다**.
- **v0.3**: `deliver_video_master` 한 번으로 영상 1개를 납품용 MP4(음량 정규화, 영상·음성 동시 무음 컷, 보정·재타이밍 자막 내장)와 QC 성적서(JSON·HTML)로 만듭니다. subsync-gate의 자막 검사·보정·변환 기능은 선택 툴셋(`--toolsets audio,subtitle`)으로 들어 있습니다.
- 현재 PyPI·레지스트리에 배포되지 않은 출시 전 상태입니다.
