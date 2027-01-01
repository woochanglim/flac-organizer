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

### 3. 온라인 태그 자동 조회·복구 (iTunes → Discogs → MusicBrainz) & 일본어·일본 아티스트 규칙
- **폴더 전체·곡 수 우선 앨범 매칭 (곡 단위 파편화 방지)**:
  - 각 사이트(iTunes → Discogs → MusicBrainz)에서 곡 단위로 검색해 남은 곡만 다음 사이트로 넘기지 않고, **폴더 전체(전체 N곡)를 하나의 앨범 단위로** 조회합니다.
  - 각 사이트의 후보 앨범 중 **폴더의 전체 곡 수(N)와 가장 가까운 곡 수를 가진 앨범을 최우선 순위로 정렬**한 뒤, 파일명·폴더명에서 추출한 앨범명과 곡 제목으로 상위 후보 앨범들을 비교해 가장 일관된 전체 앨범 정보와 매칭합니다 (예: 12곡 폴더가 1곡짜리 싱글이나 30곡짜리 베스트 앨범에 잘못 매칭되는 현상 방지).
  - 앞선 사이트에서 일부 곡만 매칭되었거나 곡 수 차이가 큰 앨범·비원문 결과만 나온 경우, 남은 곡만 넘기지 않고 **폴더 전체를 다음 사이트에서 다시 앨범 단위로 조회**해 가장 완성도 높고 곡 수가 가까운 단일 앨범을 폴더 전체에 일관 적용합니다.
- 기본 동작 순서 (`--missing-only`로 누락/깨짐 전용 전환, `--no-online-lookup`으로 비활성화 가능):
  1. **태그가 정상인 경우**: 기존 TAG 정보를 바탕으로 **iTunes (Apple Music JP/KR) → Discogs → MusicBrainz**를 자동 조회해 최신 원문 TAG·발매일·장르 및 파일명에 반영합니다. (기존 태그가 원어인데 온라인에 영문만 있거나 조회 실패 시 기존 정상 태그를 유지합니다.)
  2. **태그가 누락되었거나, 인코딩이 깨진 경우(모지바케), 또는 태그를 읽을 수 없는 경우**: 깨진 태그는 무시하고 **폴더명과 파일명을 기반으로** iTunes → Discogs → MusicBrainz를 조회해 정상 UTF-8 태그로 복구한 뒤 파일명에 반영합니다.
     - EUC-KR/CP949·Shift-JIS/CP932·UTF-8 오디코딩(`¾ÆÀÌÀ¯`/`¶óÀÏ¶ô`/`繧ｫ繝`), `???`, ``, 제어문자, 손상된 FLAC `VORBIS_COMMENT`/MP3 `ID3` 헤더 자동 감지 및 복구 (유럽어 악센트 `Beyoncé`/`Björk`/`Sigur Rós` 오탐 방지).
  3. **파일명 문자열 자동 분할 검색**: `아티스트 - 앨범명 - 01 - 곡제목`, `아이유_LILAC_01_라일락`, `[2020.08.05] 아티스트 - 앨범 - 01. 곡명`, `[아티스트] 01. 곡명`, `01.곡명-아티스트`, 역순 `01. 곡명 - 아티스트` 등 아티스트·앨범명·트랙 번호·곡 제목이 섞인 파일명을 자동으로 쪼개고 폴더 내 반복 패턴 분석 및 다중 가설 검색으로 3개 사이트에서 전체 곡 수가 가장 가까운 앨범을 찾아냅니다.
  4. **조회 실패 시 원본 유지**: 위 방법으로도 일치하는 정보를 찾지 못한 경우 파일명과 TAG를 변경하지 않고 유지하며 **ReplayGain만 반영**합니다 (`move` 모드: 제자리 적용, `copy` 모드: `output/_untagged/<상대경로>`에 원본 그대로 복사 후 ReplayGain만 적용).
- **폴더명(날짜·가수·앨범명) 최우선 검색 & 한글 폴더 정보 TAG 자동 반영**:
  - 폴더명에 구조화된 날짜·가수·앨범명(`[YYYY.MM.DD] 가수 - 앨범`, `가수 - [YYYY.MM.DD] 앨범`, `가수/[YYYY.MM.DD] 앨범`, `가요/가수 - 앨범` 등)이 있거나 기존 태그가 영문인데 폴더명/파일명이 한글인 경우 **폴더명의 날짜·가수·앨범명과 파일명의 한글 곡명으로 최우선 검색**합니다.
  - 온라인에서 한글 릴리스를 찾지 못했거나 영문 결과만 나온 경우에도, **원본 폴더명/파일명이 한글이고 기존 TAG가 영문(로마자)이라면 폴더명의 한글 가수명·앨범명·정확한 날짜와 파일명의 한글 곡명을 TAG에 자동 반영**합니다 (`Various Artist` 다중 아티스트 폴더·기존 한글 태그·일본어 태그는 안전하게 보존).
  - 온라인 후보 앨범은 **발매 연도(±1년 이내), 가수명, 앨범명, 트랙 제목**이 모두 일치하는지 엄격히 검증하며, 다른 시기의 앨범이나 동명 앨범의 다른 가수(특히 한국 음반에 대한 일본어 가나·순수 한자 가수명 포함)는 즉시 거부하고 **기존 정상 TAG를 안전하게 유지**합니다.
- **한국 음반 한글 원문 보호 (일본어·영문 오덮어쓰기 차단)**:
  - 한글 힌트가 있는 폴더는 **iTunes `KR` 스토어만 조회**하고 일본(`JP`) 스토어를 절대 조회하지 않으며, 영문 폴더명의 K-Pop 음반도 iTunes `JP` 가타카나 로컬라이즈 대신 `KR` 릴리스를 우선 선택합니다.
  - Apple iTunes Search API 특성상 `country=KR`에서 영문 아티스트·앨범명이 반환된 경우 즉시 확정하지 않고 **MusicBrainz(`KR`/`Kore` 우선 + 한국어 `ko` 아티스트 별칭)**까지 확인해 한글 원문으로 자동 업그레이드하며, 기존 한글 태그(`ALBUMARTIST` 누락 시 `ARTIST` 상속 포함)는 영문·일본어(가나 및 순수 한자 포함)로 절대 덮어쓰지 않습니다.
- **항상 원어 최우선**: 기존 정상 태그가 원어(일본어·한국어 등 비라틴 문자)인데 iTunes·Discogs·MusicBrainz에서 원어 태그를 찾지 못하고 영문/로마자 결과만 나온 경우, **기존 원어 태그를 절대 영문으로 덮어쓰지 않고 유지**하며 그 원어 태그에 맞춰 파일명을 정리합니다.
- **iTunes (JP/KR)** 및 **MusicBrainz**는 별도 API 키 없이 무료로 동작하며, **Discogs**는 `DISCOGS_TOKEN` 환경변수 또는 `config.toml`의 `lookup.discogs_token`을 설정하면 활성화됩니다.
- **일본어 원문 끝까지 검증**: 앞선 소스(iTunes/Discogs)에서 영문/로마자 결과만 나온 경우 바로 확정하지 않고 **마지막 MusicBrainz까지 모두 확인**해 일본어 원문 릴리스가 있으면 원문으로 업그레이드하고, 없으면 최우선 소스(iTunes → Discogs → MusicBrainz 순)의 결과를 최종 반영합니다. (한국어 한글 앨범은 iTunes KR에서 즉시 매칭됩니다.)
- **일본인 아티스트 표기 규칙**:
  - `ALBUMARTIST` = **한자 / 일본어 원문** (예: `米津玄師`, `宇多田ヒカル`, `椎名林檎`)
  - `ARTIST` = **영문 표기** (예: `Kenshi Yonezu`, `Hikaru Utada`, `Sheena Ringo` — MusicBrainz 별칭 우선, 미등록 아티스트는 Apple Music US 스토어 `artistId`로 자동 보완)
  - 한국 아티스트(한글/`KR`)나 비일본 아티스트에는 적용되지 않습니다.

### 4. 태그(Vorbis Comment) 일관화 & ReplayGain (Track & Album)
- 한글 자소 분리(NFD → NFC) 통일, 공백·빈 태그 정리, `TRACKNUMBER`/`TRACKTOTAL`·`DISCNUMBER`/`DISCTOTAL` 분리, `DATE` 표준화, 다중 아티스트 폴더 `Various Artist` 통합, 임베디드 커버 아트 보존.
- **앨범 발매 유형 문구 자동 제거**: 폴더명·TAG·온라인 조회 결과의 앨범명 끝에 붙는 ` - Single`, ` - Album`, ` - EP`, ` - Digital Single`, ` - Mini Album`, ` - 4th Album`, `(Single)`, `[EP]`, ` - 싱글`, `(디지털 싱글)`, ` - 정규앨범` 등 발매 유형 표기를 자동 삭제합니다 (`The Album`, `도깨비 OST` 등 실제 앨범명은 안전하게 보존).
- **`rsgain`** (EBU R128 / ReplayGain 2.0, `-18.0 LUFS`, True Peak, `-c p`) 기본 사용, 미설치 시 **`metaflac`** 자동 폴백. 멀티 디스크 포함 앨범 폴더 전체 단위로 Track/Album Gain 일관 계산.

### 5. 스텝별 실시간 진행률(%) & Step 2 세부 진행률 / 상세 로그 · JSON 리포트
- 실행 중 각 단계별로 **동일 스텝(또는 세부 스텝) 내에서는 한 줄을 실시간 갱신**하고, 단계가 완료될 때만 줄바꿈하여 깔끔하게 표시합니다 (`--plain-progress`로 줄별 출력, `--no-progress`로 비활성화 가능):
  - `Step 1/6` 오디오 스캔 & 메타데이터 읽기
  - **Step 2 (온라인 태그 조회) 세부 단계별 진행률**:
    - `Step 2-1/5` 힌트 추출 (태그/폴더/파일명)
    - `Step 2-2/5` iTunes 조회 (폴더 전체 앨범 단위 조회 + 실시간 진행률 + 매칭 곡 수)
    - `Step 2-3/5` Discogs 조회 (미확정 폴더 전체 재조회, 이미 확정 시 즉시 완료 표기)
    - `Step 2-4/5` MusicBrainz 조회 (미확정/곡 수 보완/원문 업그레이드 대상 폴더 전체 조회)
    - `Step 2-5/5` 온라인 태그 병합 & 검증 (반영·유지·미발견 곡 수 요약)
  - `Step 3/6` 태그 정규화 & 아티스트 규칙 → `Step 4/6` **태그 기록·검증 후 파일명/폴더 정리** → `Step 5/6` 동반 파일(Sidecar) 정리 → `Step 6/6` ReplayGain 계산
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
