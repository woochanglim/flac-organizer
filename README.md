# flac-organizer

오프라인 FLAC 라이브러리의 **Vorbis Comment 태그 정규화**, **온라인 메타데이터 자동 보완(MusicBrainz / Discogs)**, **폴더·파일명 포맷 통일**, **Track & Album ReplayGain 자동 적용**을 한 번에 처리하는 Linux / Synology NAS(Docker)용 CLI 도구입니다.

## 주요 기능

### 1. Synology NAS 시스템 폴더 자동 제외
- `#recycle`, `@eaDir`, `#snapshot`, `@tmp`, `@SynoResource`, `.Trash-*` 폴더를 스캔 및 빈 폴더 정리 대상에서 **자동 제외**합니다.
- 제외된 폴더 목록은 로그와 JSON 리포트(`ignored_dirs`)에 모두 기록됩니다.

### 2. 폴더 및 파일명 포맷 통일 (멀티 포맷 지원 & 음질/코덱 자동 표기)
- **싱글 디스크**: `Artist / [YYYY.mm.dd] Album [음질/코덱] / 01. Title.<ext>`
- **멀티 디스크**:
  - **파일명에 `%disc%%track%. %title%` (`101. Title`, `201. Title`)이 적용되는 개별 트랙**: 하위 폴더 없이 앨범 폴더 안에 통합 (`Artist / [YYYY.mm.dd] Album [음질/코덱] / 101. Title.<ext>`)
  - **파일명에 디스크 정보가 없는 경우** (`--no-disc-prefix`, `DISCNUMBER` 태그 누락된 `CD1`/`CD2` 파일, 또는 멀티 디스크 SACD `.iso`): 앨범 폴더 하위에 `DISC1`, `DISC2`, ... 폴더로 정리 (`Artist / [YYYY.mm.dd] Album [음질/코덱] / DISC1 / 01. Title.<ext>`)
  - **음질 표기는 항상 상위 앨범 폴더명에만 적용**되며 `DISC1`/`DISC2` 하위 폴더에는 붙이지 않습니다.
- **포맷별 앨범 폴더 끝 자동 표기** (`--no-quality-suffix`로 비활성화 가능):
  - **FLAC** (`.flac`): `[16Bit-44.1kHz]`, `[24Bit-96kHz]`, `[24Bit-192kHz]`
  - **ALAC** (`.m4a` ALAC): `[16Bit-44.1kHz] [ALAC]`, `[24Bit-96kHz] [ALAC]`
  - **MP3** (`.mp3`): `[320K]`, `[192K]` (비트레이트만 표기)
  - **AAC** (`.m4a` AAC, `.aac`): `[256K] [AAC]`, `[320K] [AAC]`
  - **OGG** (`.ogg`, `.oga`): `[320K] [OGG]`, `[192K] [OGG]`
  - **DSD** (`.dsf`, `.dff`, SACD `.iso`): `[DSD64]`, `[DSD128]`, `[DSD256]` (일반 데이터 `.iso`는 `SACDMTOC` 시그니처 검사로 자동 제외)
  - **같은 앨범 내 코덱·음질 혼재 시**: 가장 많은 비율을 차지하는 코덱·음질로 표기하고 맨 끝에 `(v)` 추가 (예: `[24Bit-96kHz] (v)`, `[16Bit-44.1kHz] [ALAC] (v)`)
- **한 폴더 통합 보장 & 다중 아티스트(`Various Artist`)**:
  - 하나의 원본 폴더 안에 있는 파일들은 트랙별 `ALBUMARTIST`/`ARTIST`/`ALBUM`/`DATE` 태그가 다르더라도 **절대 여러 폴더로 쪼개지지 않고 하나의 폴더로 유지**됩니다.
  - 한 폴더 안에 아티스트가 여러 명인 경우 상위 아티스트 폴더를 **`Various Artist`** 로 통합(`Various Artist / [YYYY.mm.dd] Album [음질/코덱] / ...`)하고, 트랙별 개별 `ARTIST` 태그는 그대로 보존합니다.
- **날짜 부분 표기**: `YYYY-MM-DD` → `[YYYY.MM.DD] Album`, `YYYY-MM` → `[YYYY.MM] Album`, `YYYY` → `[YYYY] Album`, 없음 → `Album`.
- **동반 파일(Sidecar)**: `.lrc`/`.srt`/`.vtt` 가사는 바뀐 파일명에 맞춰 리네임, 커버 이미지/`.cue`/`.log`는 앨범 폴더로 동반 복사·이동.

### 3. 누락·깨진·읽기 불가 태그 온라인 자동 복구 (iTunes → Discogs → MusicBrainz) & 일본어·일본 아티스트 규칙
- 아래 3가지 경우 모두 **깨진 태그를 무시하고 폴더명과 파일명에서 앨범·곡명 힌트를 추출**해 **iTunes (Apple Music JP/KR) → Discogs → MusicBrainz** 순서로 자동 조회하여 정상 UTF-8 태그로 복구합니다:
  1. **태그 정보가 누락된 경우** (`ARTIST`/`ALBUMARTIST`, `ALBUM`, `TITLE`, `TRACKNUMBER` 누락)
  2. **태그 인코딩이 깨진 경우(모지바케)** (EUC-KR/CP949·Shift-JIS/CP932·UTF-8 오디코딩 `¾ÆÀÌÀ¯`/`¶óÀÏ¶ô`/`繧ｫ繝`, `???`, ``, 제어문자 등 자동 감지 — 유럽어 악센트 `Beyoncé`/`Björk`/`Sigur Rós` 등은 오탐 없이 보존)
  3. **태그 블록이 손상되어 읽을 수 없는 경우** (손상된 FLAC Vorbis Comment / MP3 ID3 헤더 등 — 오디오 스트림 헤더에서 음질 정보를 직접 복구하고, 온라인 조회 성공 시 손상된 태그 블록을 자동 복구한 뒤 정상 태그 기록)
- 폴더명이 일반적(`Downloads`, `New Folder`, `FLAC` 등)이거나 앨범명 검색이 실패해도 **파일명의 곡명(`01. 곡명`, `아티스트 - 곡명`, `01_곡명` 등)**을 기반으로 iTunes·Discogs·MusicBrainz에서 앨범과 곡명을 역탐색합니다.
  - **`--force-lookup` (또는 `config.toml`의 `lookup.force_update = true`)**: 기존 태그가 이미 있는 파일도 iTunes → Discogs → MusicBrainz로 강제 재조회해 최신 원문 태그·발매일·장르로 일괄 갱신합니다. (조회 실패 시 기존 태그를 유지하고 가사·커버 아트도 보존합니다.)
  - **항상 원어 최우선**: 기존 태그가 원어(일본어·한국어 등 비라틴 문자)인데 iTunes·Discogs·MusicBrainz에서 원어 태그를 찾지 못하고 영문/로마자 결과만 나온 경우, **기존 원어 태그를 절대 영문으로 덮어쓰지 않고 유지**하며 그 원어 태그에 맞춰 파일명을 정리합니다.
  - **iTunes (JP/KR)** 및 **MusicBrainz**는 별도 API 키 없이 무료로 동작하며, **Discogs**는 `DISCOGS_TOKEN` 환경변수 또는 `config.toml`의 `lookup.discogs_token`을 설정하면 활성화됩니다.
  - **일본어 원문 끝까지 검증**: 앞선 소스(iTunes/Discogs)에서 영문/로마자 결과만 나온 경우 바로 확정하지 않고 **마지막 MusicBrainz까지 모두 확인**해 일본어 원문 릴리스가 있으면 원문으로 업그레이드하고, 없으면 최우선 소스(iTunes → Discogs → MusicBrainz 순)의 결과를 최종 반영합니다. (한국어 한글 앨범은 iTunes KR에서 즉시 매칭됩니다.)
- **일본인 아티스트 표기 규칙**:
  - `ALBUMARTIST` = **한자 / 일본어 원문** (예: `米津玄師`, `宇多田ヒカル`, `椎名林檎`)
  - `ARTIST` = **영문 표기** (예: `Kenshi Yonezu`, `Hikaru Utada`, `Sheena Ringo` — MusicBrainz 별칭 우선, 미등록 아티스트는 Apple Music US 스토어 `artistId`로 자동 보완)
  - 한국 아티스트(한글/`KR`)나 비일본 아티스트에는 적용되지 않습니다.
- **조회 실패 시 ReplayGain만 반영**: 파일명·폴더명으로도 태그를 찾지 못하면 파일명과 태그는 건드리지 않고 **ReplayGain만 반영**합니다.
  - `move` 모드: 원본 위치에서 제자리 ReplayGain 적용
  - `copy` 모드(입력 폴더가 `:ro`인 경우): `output/_untagged/<상대경로>`로 원본 그대로 복사 후 ReplayGain만 적용

### 4. 태그(Vorbis Comment) 일관화 & ReplayGain (Track & Album)
- 한글 자소 분리(NFD → NFC) 통일, 공백·빈 태그 정리, `TRACKNUMBER`/`TRACKTOTAL`·`DISCNUMBER`/`DISCTOTAL` 분리, `DATE` 표준화, 다중 아티스트 폴더 `Various Artist` 통합, 임베디드 커버 아트 보존.
- **`rsgain`** (EBU R128 / ReplayGain 2.0, `-18.0 LUFS`, True Peak, `-c p`) 기본 사용, 미설치 시 **`metaflac`** 자동 폴백. 멀티 디스크 포함 앨범 폴더 전체 단위로 Track/Album Gain 일관 계산.

### 5. 스텝별 실시간 진행률(%) & 상세 로그 / JSON 리포트
- 실행 중 6단계(`[Step 1/6]` ~ `[Step 6/6]`)별로 **동일 스텝 내에서는 한 줄을 실시간 갱신**하고, 스텝이 완료될 때만 줄바꿈하여 깔끔하게 표시합니다 (`--plain-progress`로 줄별 출력, `--no-progress`로 비활성화 가능):
  - `Step 1/6` 오디오 스캔 & 메타데이터 읽기 → `Step 2/6` 온라인 태그 조회 → `Step 3/6` 태그 정규화 & 아티스트 규칙 → `Step 4/6` **태그 기록·검증 후 파일명/폴더 정리** → `Step 5/6` 동반 파일(Sidecar) 정리 → `Step 6/6` ReplayGain 계산
- 파일명 변경/이동은 항상 **태그 기록 및 재읽기 검증이 성공한 뒤**에만 확정되므로, 태그 쓰기 실패 시 파일명이 바뀌거나 깨진 복사본이 남지 않습니다.
- `--log-file`과 `--report`에 각 파일이 **어느 단계까지 반영되었는지** 명확히 기록합니다:
  - `action_level`: `full` (태그+경로+ReplayGain 전체 반영) / `replaygain_only` (태그 미발견 → ReplayGain만 반영) / `tag_and_path_only` / `unchanged` / `error`
  - `tag_source`: `existing` / `itunes` / `discogs` / `musicbrainz` / `not_found`
  - `jp_artist_status`: `applied` / `already_compliant` / `unresolved` / `not_applicable`
  - `replaygain_status`: `applied` / `skipped` / `would_apply` / `unsupported` / `error`

---

## Synology NAS (Container Manager) 실행 예시

1. Container Manager 설치 후 `/volume1/docker/flac-organizer`에 이 저장소를 배치합니다.
2. `docker-compose.yml`에서 `user`(본인 `UID:GID`, 보통 `1026:100`)와 볼륨 경로를 수정합니다.
3. Container Manager → **프로젝트** → **생성** → `/docker/flac-organizer` 선택 후 실행해 `--dry-run` 로그와 `/music/library/flac_organizer.log`를 확인합니다.
4. 이상 없으면 `docker-compose.yml`에서 `"--dry-run"` 줄을 제거하고 다시 시작합니다.

### CLI 직접 실행 예시 (Linux / SSH)
```bash
# 미리보기 + 상세 로그 + JSON 리포트
flac-organize -i /volume1/music/inbox -o /volume1/music/library \
  --mode copy --dry-run -v \
  --log-file /volume1/music/library/flac_organizer.log \
  --report /volume1/music/library/organize_report.json

# 실제 실행 (오프라인 전용 모드 필요 시 --no-online-lookup 추가)
flac-organize -i /volume1/music/inbox -o /volume1/music/library \
  --mode copy -v \
  --log-file /volume1/music/library/flac_organizer.log \
  --report /volume1/music/library/organize_report.json
```

## 테스트 실행
```bash
pytest -v
```
