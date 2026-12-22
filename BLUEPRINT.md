# BookWorkshop Lite 설계도 초안 (단행본 전용 라이트 버전)

> [!NOTE]
> 이 문서는 기존 [NovelWorkshop](file:///D:/공방/my%20studio/NovelWorkshop)의 검증된 저장·한글 편집 코어를 기반으로, **한국어 단행본 집필 전용의 가벼운 데스크톱 앱(`BookWorkshop Lite`)**을 새 세션에서 구현하기 위한 설계도 초안입니다. 기존 `NovelWorkshop`은 웹소설 열람 및 번역·비교 작업용으로 그대로 보존합니다.

---

## 1. 핵심 설계 철학 및 목표

1. **무서버 순수 데스크톱 EXE (`Python + PyWebView js_api`)**
   - 로컬 HTTP 서버(`server.py`), 포트 충돌 탐색, CSRF 세션 토큰, 연결 상태 배너, `status.html`/`restart.html`을 제거합니다.
   - 프론트엔드 JS가 `window.pywebview.api.*` 브리지를 통해 Python 백엔드 메서드를 직접 호출합니다.
   - Windows 내장 Edge WebView2를 사용하므로 실행 파일 용량을 가볍게 유지하고(`40MB`대), 검증된 Python `sqlite3`, `python-docx`, `zipfile`(EPUB), `rclone` 코드를 그대로 재활용합니다.
2. **단일 공방 원칙 (`1 Window = 1 Book`)**
   - 프로그램 실행 시 중복 실행 방지 락(`app.lock`)을 확인해 항상 **창 1개만 유지**합니다.
   - 마지막으로 열었던 책 공방 1개가 즉시 집필실로 열리며, 상단 프로젝트 전환 드롭다운이나 다중 작품 관리 화면은 두지 않습니다.
   - 새 책이나 다른 책이 필요할 때만 메뉴의 `[새 책 만들기]` / `[다른 책 열기]`로 폴더를 전환합니다.
3. **비파괴 타자 로그 + 3중 안전 저장**
   - 입력 즉시 브라우저 `IndexedDB` 기록 → SQLite WAL(`journal.db`) 연산 누적 → 입력 멈춤(`0.6초`) 후 임시 파일+`fsync`+`os.replace` 원자적 `.md` 교체 구조를 계승합니다.
   - 과거 시점 복원 시에도 기존 로그를 지우지 않고 `before_restore` 스냅샷 보존 + 새 `restore` 리비전을 추가하여 **AI 미사용 타임랩스 증명이 깨지지 않도록** 합니다.
4. **한국어 단행본 집필 집중 (불필요 기능 과감히 제거)**
   - 웹소설 연재 로직(`4,500자` 기준, 노벨피아 글자수, 세이브 비축분, 1·2차 예약), 번역·일본 규격(`한자 진단`, `TTS`, `분할기`, `비교기`, `40×32`), 무거운 AI 파이프라인(`ai_store`, `pipeline_store`, `consistency_store`), `클립보드 아카이브`는 제외합니다.

---

## 2. 전체 시스템 아키텍처

```mermaid
flowchart TD
    subgraph UI["프론트엔드 (PyWebView2 - Vanilla HTML/CSS/JS)"]
        Rail["좌측 아이콘 레일 (집필 · 출판 · 백업 · 테마 · 책 전환)"]
        Write["집필실 [시작 화면] (부/장/씬 트리 · 종이 시트 · 통계/자유메모/서랍)"]
        Publish["출판실 (단행본 조판 · DOCX / EPUB / TXT / MD)"]
        Backup["백업·증명실 (Google Drive · 타임랩스 · HTML 증명서)"]
        Replay["되돌리기·타임랩스 모달 (Diff · 부분 문단 복구)"]
    end

    subgraph Bridge["PyWebView js_api 브리지 (로컬 HTTP 서버 없음)"]
        API["WorkshopAPI (Lock · RLock 보호)"]
    end

    subgraph Core["Python 백엔드 모듈"]
        BookMgr["book_manager.py (책 폴더 전환 · 단일 인스턴스 락)"]
        Editor["editor_store.py (3중 저장 · journal · 마일스톤 · 자유메모/서랍)"]
        Macros["korean_tools.py (조사 자동 보정 · 감싸기 매크로 · 원고지 계산)"]
        ReplayEng["replay_store.py (타임랩스 재구성 · 체크포인트 · HTML 내보내기)"]
        Exporter["export_store.py (단행본 조판 · 씬 병합 · TOC · 표지)"]
        GBackup["gdrive_backup.py (rclone 기반 이원화 Google Drive 백업)"]
    end

    subgraph Storage["선택된 책 폴더 1권 (D:/공방/내 책들/작품명/)"]
        BookMeta["book.json (제목 · 작가 · 부/장/씬 트리 및 상태)"]
        JournalDB[("journal.db (해당 책 전용 연산 로그 · 마일스톤 · 체크포인트)")]
        NotesCuts["notes_cuts.json / line_indents.json"]
        Scenes["manuscripts/*.md (씬 원본 파일)"]
        Exports["exports/ (출판 산출물)"]
    end

    subgraph Cloud["외부 클라우드 (rclone gdrive:)"]
        RemoteBackup["gdrive:BookWorkshop_Backup/작품명/"]
    end

    UI <-->|"window.pywebview.api"| API
    API --> BookMgr
    API --> Editor
    API --> Macros
    API --> ReplayEng
    API --> Exporter
    API --> GBackup

    Editor <--> JournalDB
    Editor <--> Scenes
    Editor <--> NotesCuts
    BookMgr <--> BookMeta
    Exporter --> Exports
    GBackup -->|"rclone copy"| RemoteBackup
```

---

## 3. 디렉토리 및 데이터 구조

### 3.1 프로그램 소스 코드 구조 (모듈 분리)
기존 [server.py](file:///D:/공방/my%20studio/NovelWorkshop/app/server.py)(`6,553`줄), [writer.js](file:///D:/공방/my%20studio/NovelWorkshop/app/web/writer.js)(`9,810`줄) 같은 초대형 단일 파일을 기능별로 분리합니다.

```text
BookWorkshop/
├── app/
│   ├── main.py                # 단일 인스턴스 락, PyWebView 창 기동, js_api 바인딩
│   ├── book_manager.py        # 책 폴더 생성/열기/전환, app_state.json(last_book_path) 관리
│   ├── editor_store.py        # journal.db(WAL), 원자적 MD 저장, 마일스톤 스냅샷, 휴지통
│   ├── korean_tools.py        # 조사 자동 보정 치환, 200자 원고지 계산
│   ├── replay_store.py        # journal 체크포인트/역산 재생, 통계 분석, 독립 HTML 리포트 생성
│   ├── export_store.py        # 단행본 DOCX/EPUB 3/TXT/MD 조판 및 씬 병합 내보내기
│   ├── gdrive_backup.py       # rclone copy 기반 이원화 Google Drive 백업 & 무결성 검증
│   └── web/
│       ├── index.html         # 단일 앱 셸 (좌측 아이콘 레일 + 3개 뷰 전환)
│       ├── styles/
│       │   ├── themes.css     # 10종 컬러 팔레트 × 다크/라이트 CSS 변수
│       │   └── layout.css     # 48px 레일 + 245px 트리 + 종이 시트 + 275px 인스펙터 + 반응형 접힘
│       └── js/
│           ├── bridge.js      # pywebview.api 래퍼 + IndexedDB 임시 복구
│           ├── tree.js        # 부/장/씬 트리 및 보류함 드래그·정렬
│           ├── editor.js      # 종이 시트 에디터, IME 처리, 시각 들여쓰기, 퇴고 제안
│           ├── macros.js      # 문자 변환 · 상태형 감싸기 매크로 · 조사 보정 찾기/바꾸기
│           ├── inspector.js   # 통계(기본 메인 · 200자 원고지/누적) / 자유 메모(무제목·무분류) / 서랍
│           ├── replay.js      # 되돌리기·타임랩스 모달 (Diff · 부분 문단 건져오기)
│           ├── publish.js     # 단행본 출판·조판 설정 화면
│           └── backup.js      # Google Drive 백업·복구 검증 화면
├── BookWorkshop.spec          # PyInstaller EXE 빌드 명세
└── requirements.txt           # pywebview, python-docx
```

### 3.2 책 1권 폴더 구조 (`폴더 1개 = 공방 1권`)
모든 책 데이터는 책 폴더 안에 완결되므로, 집필 완료 후 폴더 통째로 보관·이동하기 쉽습니다.

```text
D:\공방\내 책들\첫 번째 단행본\
├── book.json                  # 책 메타데이터, 부/장/씬 트리 및 상태
├── journal.db                 # 오직 이 책만의 타자 로그 · 체크포인트 · 마일스톤 스냅샷
├── notes_cuts.json            # 제목·분류 없는 자유 메모 · 문단 보관 서랍 데이터
├── line_indents.json          # 씬별 줄 들여쓰기 서식 (본문 MD와 분리)
├── editor_prefs.json          # 글꼴, 크기, 줄간격, 문자 변환 매크로 규칙
├── manuscripts\               # 실제 씬 원고 (.md)
└── exports\                   # 출판 산출물 (DOCX, EPUB, TXT, MD)
```

> [!TIP]
> 공용 설정(전역 테마, 기본 매크로, 기본 서체, 마지막 연 책 경로, `app.lock`)만 `%LOCALAPPDATA%\BookWorkshop\`에 저장합니다.

---

## 4. 핵심 데이터베이스 설계 (`journal.db`)

기존 [editor_store.py](file:///D:/공방/my%20studio/NovelWorkshop/app/editor_store.py#L148-L198)의 구조를 계승하되, **대규모 단행본 복구 속도와 비파괴 되돌리기**를 위해 3가지를 개선합니다.

### 4.1 `journal` 테이블 (타자 단위 영구 로그)
기존 컬럼에 **`deleted_text`**를 추가하여, 정방향 전체 재계산 없이도 역방향 차이 추적 및 문단 복구 분석이 가능하도록 설계합니다.

| 컬럼명 | 타입 | 설명 |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | 단조 증가 연산 번호 |
| `scene_id` | `TEXT` | 씬 고유 ID (파일명/장 이동 시에도 이력 불변) |
| `revision` | `INTEGER` | 씬별 순차 리비전 번호 |
| `event_type` | `TEXT` | `open`, `input`, `restore`, `replace_all`, `trash`, `trash_restore` |
| `start_offset` | `INTEGER` | 변경 시작 오프셋 (코드포인트 기준) |
| `delete_count` | `INTEGER` | 삭제된 글자 수 |
| `deleted_text` | `TEXT` | **(신규)** 삭제 직전 해당 구간의 원문 문자열 |
| `insert_text` | `TEXT` | 새로 삽입된 문자열 |
| `content_hash` | `TEXT` | 연산 적용 직후 씬 전체 SHA-256 해시 |
| `created_at` | `TEXT` | ISO-8601 타임스탬프 (밀리초 포함) |

### 4.2 `checkpoints` 테이블 (신규 — 0.01초 타임랩스 탐색용)
* `200`연산(또는 작업 세션 종료)마다 `(scene_id, journal_id, revision, content, content_hash, created_at)`를 저장합니다.
* 타임랩스 슬라이더를 임의 위치로 끌어도 가장 가까운 이전 체크포인트에서 최대 199개 연산만 적용하면 즉시 본문이 재구성됩니다.

### 4.3 `snapshots` 테이블 (기존 `versions` 단순화)
* 기존 `auto` 200개 자동 누적은 `journal` + `checkpoints`가 완전히 대체하므로 제거합니다.
* 오직 사용자가 이름을 붙이는 **`milestone`**("초고 탈고", "1차 퇴고 완료")과 자동 안전장치인 **`before_restore`**, **`before_replace`**만 개수 제한 없이 영구 보존합니다.

---

## 5. 집필실 UI 및 디자인 사양

미리보기 시안([design_candidates.html](./reference/design_candidates.html))에서 확정된 **단일 고정 레이아웃 + 10종 컬러 프리셋**을 적용합니다. *(※ 시안 단계에서 뼈대·색상·정보 구조를 확정한 상태이며, 실제 구현 시 세부 여백·아이콘·타이포그래피 디테일을 다듬습니다.)*

### 5.1 고정 레이아웃 (`48px 레일 + 245px 트리 + 종이 시트 + 275px 3탭 인스펙터`)
* **좌측 끝 아이콘 레일 (`48px`):**
  * 상단: `집필`(프로그램 시작 화면) · `출판·조판` · `백업·증명` (**3개 화면만 유지**, 별도 `홈` 보드 제거)
  * 하단: `🎨 테마 선택` · `📂 새 책 / 다른 책 열기`
* **좌측 목차 트리 (`245px`, 수동/반응형 접이식):**
  * `부(Part · 선택) → 장(Chapter) → 씬(Scene)` 계층 구조
  * 씬 상태 점 표시: `초고` · `1차 퇴고` · `교정` · `탈고`
  * 트리 최하단: `📦 보류 / 컷 씬` 폴더 (글자수 합계·출판에서 자동 제외) & `🗑️ 휴지통`
  * 하단 요약: 책 전체 누적 글자수 · 200자 원고지 매수만 간결하게 표시 (`목표 달성률 %` 제외)
* **중앙 집필 영역 (`종이 시트 단일 스크롤`):**
  * 상단 바(`50px`): 현재 경로(`제1장 › 씬 1`) + 상태 표시 + 핵심 버튼 (`🔍 찾기`, `✏️ 퇴고`, `🕒 되돌리기`, `⛶ 집중`, `⋯ 더보기`)
  * `⋯ 더보기` 메뉴: `글꼴·들여쓰기`, `문자 매크로`, `마일스톤 저장`, `장(Chapter) 전체 이어 보기`, `현재 씬 내보내기`, `보류함 이동`
  * 본문 시트: 부드러운 배경 위에 떠 있는 종이 시트(`max-width: 820px`), `Noto Serif KR` 19px / 줄간격 2.0, 하단 `40vh` 여유 스크롤 (목차·통계·메모 UI 글자도 답답하지 않도록 `12px~14px` 이상 유지)
  * 하단 슬림 상태바(`33px`): `SQLite 저널 · MD 저장됨 · Google Drive 백업 상태` + 현재 씬 글자수 / 200자 원고지 매수 · 리비전
* **우측 인스펙터 (`275px`, 수동/반응형 접이식, 3개 탭):**
  1. **`통계` 탭 (기본 활성 메인 탭):** 현재 씬(공백 포함/제외, 200자 원고지 매수, 리비전) + 전체 원고(누적 글자수, 200자 원고지 매수, 장별 글자수). *집필 중 산만해지는 목표 달성률(`%`) 바, 집필 페이스(`CPM`·작업 타이머), 일별 추이 그래프는 넣지 않습니다.*
  2. **`자유 메모` 탭:** 제목·분류 없이 브레인스토밍 아이디어를 바로 적는 자유 메모 공간. 평소 집필 중에는 `통계` 탭에 가려 시선을 빼앗지 않으며, 탭을 열었을 때는 **선명한 종이 카드 + 좌측 포인트선**으로 라이트·다크 모드 모두에서 높은 가시성을 유지합니다 (`notes_cuts.json` 저장).
  3. **`서랍` 탭 (문단 보관 서랍):** 본문에서 `Alt+X` 또는 우클릭으로 `서랍에 보관하고 지우기`를 실행한 문단 카드 목록. 클릭 시 커서 위치에 재삽입 가능 (`notes_cuts.json` 저장)
* **양측 패널 수동 접기 & 창 폭 반응형 자동 접힘:**
  * 좌우 경계 `‹`/`›` 버튼으로 언제든 접기/펼치기 지원
  * `1120px` 이하에서는 우측 인스펙터가 먼저 자동 접히며 `‹` 클릭 시 오버레이 서랍으로 열리고, `860px` 이하에서는 양측 패널이 모두 자동 접히며 필요 시 오버레이로 펼쳐집니다.

### 5.2 컬러 테마 10종 (다크 / 라이트 총 20조합)
모두 CSS 변수(`--bg`, `--surface`, `--surface-2`, `--paper`, `--line`, `--text`, `--muted`, `--faint`, `--accent`)로 제어하며, `🎨 테마` 팝오버에서 즉시 전환합니다.
* **파스텔 라인:** `블러썸 핑크 🌸` · `피치 핑크 🍑` · `라벤더 미스트 💜` · `파우더 스카이 ☁️` · `버터 밀크 🍋` · `포레스트 세이지 🌿`
* **클래식·모던 라인:** `에스프레소 세피아` · `클래식 골드` · `노르딕 잉크` · `모노·주홍`

---

## 6. 주요 기능별 상세 설계

### 6.1 이식할 한국어 편집 핵심 기능 (기존 `NovelWorkshop` 자산)
기존 [writer.js](./reference/novelworkshop/app/web/writer.js)와 [editor_store.py](./reference/novelworkshop/app/editor_store.py)의 검증된 로직을 모듈로 정제해 옮깁니다.
* **조사 자동 보정 찾기/바꾸기:** 단일 씬 및 책 전체 일괄 치환 시 받침 유무에 따라 `은/는`, `이/가`, `을/를` 등을 자동 보정. 실행 전 `before_replace` 스냅샷 생성 및 특이 조사 잔여 단어 안내.
* **문자 변환 & 상태형 감싸기 매크로:** 한글 IME `compositionend` 이후에만 판정, `Space`/`Enter`로 발동하고 `Shift` 키로 회피.
* **시각적 Tab 들여쓰기:** `line_indents.json`에 줄별 들여쓰기 단계를 분리 저장하여 복사·글자수·원본 MD 오염 방지.
* **퇴고 제안 모드 (`Alt+R`) & 원고 잠금 (`Alt+L`) & 집중 모드 (`Ctrl+Shift+F`).**

### 6.2 비파괴 `[되돌리기 / 타임랩스 창]` (AI 미사용 증명 통합)
기존 검증 스크립트([replay_prototype.py](./reference/replay_prototype.py))의 알고리즘을 백엔드 `replay_store.py`로 통합합니다.
* **`Ctrl+Z`와의 역할 분리:** `Ctrl+Z`는 현재 열린 세션 내 빠른 편집 실행 취소(최대 300단계)만 담당하고, 과거 시점 탐색·복구는 반드시 이 창에서만 수행합니다.
* **탐색 & 비교:** 상단 타임라인 슬라이더 + 우측 세션 목록(15분 공백 기준 자동 분리) + 마일스톤 목록 + `50자 초과 일괄 삽입` 목록. 임의 시점 선택 시 **현재 원고와의 Diff 보기** 지원.
* **안전한 2가지 복구 액션:**
  1. **`[이 시점으로 전체 복구]`:** 직전 현재 본문을 `before_restore` 스냅샷으로 저장한 뒤, `journal`에 새 `restore` 리비전을 추가(기존 로그 보존).
  2. **`[선택한 문단만 건져오기]`:** 과거 본문에서 원하는 문단만 드래그하여 **현재 커서 위치에 삽입** 또는 **우측 `문단 서랍`에 담기** (현재 원고를 덮어쓰지 않음).
* **증명 리포트 내보내기:** 버튼 클릭 1회로 현재 씬 또는 전체 책의 **독립 실행형 HTML 타임랩스 재생기 + 해시 검증 통계 요약**을 파일로 추출합니다.

### 6.3 단행본 출판·조판 내보내기 ([export_store.py](./reference/novelworkshop/app/export_store.py) 개편)
* **트리 기반 계층 조판:**
  * 사용자가 정렬한 `부 → 장 → 씬` 순서를 그대로 따릅니다(`공지→프롤로그→본편` 강제 정렬 및 `1화.`/`01화_` 접두사·`4,500자 미달` 경고 제거).
  * **씬 자동 병합:** 같은 장(Chapter)에 속한 씬들은 씬 제목을 숨기고 **장면 전환 기호(`* * *` 중앙 정렬) 또는 빈 줄**로 자연스럽게 이어 하나의 장(Chapter)으로 출력합니다.
* **단행본 부속 요소 지원:**
  * 앞부속(Front matter): 표지 이미지, 속표지, 헌사, 서문, 자동 생성 목차(TOC)
  * 뒷부속(Back matter): 작가의 말, 판권지(초판 발행일, 지은이 등)
* **포맷:** `DOCX` (출판사 투고용 판형·여백·첫 줄 들여쓰기·페이지 번호 옵션), `EPUB 3` (전자책 목차·한글 스타일), `TXT` (UTF-8 BOM), `Markdown`.
* **장(Chapter) 통합 이어 보기 (집필실 내 기능):** 트리에서 씬이 아닌 **장(Chapter)**을 선택하면 하위 씬들을 한 화면에 구분선(`── 씬 제목 ──`)과 함께 이어서 읽고, 씬 경계 안에서는 직접 수정도 가능하게 구성합니다.

### 6.4 Google Drive 이원화 백업 (`gdrive_backup.py`)
기존 [backup_store.py](./reference/novelworkshop/app/backup_store.py)(OneDrive)와 [gdrive_sync.py](./reference/novelworkshop/app/gdrive_sync.py)(`rclone`)의 장점을 합칩니다.

| 백업 대상 | 원격 경로 (`rclone copy`) | 보관 정책 | 목적 |
| :--- | :--- | :--- | :--- |
| **`journal.db`** (최신 누적 DB) | `gdrive:BookWorkshop_Backup/<책이름>/db/` | **최근 정상 검증본 3개만 순환(로테이션)** | `journal.db`는 첫날부터 모든 연산이 누적되므로 과거 DB 사본을 수십 개 쌓을 필요 없이 용량 절약 + DB 손상 대비 |
| **원고 스냅샷** (`manuscripts/`, `book.json`, `notes_cuts.json`, 일별 해시 매니페스트) | `gdrive:BookWorkshop_Backup/<책이름>/daily/YYYY-MM-DD/` | **하루 1회 일별 아카이브 영구 누적 (삭제 안 함)** | 몇 MB 미만의 가벼운 텍스트만 장기 누적 + Google Drive 서버 업로드 시각을 제3자 타임스탬프 증거로 확보 |
| **열람용 서재 동기화** (선택 옵션) | `gdrive:서재/<책이름>/` | 최신 합본 MD 1:1 동기화 (`rclone sync`) | 모바일·태블릿에서 원고 열람용 (단행본 장 구조 반영) |

---

## 7. 다음 세션 구현 단계 (권장 로드맵)

> [!IMPORTANT]
> 구현을 시작하는 다음 세션에서는 `D:\공방\my studio\BookWorkshop` 폴더를 워크스페이스로 열고 아래 순서로 진행합니다. 기존 `NovelWorkshop` 데이터 이관 없이 **새 백지 책부터 시작**하는 깨끗한 구조입니다.

1. **1단계 · 뼈대 & 데이터 계층:** `main.py` (`PyWebView js_api` + 단일 인스턴스 락), `book_manager.py` (첫 실행 새 책 생성 · 책 폴더 열기/전환), `editor_store.py` (`journal.db` + `deleted_text` + `checkpoints` + 원자적 `.md` 교체) 구축.
2. **2단계 · 집필실 UI & 한국어 에디터 코어:** [design_candidates.html](./reference/design_candidates.html) 기반 UI 이식 + `부/장/씬` 트리 + `글꼴/매크로/조사 보정/시각 들여쓰기/자유 메모/문단 서랍/퇴고 제안` 연결 + `200자 원고지` 계산기.
3. **3단계 · 되돌리기 & 타임랩스 증명:** `replay_store.py` 및 모달 구현 (`Diff`, `before_restore` 비파괴 전체 복구, 선택 문단 건져오기, 독립 HTML 타임랩스 리포트 추출).
4. **4단계 · 단행본 출판 & Google Drive 백업:** `export_store.py` 단행본 조판(씬 병합·TOC·프론트/백매터) + `gdrive_backup.py` (`rclone copy` 이원화 백업 + 복구 훈련 검증).
5. **5단계 · 통합 테스트 & EXE 패키징:** 새 책 생성·집필·되돌리기·출판·구글 드라이브 백업 전 과정 점검 후 `PyInstaller`로 `BookWorkshop.exe` 빌드.

---

## 8. 참고 소스 위치 (`./reference/novelworkshop/`)

`D:\공방\my studio\NovelWorkshop`의 불필요한 `.bak*`, 빌드 산출물(`build/`, `dist/`), 기존 소설 원고(`projects/`, `versions/`)를 제외한 **현행 프로그램 소스 전체(`108`개 파일, `2.36 MB`) 사본**이 워크스페이스 내부에 포함되어 있습니다. 다음 세션은 이 폴더에서 필요한 로직만 취사선택해 새 모듈로 이식합니다.

* **워크스페이스 내 사본 루트:** `./reference/novelworkshop/` (`app/`, `scripts/`, `tests/`, `NovelWorkshop.spec`, `PROJECT_CONTEXT.md`, `README.md`)
* **원본 폴더 위치:** `D:\공방\my studio\NovelWorkshop` *(원본 보존 · 수정 금지)*
* **주요 참고 파일:**
  * PyWebView · EXE 패키징: `reference/novelworkshop/app/desktop_main.py`, `reference/novelworkshop/NovelWorkshop.spec`
  * 3중 저장 · 스냅샷 · 조사 보정 · 매크로 데이터: `reference/novelworkshop/app/editor_store.py`
  * 에디터 · IME · 시각 들여쓰기 · 감싸기 매크로 · 퇴고 제안: `reference/novelworkshop/app/web/writer.js`, `reference/novelworkshop/app/web/write.html`, `reference/novelworkshop/app/web/writer.css`
  * DOCX / EPUB 3 / TXT 내보내기: `reference/novelworkshop/app/export_store.py`
  * rclone Google Drive 연동 · 백업 구조: `reference/novelworkshop/app/gdrive_sync.py`, `reference/novelworkshop/app/backup_store.py`
  * 설계 UI 시안 & 타임랩스 원형: `reference/design_candidates.html`, `reference/replay_prototype.py`
