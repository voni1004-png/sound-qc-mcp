---
name: sound-qc
description: Free, local audio QC and fixing gate for AI video, dubbing, TTS and podcast pipelines. Analyze and fix loudness (LUFS, True Peak), clipping and noise; batch-check or batch-fix a whole folder with a pass/fail gate; fix the audio of mp4/mov/mkv videos without re-encoding the picture; trim long silences and dead air; optionally create client timecode review links. Use when the user mentions loudness, LUFS, True Peak, too quiet, too loud, clipping, normalize, podcast loudness, voice cleanup, audio QC, fix audio, EBU R128, batch, folder, all clips, dubbed videos, dead air, silence, trim silence, delivery gate, delivery master, subtitles, subtitle QA, 납품본, 납품용 영상, 자막, 자막 검사, 자막 보정, 유튜브 음량, 오디오 검수, 음량, 소리가 작아, 클리핑, 노이즈 제거, 음성 정리, 폴더, 일괄, 배치, 더빙 영상, 무음 정리, 공백, or 납품 전 검수.
license: MIT
compatibility: Requires ffmpeg/ffprobe on PATH and the Sound QC MCP server (stdio) or the sound-qc CLI. SOUND_QC_API_URL is optional and only used for review links; SOUND_QC_API_KEY and SOUND_QC_ALLOWED_DIRS and SOUND_QC_TOOLSETS are optional.
---

## Install / run

- MCP server (stdio), instant from GitHub: `uvx --from git+https://github.com/voni1004-png/sound-qc-mcp.git sound-qc-mcp`
- CLI: `uvx --from git+https://github.com/voni1004-png/sound-qc-mcp.git sound-qc --help`
- After PyPI release: `uvx sound-qc-mcp`

# Sound QC Workflow (v0.3.0)

## Trigger conditions
Activate this skill when the user asks to inspect, fix, normalize, clean up, batch-check, or review the sound of audio or video files, including AI-generated dubbing, TTS narration, podcasts and lectures:
- **English**: delivery master, subtitles, subtitle QA, loudness, LUFS, True Peak, too quiet, too loud, clipping, normalize, podcast loudness, broadcast EBU R128, voice cleanup, background noise, audio QC, review link, batch, folder of clips, all files, dubbed mp4, dead air, long silence, trim silence, delivery gate
- **Korean**: 납품본, 납품용 영상, 자막, 자막 검사, 자막 보정, 음량, 소리가 작아, 소리가 커, 클리핑, 정규화, 팟캐스트 음량, 납품 전 검수, 음성 정리, 노이즈, 리뷰 링크, 폴더 전체, 일괄, 배치, 더빙 영상, 무음, 공백 정리, 앞뒤 무음

## Tools
| Tool | Use |
| --- | --- |
| `sound_qc_list_presets` | Show preset specs when the platform is unknown. |
| `sound_qc_analyze` | Diagnose ONE local file (read-only). |
| `sound_qc_fix` | Write a corrected copy of ONE file (`voice_cleanup`, `trim_silence`, `preserve_video` optional). |
| `sound_qc_batch` | Check or fix ALL media files in a FOLDER; returns `gate_passed`, `summary`, `items`. |
| `sound_qc_create_review_link` | Upload the **original** file to a Sound QC web server for a client review link (only on request). |
| `sound_qc_check_credits` | Report local vs cloud mode / review server status. |
| `deliver_video_master` | ONE video → delivery MP4 (normalized audio, silence cut from video+audio together, corrected subtitles retimed and soft-embedded) + `.srt` sidecar + QC report JSON/HTML (성적서). |
| `subtitle_inspect` / `subtitle_audit` / `subtitle_fix` / `subtitle_convert` / `subtitle_diff_sync` | Optional subtitle toolset (only when the server runs with `--toolsets audio,subtitle` or `SOUND_QC_TOOLSETS=audio,subtitle`). The CLI `sound-qc subtitle ...` always works. |

Default server: 7 tools. With the subtitle toolset: 12 tools.

Notes: for files with several audio tracks set `audio_track` (zero-based). Video inputs keep their picture by default (lossless stream copy); only the selected audio track is replaced.

If MCP tools are unavailable, use the CLI, which returns the same JSON:
`sound-qc analyze <file>`, `sound-qc fix <file> --trim-silence`, `sound-qc fix <video.mp4> --audio-only`, `sound-qc batch <folder> --mode fix_failed`, `sound-qc deliver <video> --subtitle <srt>`, `sound-qc subtitle audit <srt>`.

## Tool selection rules
- **One file vs folder**: one file → `sound_qc_analyze` / `sound_qc_fix`. A folder, "all files", "every clip", or several files → `sound_qc_batch(dir_path, mode=...)`.
- **Batch mode**: `mode="analyze"` for a read-only audit or to list failing files; `mode="fix_failed"` to fix only files below spec (default choice for "fix the bad ones" / delivery gate); `mode="fix_all"` when the user wants every file normalized or made consistent.
- **Batch gate**: report `gate_passed`. It is true only when every checked file meets the preset after processing, nothing errored, and nothing was left unchecked (`truncated`). Batch exit code (CLI) is 0 only if the gate passed.
- **Video**: keep `preserve_video` omitted/true to return a new video with the picture untouched and fixed audio. Set `preserve_video=false` only if the user wants audio only.
- **Silence trimming**: set `trim_silence=true` when the user mentions dead air, long silence, long pauses, leading/trailing silence, TTS/dubbing gaps. Defaults: `silence_threshold_db=-40`, `min_silence_sec=0.8`.
- **A/V sync rule (`sound_qc_fix` / `sound_qc_batch` only)**: never combine `trim_silence=true` with keeping video. If the user wants silence trimmed from a video, set `preserve_video=false` (audio-only output). Otherwise the tool returns `av_sync_conflict`.
- **Subfolders**: pass `recursive=true` when the user asks to include subfolders; if `truncated=true`, warn that some files were not checked and `gate_passed` is false.
- **Mixed folders**: `sound_qc_batch` processes every supported audio/video file in the folder, even if the user names only one type; mention other file types in the report.
- **Delivery master**: when the user wants a finished, deliverable video ("납품용으로", "납품본", "delivery master", "normalize and fix subtitles"), call `deliver_video_master(video_path, subtitle_path?)` instead of chaining fix + subtitle tools. `trim_silence` defaults to true there and cuts picture and sound together, so A/V stays in sync (unlike `sound_qc_fix`). Report `verdict` (PASS/WARN/FAIL), the delivery MP4, sidecar and QC report paths.
- **Subtitles**: if subtitle tools are not listed, the server runs the default toolset; use the CLI `sound-qc subtitle audit|fix|convert` or ask the user to enable `--toolsets audio,subtitle`. Do not invent tool names.
- **Voice cleanup**: `voice_cleanup=true` for speech (podcast, lecture, voice-over, dubbing) with noise or muffling; keep false for music unless asked.

## Recommended call order
1. **Preset**: if the user did not name a platform, use the default `youtube` and state the applied preset in the report; ask or call `sound_qc_list_presets` only if the platform is ambiguous (e.g. broadcast vs podcast).
2. **Diagnose**: one file → `sound_qc_analyze(file_path, preset)`; folder → `sound_qc_batch(dir_path, preset, mode="analyze")`.
3. **Fix if needed**: `sound_qc_fix(...)` or `sound_qc_batch(..., mode="fix_failed")`.
4. **Verify**: fix results already include after-metrics; for a batch, check `gate_passed` and `items[*].passed_final`.
5. **Share (optional)**: only if the user wants a client/team review link, call `sound_qc_create_review_link` with the **original** source file.

## Example prompts → calls
| User says | Call |
| --- | --- |
| "이 폴더의 AI 더빙 mp4들 음량 다 맞추고 기준 미달만 보고해줘" | `sound_qc_batch(dir_path=<folder>, preset="youtube", mode="fix_all")`, then report items whose `passed_final` is false |
| "폴더 안 파일들 중에 기준 미달인 것만 고쳐줘" | `sound_qc_batch(dir_path=<folder>, mode="fix_failed")` |
| "이 더빙 mp4 소리만 키워줘, 화질은 그대로" | `sound_qc_fix(file_path=<mp4>)` (video kept by default) |
| "TTS 앞뒤 긴 무음이랑 중간 공백 정리하고 팟캐스트 음량으로 맞춰줘" | `sound_qc_fix(file_path=<audio>, preset="podcast", trim_silence=true)` |
| "하위 폴더까지 전부 검사해줘" | `sound_qc_batch(dir_path=<folder>, mode="analyze", recursive=true)` |
| "이 강의 영상 납품용으로 만들어줘, 자막도 정리해서" | `deliver_video_master(video_path=<mp4>, subtitle_path=<srt>, preset="vocal_lecture")` |
| "이 자막 파일 검사하고 겹치는 부분 고쳐줘" | `subtitle_audit(path=<srt>)` → `subtitle_fix(path=<srt>, operations={"resolve_overlaps": "clamp_prev"})` (subtitle toolset) or CLI |
| "이 영상에서 무음 잘라낸 오디오만 뽑아줘" | `sound_qc_fix(file_path=<video>, preserve_video=false, trim_silence=true)` |

## Report format for the user
- **Preset & result**: `<preset>` | Score `<before> -> <after>/100` | `PASS`/`FAIL`
- **Metrics (before -> after)**: LUFS, True Peak (dBTP), LRA, noise floor, clipping
- **Silence trim**: `duration_before_sec -> duration_after_sec` (`trimmed_sec` removed)
- **Video**: output video path, codec/resolution unchanged, `video_stream_copied_identical`
- **Batch**: `gate_passed`, summary counts, list of failing files and output paths
- **Output file**: `<output_path>` (original preserved)
- **Delivery master**: `verdict` | `delivery_video` | `subtitle_sidecar` | `qc_report_html` | silence trimmed seconds | subtitle verdict before → after

## Precautions
- **Original preservation**: fix and batch never overwrite sources; always tell the user the new `output_path`.
- **Paths**: pass absolute local paths. URLs are not supported. Batch skips symlinks inside the folder.
- **Limits**: batch processes at most `max_files` files (default 50, max 200); if more exist the result is `truncated` and `gate_passed=false`.
- **Dependency**: if a tool returns `ffmpeg_missing`, ask the user to install FFmpeg.
- **Tokens & privacy**: keep `include_waveform=false` unless needed. Local tools are offline; only `sound_qc_create_review_link` uploads the file.
- **Review links are login-free URLs**: confirm with the user before uploading confidential or unreleased files.
- `path_not_allowed`: outside `SOUND_QC_ALLOWED_DIRS`; ask the user to move it or extend the allowed folders. Do not try to bypass it.
- **Errors**: failures return `{"ok": false, "schema_version": "1.0", "error": ..., "message": ..., "hint": ..., "next_step": ...}`. Follow the hint instead of retrying blindly.
