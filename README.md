# flac-organizer

오프라인 FLAC 라이브러리의 **Vorbis Comment 태그 정규화**, **폴더/파일명 포맷 통일**, **Track & Album ReplayGain 자동 적용**을 한 번에 처리하는 Linux / NAS(Docker)용 CLI 도구입니다.

## 주요 기능

### 1. 폴더 및 파일명 포맷 통일
기존 파일의 태그를 기반으로 다음 구조로 정리합니다.

- **싱글 디스크**: `Artist / [YYYY.mm.dd] Album / 01. Title.flac`
- **멀티 디스크**: `Artist / [YYYY.mm.dd] Album / 101. Title.flac`, `201. Title.flac`
  - 앨범 내에 `DISCTOTAL > 1`, `DISCNUMBER >= 2`, 또는 2개 이상의 디스크 번호가 감지되면 자동으로 `101.`, `201.` 형식을 적용합니다.
  - 원본이 `CD1/`, `CD2/` 폴더로 나뉘어 있어도 동일한 `Artist / [YYYY.mm.dd] Album/` 폴더로 통합됩니다.
- **날짜 부분 표기 대응**:
  - `YYYY-MM-DD` → `[YYYY.MM.DD] Album`
  - `YYYY-MM` → `[YYYY.MM] Album`
  - `YYYY` → `[YYYY] Album`
  - 날짜 태그 없음 → `Album`
- **NAS/SMB/Windows 안전 파일명**: `/ \ : * ? " < > |` 문자를 전각 문자(기본) 또는 `_`로 치환하고, 끝 마침표·제어 문자 제거 및 UTF-8 바이트 길이를 제한합니다.
- **동반 파일(Sidecar) 자동 처리**:
  - 트랙 가사(`.lrc`, `.srt`, `.vtt`)는 바뀐 FLAC 파일명에 맞춰 함께 리네임됩니다.
  - 앨범 폴더의 커버 이미지(`cover.jpg` 등), `.cue`, `.log`, `.pdf` 등도 함께 복사/이동됩니다.

### 2. 태그(Vorbis Comment) 일관화
- **유니코드 NFC 통일**: macOS/Linux/NAS 간 한글 자소 분리(NFD) 문제를 방지합니다.
- **공백·빈 태그 정리**: 앞뒤 공백 및 중복 공백 제거, 빈 값 태그 제거(가사의 줄바꿈은 보존).
- **번호 태그 표준화**: `TRACKNUMBER=1/12` → `TRACKNUMBER=01`, `TRACKTOTAL=12` 분리. 레거시 `TOTALTRACKS` / `TOTALDISCS`도 표준 키로 마이그레이션합니다.
- **날짜 태그 통일**: `2024/5/3`, `2024.05.03`, `20240503`, `2024년 5월 3일`, 레거시 `YEAR` → ISO 표준 `DATE=2024-05-03` (`--date-tag-style dot`으로 `2024.05.03` 선택 가능).
- **ALBUMARTIST 자동 보정**: `ALBUMARTIST`가 비어 있을 때 같은 폴더·앨범 내 아티스트가 여러 명(또는 `COMPILATION=1`)이면 `Various Artists`로, 단일 아티스트면 해당 `ARTIST`로 채워 앨범이 쪼개지는 것을 막습니다.
- **비파괴 기본 정책**: 임베디드 커버 아트(`Picture` 블록)와 기존 부가 태그는 보존합니다. (화이트리스트 정리 필요 시 `--prune-unknown-tags` 사용)

### 3. ReplayGain (Track & Album)
- 기본 엔진으로 **`rsgain`** (EBU R128 / ReplayGain 2.0, `-18.0 LUFS`, True Peak, 양수 게인 클리핑 보호 `-c p`)을 사용하며, 미설치 시 **`metaflac --add-replay-gain`** 으로 자동 폴백합니다.
- 정리된 최종 앨범 폴더 단위로 실행하므로 **멀티 디스크 앨범 전체를 하나의 Album Gain**으로 일관 계산합니다.
- 기록 태그: `REPLAYGAIN_TRACK_GAIN`, `REPLAYGAIN_TRACK_PEAK`, `REPLAYGAIN_ALBUM_GAIN`, `REPLAYGAIN_ALBUM_PEAK`, `REPLAYGAIN_REFERENCE_LOUDNESS`.
- 이미 4개 ReplayGain 태그가 일관되게 채워진 앨범은 재실행 시 자동 스킵합니다 (`--force-rg`로 강제 재계산).

---

## 설치 및 실행 (Linux)

### 의존성 설치 (Ubuntu 24.04 / Debian 계열)
```bash
sudo apt-get update
sudo apt-get install -y python3 python3-pip flac rsgain
pip install .
```
(패키지 설치 없이 바로 실행하려면 `pip install mutagen` 후 `./flac_organize.py ...`로 실행할 수 있습니다.)

### 사용 예시

1. **먼저 드라이런(`--dry-run`)으로 변경 예정 내역 미리보기 (권장)**
```bash
flac-organize -i /music/inbox -o /music/library --mode copy --dry-run -v
```

2. **원본을 보존하면서 정리본 생성 (`--mode copy`)**
```bash
flac-organize -i /music/inbox -o /music/library --mode copy -v
```

3. **기존 라이브러리 제자리 정리 + 빈 폴더 정리 (`--mode move`)**
```bash
flac-organize -i /music/library --mode move --prune-empty-dirs --report /tmp/report.json
```

4. **설정 파일(`config.toml`) 사용**
```bash
cp config.example.toml config.toml
# config.toml 수정 후 실행
flac-organize -i /music/inbox -o /music/library -c config.toml --dry-run -v
```

---

## NAS / Docker 사용법

### 이미지 빌드
```bash
docker build -t flac-organizer:latest .
```

### 단발 실행 (`docker run`)
NAS 공유 폴더의 파일 소유권이 `root`로 바뀌지 않도록 `--user $(id -u):$(id -g)`를 지정하세요.

```bash
# 1) 드라이런 미리보기
docker run --rm \
  --user "$(id -u):$(id -g)" \
  -v /volume1/music/inbox:/music/inbox:ro \
  -v /volume1/music/library:/music/library \
  flac-organizer:latest \
  -i /music/inbox -o /music/library --mode copy --dry-run -v

# 2) 실제 실행 (--dry-run 제거)
docker run --rm \
  --user "$(id -u):$(id -g)" \
  -v /volume1/music/inbox:/music/inbox:ro \
  -v /volume1/music/library:/music/library \
  flac-organizer:latest \
  -i /music/inbox -o /music/library --mode copy -v
```

### Docker Compose
`docker-compose.yml`에서 `PUID`/`PGID`와 볼륨 경로를 NAS 환경에 맞게 수정한 뒤 실행합니다.
```bash
PUID=1026 PGID=100 docker compose run --rm flac-organizer
```

---

## 주요 CLI 옵션

| 옵션 | 설명 |
|---|---|
| `-i, --input PATH` | 원본 FLAC 폴더 (필수) |
| `-o, --output PATH` | 출력 라이브러리 루트 (생략 시 `--input` 제자리 정리) |
| `-c, --config PATH` | TOML 설정 파일 경로 |
| `--mode {copy,move}` | 복사(`copy`) 또는 이동(`move`) |
| `-n, --dry-run` | 파일 변경 없이 예정 작업만 출력 |
| `--prune-empty-dirs` | `move` 완료 후 빈 원본 하위 폴더 삭제 |
| `--no-sidecars` | `.lrc`, 커버 이미지 등 동반 파일 처리 비활성화 |
| `--always-disc-prefix` | 싱글 디스크에도 `101.`, `102.` 형식 강제 |
| `--date-tag-style {iso,dot}` | `DATE` 태그 포맷 (`YYYY-MM-DD` / `YYYY.MM.DD`) |
| `--sanitize-style {fullwidth,underscore}` | 금지 문자 치환 방식 |
| `--prune-unknown-tags` | 허용 리스트 외의 비표준 태그 제거 |
| `--no-replaygain` | ReplayGain 계산 건너뛰기 |
| `--rg-backend {auto,rsgain,metaflac}` | ReplayGain 엔진 지정 |
| `--force-rg` | 기존 ReplayGain 태그가 있어도 강제 재계산 |
| `--loudness FLOAT` | `rsgain` 목표 LUFS (기본 `-18.0`) |
| `--preserve-mtime` | ReplayGain 기록 후 파일 수정 시각(mtime) 복원 |
| `--report PATH` | 실행 결과를 JSON 파일로 저장 |

## 테스트 실행
```bash
pytest -v
```
