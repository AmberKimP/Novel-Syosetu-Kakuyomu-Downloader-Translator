# DESIGN

## 창 번호

모든 창 제목 앞에는 창 코드가 붙는다(디버그 모드가 꺼져 있어도). 예: `[10] AI 번역`

Ctrl+D 로 디버그 모드를 켜면:

| 무엇 | 예 |
| --- | --- |
| 버튼 글자가 번호로 바뀜 (창 코드-b버튼 순번 2자리) | `10-b08` |
| 입력칸/콤보/목록/라벨/진행 막대/탭 왼쪽 위에 노란 딱지 (E = 줄/글 입력, C = 콤보, L = 목록/표/트리, T = 라벨, P = 진행 막대, B = 탭 줄) | `20-E01`, `10-T03` |

종류마다 따로 번호를 매긴다. 새 종류는 `FIELD_KINDS` 맨 뒤에 더해 기존 번호가 밀리지 않게 한다.

디버그 모드에서 버튼이나 딱지를 누르면 번호만 클립보드에 복사되고 원래 동작은 실행되지 않는다.
"20-E01이 이상해요"처럼 정확히 알려 줄 수 있다. 다시 Ctrl+D 를 누르면 원래대로 돌아온다.

구현: `UI/ui_codes.py` (`WINDOW_CODES` 표). 아래 표는 `WINDOW_CODES` 와 똑같아야 한다.

| 코드 | 창 이름 | 클래스 | 파일 |
| --- | --- | --- | --- |
| 01 | MINE DOWNLOADER | MainWindow | UI/home/main_window.py |
| 10 | AI 번역 | TranslateDialog | UI/trans_view/dialog.py |
| 11 | API 키 관리 | ApiManagerDialog | UI/trans_view/api_dialog.py |
| 12 | 로컬 AI (Ollama) | OllamaManagerDialog | UI/trans_view/api_dialog_ollama.py |
| 13 | Playground 관리 | PlaygroundManagerDialog | UI/trans_view/api_dialog_playground.py |
| 14 | 청크 비교 | ChunkCompareDialog | UI/trans_view/chunk_log_ui.py |
| 15 | 프리셋 불러오기 | PresetLoadDialog | trans/preset.py |
| 16 | 일본어 검사 | JapaneseCheckDialog | trans/trans_check_jp/check_dialog.py |
| 17 | 단어집 및 일괄 치환 | JapaneseGlossaryDialog | trans/trans_check_jp/glossary_dialog.py |
| 18 | 배치 번역 | BatchTranslateDialog | UI/trans_view/batch_dialog.py |
| 20 | 용어집 설정 | DictionaryDialog | glossary/trans_glossary.py |
| 21 | AI 용어집 추가 | GlossaryAiDialog | glossary/trans_glossary.py |
| 22 | 용어집 관리 | GlossaryManagerDialog | glossary/glossary_manager.py |
| 30 | 작품 검색기 | MainWindow_Find | find/findsyou.py |
| 31 | 작품 상세 정보 | DetailDialog | find/detail.py |
| 32 | 태그 선택 | TagSelectDialog | find/tag.py |
| 40 | 환경 설정 | PathSettingsDialog | main/setting.py |
| 41 | EPUB 본문 설정 | EpubSettingsDialog | main/epub_setting.py |
| 42 | 업데이트 | UpdateView | main/update.py |
| 50 | 번역 목록 | QRViewDialog | qr/qr_view.py |
| 51 | 회차 목록 | EpisodeListDialog | qr/qr_view.py |
| 52 | QR 코드 다운로드 | QRCodeDialog | qr/qr_view.py |
| 60 | AI 추천 | NovelRecommendDialog | recommend/recommend/dialog.py |
| 70 | 제목 수정 | EditTitleDialog | UI/home/dialogs.py |
| 71 | 제목 수정 - 원본 | EditTitleRawDialog | UI/home/dialogs.py |
| 72 | 작가의 말 트리거 수정 | EditActDialog | UI/home/dialogs.py |
| 73 | 다운로드 설정 | DownloadDetailDialog | UI/home/dialogs.py |

코드 묶음: 0x 메인, 1x 번역, 2x 용어집, 3x 작품 검색, 4x 설정, 5x QR, 6x 추천, 7x 홈 대화상자.
코드가 없는 창(메시지 상자, 파일 선택 창 등)은 제목에 코드가 붙지 않고, 그 안의 버튼도 번호가 없으며 디버그 중에도 그대로 동작한다.

### 번호 규칙

- 버튼/입력칸 번호는 창 클래스 이름과 위젯 트리 순서로 정해진다. 위젯을 중간에 끼워 넣으면 뒤 번호가 밀린다.
- 새 버튼은 레이아웃 맨 뒤에 추가하거나, 나타났다 사라지는 것이면 `w.setProperty(ui_codes.LATE, True)` 를 준다.
  맨 마지막이어야 하는 것은 `ui_codes.LAST`. 행/카드 같은 컨테이너에 주면 그 안의 버튼과 입력칸에 모두 적용된다.
  이미 `LAST` 가 있는 창에서 그보다 뒤에 둘 것은 `LAST` 에 2, 3… 을 준다 (`True` = 1). 예: 10번 창 '번역 시작 시 빈 용어집 자동 생성' 체크박스 = 2.
- 새 창을 만들면 `UI/ui_codes.py` 의 `WINDOW_CODES` 와 이 표에 같이 추가한다.
- 창 제목을 읽어서 비교/가공하는 코드는 `ui_codes.strip_code(title)` 로 코드를 떼고 쓴다.
- 번호 고정 테스트(`tests/test_ui_codes.py` 의 `PIN_*`)가 창별 번호 목록을 지킨다. 의도한 변경이면 표를 같이 고친다.
  저장소 루트에서 `python -m pytest tests/test_ui_codes.py` 로 실행한다.

## 테스트

- 전체 테스트는 저장소 루트에서 `python -m pytest tests` 로 실행한다. `requirements.txt` 에 더해 `pytest` 가 필요하다.
- `tests/conftest.py` 가 맡는 것:
  - 경로 설정과 offscreen Qt
  - 임시 작업 폴더로 옮겨 실행하고 끝나면 지운다. 저장소의 실제 `DATA/` 는 건드리지 않는다.
  - `playground_on_python` 이 없으면 스텁으로 대체한다.
  - 모델 목록을 받는 `ModelLoadThread` 를 막는다. 네트워크에 접속하지 않고, 종료 시 Qt abort 도 생기지 않는다.
- 각 테스트 파일은 단독으로 실행해도 통과해야 한다. 앞선 테스트가 남긴 키나 `state` 값에 기대지 않는다.
- offscreen 테스트는 실제 Windows 화면에서만 생기는 크래시를 잡지 못한다. 빌드한 exe 는 실제 화면에서 한 번 띄워 확인한다.
