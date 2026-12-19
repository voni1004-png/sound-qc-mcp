# Sound QC MCP — 홍보·유통·지속 관리 플레이북

> **승인 원칙**: GitHub 저장소 생성·공개, PyPI 배포, MCP 레지스트리 등재, 외부 PR·커뮤니티·SNS 게시, 메시지 발송은 **모두 대표님 최종 승인 후** 실행한다. 그 전까지는 이 저장소를 로컬에서 준비하고 관리한다.

## 0. 포지셔닝
- 한 줄: **"AI 영상·더빙·팟캐스트 파이프라인용 무료 오디오 검수·보정 MCP"** (폴더 배치 게이트, 영상 무손실 오디오 교체, 무음 정리).
- 핵심 차별점: API 키 없이 즉시 동작(로컬·오프라인), 원본 보존, 구조화된 JSON과 자가복구형 오류, 한국어·영어 트리거.
- 수익: 로컬 코어는 MIT 무료로 채택을 극대화하고, 호스팅 클라우드(고속 배치·영구 리뷰 링크·PDF 리포트·팀 공유)를 `SOUND_QC_API_KEY` 크레딧으로 과금(계획 단계).

## 1. GitHub 저장소 준비 (승인 후)
- 저장소명: `sound-qc-mcp`, 설명: "Free MCP server & Agent Skill: final audio QC and fixing gate for AI video, dubbing and podcast pipelines".
- Topics: `mcp`, `mcp-server`, `model-context-protocol`, `agent-skills`, `claude-skills`, `audio-qc`, `loudness`, `lufs`, `ebu-r128`, `ffmpeg`, `podcast-tools`, `cli`, `python`, `video-editing`, `dubbing`, `batch-processing`.
- 공개 전 체크: 민감정보 스캔 0건, LICENSE(MIT), README 상단 `<!-- mcp-name: ... -->`, GitHub 계정명 `voni1004-png` 반영 완료(자리표시자 잔여 0건 확인).
- 릴리스: `v0.2.0` 태그와 변경 로그, 30초 Before/After 데모 GIF.

## 2. 레지스트리 등록 순서 (승인 후)
1. **PyPI**: README의 `mcp-name` 주석 확인 → 빌드(`python -m build`) → 업로드. 이름 `sound-qc-mcp` 사용 가능 여부 사전 확인.
2. **공식 MCP Registry**: `server.json`의 `version`을 PyPI 버전과 일치시키고 계정명 `voni1004-png` 반영 확인 → `mcp-publisher login github` → `mcp-publisher validate` → `mcp-publisher publish`.
3. **Glama**: 저장소 제출 후 소유권 Claim, 자동 품질·보안 스캔 결과 확인.
4. **Smithery**: `smithery.yaml` 추가 후 게시, 공식 Registry 색인 확인.
5. **PulseMCP**: 공식 Registry 동기화 여부 확인.
6. **awesome-mcp-servers**: Audio/Multimedia 섹션에 한 줄 추가 PR.
7. **Agent Skills 목록**: `skills/sound-qc/SKILL.md`를 스킬 디렉터리·awesome-agent-skills 목록에 제출.

## 3. AI가 선택하게 만드는 운영
- 툴 설명과 SKILL.md는 "무엇을 + 언제 + 다음 단계"를 담고, 대표 프롬프트 15개(영문·한국어)로 툴 선택률과 파라미터 오류율을 측정한다.
  - 예: "이 폴더의 AI 더빙 mp4들 음량 다 맞추고 기준 미달만 보고해줘", "TTS 앞뒤 무음 정리해줘", "이 팟캐스트 소리가 작아, 납품 전에 검수하고 고쳐줘", "Check if this video's audio clips and normalize it for YouTube", "클라이언트에게 보낼 리뷰 링크 만들어줘".
- 오류 응답은 항상 `error` 코드 + `hint`를 유지한다.
- `llms.txt`를 저장소 루트와 (배포 시) 문서 사이트 루트에 둔다.

## 4. 데모·쇼케이스
- 30초 데모: 에이전트에게 한 줄 요청 → 분석 → 보정 → 재검증 → 리뷰 링크.
- Cursor·Claude Desktop·Antigravity에서 연결 화면 GIF.
- CI 납품 게이트 예제: GitHub Actions에서 `sound-qc batch <folder> --mode analyze`의 `gate_passed`가 false면 실패 처리(종료 코드 1).
- 공개 라이선스 실음원(예: LibriVox, Wikimedia Commons)으로 Before/After 표.

## 5. 지속 관리 루틴 (AI 에이전트 담당)
| 주기 | 작업 |
| --- | --- |
| 매주 | GitHub 이슈·PR 분류, 설치(`uvx`/`pip`) 회귀 확인, `tests/test_mcp_e2e.py` 실행, MCP SDK·FFmpeg 변경 확인 |
| 매월 | 대표 프롬프트 Eval로 툴 설명·SKILL.md 트리거 개선, 레지스트리 스캔 상태 점검, 의존성 보안 업데이트, 릴리스 노트 |
| 분기 | 클라우드 수요(대기자·요청 기능) 집계, 가격·크레딧 정책 재검토, 새 프리셋(OTT·스트리밍) 검토 |

## 6. 성공 지표
- PyPI 월 다운로드, GitHub Stars·클론 수.
- 공식 Registry·Glama·Smithery·PulseMCP 등재 및 스캔 통과.
- 에이전트 워크플로 완주율(analyze → fix → 재검증), 툴 선택 정확도.
- 클라우드 대기자 수와 유료 전환(클라우드 출시 후).
