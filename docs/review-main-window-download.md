# 0번 창 · 다운로드 파이프라인 리뷰 (2026-12-10, v1.1.3 기준)

- 범위: 메인 창(01)과 홈 대화상자(70~73), 다운로드 파이프라인
- 방법: critic 에이전트가 코드를 직접 읽고 확인했습니다. 파일은 수정하지 않았고, 테스트는 다시 돌리지 않았습니다.
- 행 번호는 v1.1.3(`57cd6db`) 기준입니다.

**판정: REVISE**

**총평**: 0번 창(MainWindow, 70–73 대화상자)과 다운로드 파이프라인은 정상 경로에서는 동작합니다. 하지만 **실패를 성공으로 기록하는 구조적 결함**이 하나 있고, 그 위에 데이터 덮어쓰기 경로 몇 개와 GUI 스레드 블로킹이 겹쳐 있습니다. 가장 시급한 것은 "에피소드 실패가 위로 전달되지 않는다"는 점입니다. 이 결함이 'down' 기록, 병합 txt 이름, v1.1.3의 완료 그룹 자동 이동까지 잘못되게 만듭니다.

**사전 예측과 결과 비교**: 예측 1(GUI 스레드 블로킹), 예측 2(SAVE_LOCK 없는 load/save), 예측 3(부분 실패인데 down이 끝 화로 기록), 예측 4(temp 폴더 정리 누락), 예측 5(화 인덱스와 사이트 ID 불일치)가 모두 맞았습니다. 예측하지 못한 것은 세 가지입니다. 설정 대화상자가 오래된 사본을 저장하는 문제, 목록 키 충돌로 작품 기록이 덮이는 문제, 다운로드 중 행을 삭제하면 대기열이 영구히 멈추는 문제입니다.

---

## CRITICAL

### C1. 다운로드 실패(전부/일부)가 '성공'으로 처리·기록되고, 완료 그룹 자동 이동까지 일어남 [확인됨]
- 근거:
  - `site_web/down/base.py:222-223`: 재시도를 다 써도 `return None`만 하고 끝납니다. `base.py:283-286`의 `download()`는 스레드 반환값을 보지 않고 무조건 `book_title`을 돌려줍니다.
  - `base.py:241-250`: 목차를 가져오다 실패해도, 에피소드가 0개여도 예외 없이 return 합니다.
  - `site_web/down/down.py:83-87`: `create_merged_txt()`가 False(파일 0개)를 돌려줘도 무시합니다. 그래서 `DownloadThread.run`(`main/thread_pyqt.py:68-69`)은 항상 `finished_signal.emit(True, "")`를 보냅니다.
  - `UI/home/download_manager.py:81-87`: `down = max(start, end)`로 저장합니다. 이어서 `:91`에서 `update_download_info(end)`, `:94`에서 `check_done_after_download`가 실행됩니다.
  - `row_widget.py:251-255`: 사이트가 완결이라고 하고 `last >= now`이면 완료 그룹으로 옮깁니다. 완료 그룹은 `start_async_fetch`(`row_widget.py:203-210`)에서 최신화 확인을 건너뜁니다.
- 실패 시나리오:
  1. 하멜른 목차 요청이 403(Cloudflare)을 받습니다. `get_novel_info`는 `(novel_code, [])`를 돌려주고, txt는 생성되지 않습니다. 그런데 'down'은 끝 화로 기록되고, 완결작이면 완료 그룹으로 옮겨져 그 뒤로는 확인조차 하지 않습니다.
  2. 100화 중 7화가 503/타임아웃으로 빠집니다. 그래도 파일 이름은 `제목 _ 1 ~ 100.txt`이고, 진행률은 93%에서 멈춘 채 아무 안내 없이 끝납니다.
- 수정 방법:
  - `fetch_episode_common`이 True/False를 돌려주게 합니다. `download()`는 `{"ok": [...], "failed": [...]}`를 돌려줍니다.
  - `Download`는 목차 실패, 대상 0개, 병합 False일 때 예외를 던지고, 부분 실패는 결과로 돌려줍니다.
  - `on_finished`는 "start부터 끊김 없이 성공한 마지막 화"만 'down'으로 기록합니다. 실패한 화 목록을 메시지로 보여 주고, 실패가 하나라도 있으면 `check_done_after_download`를 호출하지 않습니다.
  - 부분 실패일 때 파일 이름에 실제 범위나 `(일부 누락)`을 넣습니다.

## HIGH

### H1. 남은 temp_trs_* 파일이 다음 다운로드 병합에 섞임 [확인됨]
- 근거:
  - `down.py:54`: 임시 폴더 이름이 작품 단위(`temp_trs_{site}_{code}`)이고 범위와 무관합니다. `:55`는 `exist_ok=True`이고 시작할 때 비우지 않습니다.
  - `:99`의 `rmtree`가 `finally` 안에 있지 않습니다.
  - `down/downin.py:25-33`: 폴더 안의 모든 `.txt`를 병합합니다.
- 시나리오: 1~100화를 받다가 예외가 나거나 앱을 종료해 1~57화 파일이 남습니다. 다음에 101~120화를 받으면 `제목 _ 101 ~ 120.txt`에 1~57화가 섞여 들어갑니다. 이 파일을 번역하면 비용도 낭비됩니다.
- 수정: 시작할 때 `rmtree` 후 다시 만들거나, 범위와 uuid가 들어간 `tempfile.mkdtemp`를 씁니다. 병합할 때는 현재 범위 번호만 고르고, 정리는 `try/finally`로 묶습니다.

### H2. 백업을 화 '인덱스'로 찾고 무조건 재사용 → 화 삽입·삭제·개고 시 영구히 틀린 본문 [확인됨]
- 근거:
  - `site_web/down/storage.py:8-13`: `[{current_idx}] `로 시작하는 첫 파일을 백업으로 씁니다.
  - `base.py:172-175`: 백업이 있으면 웹 요청 없이 반환합니다.
  - `base.py:264`: `current_idx = idx + start`로, 사이트 에피소드 ID가 아니라 목록상의 위치입니다.
  - 카쿠요무와 하멜른은 위치 기반 인덱스를 씁니다(`kakuyomu.py:89-93`, `hameln.py:164-168`).
- 시나리오: 작가가 카쿠요무 5화를 삭제하거나 사이에 외전을 끼웁니다. 그러면 그 뒤 모든 화의 백업이 한 칸씩 어긋난 채 계속 쓰입니다. 제목이 바뀐 화는 `[5] 옛제목.txt`와 `[5] 새제목.txt`가 공존하고, listdir 순서에 따라 옛 본문이 선택될 수 있습니다. 개고된 본문은 절대 다시 받지 않습니다.
- 'down'과 남은 화 수도 개수 기반이라, 삭제가 생기면 남은 화 계산이 어긋나고 새 화 하나를 건너뛸 수 있습니다.
- 수정: 백업 키에 사이트 에피소드 ID를 넣습니다(예: `[idx] {ep_id} 제목.txt` 또는 index.json 매핑). 재사용할 때 ID와 부제가 일치하는지 확인하고, "백업 무시하고 새로 받기" 옵션을 추가합니다. 장기적으로 'down'은 마지막으로 받은 ep_id로 기록하는 것이 좋습니다.

### H3. 다운로드 중 행을 삭제하면 대기열이 영구히 멈춤 [확인됨]
- 근거:
  - `main_window.py:305`: `remove_tasks_by_widget`은 대기 중인 작업만 지웁니다. `:314`의 `deleteLater` 뒤에도 현재 작업은 계속 진행됩니다.
  - `download_manager.py:73-74`: `row_widget.set_download_state(...)`가 `try:` 바깥에 있습니다. C++ 객체가 이미 삭제됐으므로 RuntimeError가 납니다. 그러면 `finally`의 `current_task = None`과 `process_next()`가 실행되지 않습니다.
  - `add_task`(`:24`)는 `current_task is None`일 때만 다음 작업을 시작합니다. 결과적으로 이후 추가한 다운로드는 모두 '대기'에 머물고, 재시작해야 풀립니다.
  - 기존 테스트 `test_save_error_does_not_stall_queue`는 저장 오류만 다루고 이 경로는 다루지 않습니다.
- 수정: 73-74행을 try 안으로 옮기고 `shiboken6.isValid(row_widget)`로 확인합니다. 또는 다운로드 중인 행은 삭제를 막거나 확인을 묻습니다.

### H4. 설정 대화상자가 오래된 전체 데이터를 저장해 그동안의 기록을 되돌림 [확인됨]
- 근거:
  - `UI/home/handlers.py:49`: 대화상자를 열기 전에 `load_data()`를 합니다. `:57`의 `exec()`는 중첩 이벤트 루프라서, 열려 있는 동안에도 다운로드 완료 시그널이 처리됩니다.
  - `:72`: 닫힐 때 그 사본을 `save_data(data)`로 저장합니다.
  - `system/data_clean.py:87-175`: `save_data`는 list, dict, trans 등 모든 파일을 통째로 다시 씁니다.
- 시나리오: 설정 창을 열어 둔 사이 다운로드가 끝나 'down'이 갱신되고, 번역 스레드가 새 용어를 자동 추가합니다(`trans_ai/new_terms`, update_data 사용). 설정을 저장하면 'down', 그룹, 용어가 모두 이전 값으로 돌아갑니다.
- 수정: `update_data(lambda d: d.update(new_settings))`로 바꿔서 바뀐 키만 반영합니다.

### H5. 목록 키(번역 제목) 충돌로 다른 작품의 기록이 조용히 덮임 [확인됨]
- 근거:
  - `list_service.py:68`: `data["list"][title] = {...}`로 무조건 덮어씁니다. `main_window.py:249-263`은 URL 중복만 검사하고 제목 중복은 검사하지 않습니다.
  - 제목 실패 시 대체값이 고정되어 있습니다. `trans/trans.py:63-66`은 Papago 실패 시 `"error"`를 돌려주고, `row_widget.py:91`은 `"제목을 가져올 수 없습니다"`를 씁니다.
  - 제목 수정도 같은 문제가 있습니다. `row_widget.py:383-385`는 `new_title`이 이미 있는지 확인하지 않고 덮어씁니다. 용어집 충돌은 검사하지만 목록 충돌은 검사하지 않습니다.
- 시나리오:
  - Papago가 막힌 상태에서 작품 두 개를 추가합니다. 둘 다 키가 "error"가 되어 두 번째가 첫 번째를 덮습니다(src가 바뀌고 down과 group은 사라짐). 화면에는 두 행이 보이지만, 재시작하면 하나만 남습니다.
  - 다른 사이트의 같은 제목 작품을 추가해도 같은 일이 생깁니다.
  - 제목을 기존 작품 이름으로 바꾸면 그 작품의 기록이 사라집니다.
- 수정: 키 충돌 시 접미사(`제목 (2)`)를 붙이거나 거부합니다. 장기적으로는 작품 ID(work_key)를 목록 키로 쓰는 것이 맞습니다. 제목을 가져오지 못하면 URL이나 코드를 임시 제목으로 씁니다.

### H6. GUI 스레드 블로킹: 작품 추가 시 네트워크 2회 + 타임아웃 없는 Papago + 하멜른 브라우저 우회 [확인됨]
- 근거:
  - `main_window.py:258-260`은 processEvents 한 번 뒤 `AddressRowWidget(url)`을 만들고, `row_widget.py:89`에서 `CheckTitle`을 동기 호출합니다. `CheckTitle`은 `down.py:28-32`에서 `get_title`(15초 타임아웃)을 부른 뒤 `Translator`를 부릅니다.
  - `trans/trans.py:51`의 `session.post(url, data=payload)`에는 **timeout이 없습니다**. 응답이 오지 않으면 창이 무기한 멈춥니다.
  - 하멜른은 `get_title`, `http_get`(`hameln.py:91-96`)에서 403을 받으면 `sf.reset(True)` → `find_cf()`(`find/state.py:307~`)로 브라우저를 띄우고 기다립니다. 이 전체가 GUI 스레드에서 실행됩니다.
  - 같은 패턴: `row_widget.py:415`(제목 수정(원본)), `:493`(백업 바로가기)의 `CheckTitle_Raw`.
- 수정: 제목 조회와 번역을 워커로 옮깁니다. 행은 "제목 확인 중…" 상태로 먼저 넣고 결과가 오면 저장합니다. Translator에 `timeout=10`을 추가합니다.

### H7. 다운로드 취소·중지가 없고, 종료 시 실행 중인 다운로드를 무시함 [확인됨]
- 근거:
  - `DownloadBottomBar`(`ui_components.py:206-251`)에 중지 버튼이 없습니다. `base.download`에도 stop 플래그가 없습니다.
  - `closeEvent`(`main_window.py:317-329`)는 번역만 확인하고 `DownloadThread`는 확인하지 않습니다.
- 시나리오: 2000화 다운로드를 잘못 시작하면 끝까지 기다리거나 강제 종료할 수밖에 없습니다. 종료하면 `QThread: Destroyed while thread is still running`으로 비정상 종료될 수 있고, temp 폴더가 남아 H1로 이어집니다.
- 수정: `threading.Event` 기반 취소(에피소드 루프와 대기 전에 확인)와 중지 버튼을 추가합니다. closeEvent에서 다운로드 중이면 확인을 묻고 취소한 뒤 `wait()`합니다.

## MEDIUM

### M1. 'down'이 뒤로 돌아감 [확인됨]
- `download_manager.py:85`는 이전 값과 비교하지 않고 `down = max(start, end)`를 저장하고, `row_widget.py:282`는 `last = end`로 바꿉니다. 반면 `progress.record_download`(`system/progress.py:98`)는 더 클 때만 갱신합니다.
- 시나리오: down=300인 상태에서 1~10화를 다시 받으면 down=10이 되고, 남은 화가 290으로 표시됩니다.
- 수정: 끊김 없이 이어지는 경우에만 `max(old, new)`로 갱신합니다.

### M2. 재시도 로직 결함 [확인됨]
- `base.py:215-217`의 `attempt -= 1`은 for 루프에서 아무 효과가 없습니다. 503도 일반 재시도 3회에 포함되므로, 503이 세 번 나면 그 화는 빠집니다.
- 429는 따로 처리하지 않고 `Retry-After`도 무시합니다. 백오프는 `delay*10` 고정입니다(나로우·카쿠요무 기준 3초).
- 실패는 `print`로만 남아 exe 사용자는 볼 수 없습니다.
- 수정: while 루프 + 지수 백오프로 바꾸고, 429/503에서 Retry-After를 따르고 총 시간 상한을 둡니다. 실패 사유를 결과(C1)에 담습니다.

### M3. GUI의 bare load/save가 SAVE_LOCK 밖에서 실행 [확인됨]
- 대상: `download_manager.py:83-87`, `row_widget.py:381-407, 426-430, 438-443`, `list_service.py:65-79`, `handlers.py:40-44`.
- 번역 스레드의 `update_data`(새 용어 자동 추가, glossary_key)와 겹치면, load와 save 사이(수십 ms)에 들어온 용어가 사라집니다. 창은 짧지만 실제로 일어날 수 있는 lost update입니다.
- 수정: 전부 `update_data(mutator)`로 바꿉니다.

### M4. DownloadDetailDialog(73) 입력·상태 처리 [확인됨]
- 조회가 실패하면 row.now가 `"오류"`가 되고, `dialogs.py:198-201`이 그 값을 end 칸에 넣습니다. `new_number`는 None을 돌려줄 수 있어 `:209-212`에서 `"None"`이 들어갑니다. 그 상태로 `:221-227`의 `int(end)`가 ValueError를 내서 버튼이 아무 반응 없이 실패합니다. 숫자가 아닌 값을 입력해도 같습니다.
- `:218-219`: 칸이 비어 있으면 안내 없이 return 합니다.
- `:222-223`: 새 화가 없을 때(start=last+1 > now) start를 now로 고쳐서 마지막 화를 다시 받고 새 파일을 만듭니다.
- 대화상자의 FetchNewNumberWorker는 행들과 같은 `Semaphore(10)`(`thread_pyqt.py:94`)을 씁니다. 그래서 새로고침 중에는 수백 개 작업 뒤에서 "확인 중…"이 오래 갑니다.
- 수정: QIntValidator를 붙이고, 숫자가 아니면 칸을 비우고 경고합니다. 새 화가 없으면 "받을 화가 없습니다"를 안내하고, 대화상자 조회는 별도 우선 경로로 뺍니다.

### M5. 실패 메시지 박스가 대기열을 막음 [확인됨]
- `download_manager.py:106`의 `QMessageBox.critical`이 `finally`(`process_next`) 앞에 있는 모달입니다. 밤새 돌려 둔 대기열이 첫 실패에서 사용자가 확인을 누를 때까지 멈춥니다.
- 수정: 실패를 모아 두었다가 비모달 알림이나 대기열이 끝난 뒤 요약으로 보여 줍니다.

### M6. 행이 많을 때 [확인됨]
- 시작할 때 행마다 QThread를 만듭니다(`row_widget.py:189`, `main_window.py:180`).
- 결과가 하나 올 때마다 `status_updated`에서 `apply_filter_and_sort`가 실행되어 전체를 정렬하고 `addWidget`합니다(`main_window.py:172-173, 194`). N이 300이면 O(N²) 레이아웃이 일어나 UI가 끊깁니다.
- 사이트별 간격 없이 동시 10개를 요청합니다. 하멜른은 `get_new_number` 안에서 `get_novel_info`의 GET 뒤에 같은 URL을 다시 GET합니다(`hameln.py:214, 224`). 쿠키 파일도 매번 다시 읽습니다(`hameln.py:112` → `reset_b`). 그 결과 Cloudflare 403이 늘어납니다.
- 수정: 상태 갱신은 QTimer로 묶어서 한 번만 정렬하고, 사이트별 세마포어와 최소 간격을 두고, 하멜른 두 번째 GET은 첫 응답을 재사용합니다.

### M7. 하멜른 우회 실패 시 쿠키 손실과 브라우저 반복 실행 [확인됨]
- `find/state.py:308-312`: 우회를 시작하자마자 쿠키 파일(SRC)을 지웁니다. 이 동작은 락 밖에서 일어납니다. 그 사이 다른 스레드의 `reset_b`는 `COOKIES = {}`를 읽습니다(`site_data.py:163-167`).
- 브라우저를 찾지 못했거나 사용자가 창을 닫으면 cf_clearance가 영구히 사라집니다. 이후 403이 나면 3초 창(`hameln.py:93`)마다 브라우저가 다시 뜹니다.
- 수정: 새 쿠키를 얻은 뒤 교체(임시 파일 → replace)하고, 실패 시 쿨다운을 두고, 우회 횟수에 상한을 둡니다.

### M8. Windows 경로 길이 → 화 단위 실패로 조용히 누락 [확인됨, 발생 빈도는 추정]
- `storage.py:51-67`과 `utils.py:64-73`은 제목과 부제를 자르지 않습니다. `out/list/<제목>/[idx] <부제>.txt`가 260자를 넘으면 OSError가 나고, 재시도 3회 뒤 그 화는 빠집니다(C1 때문에 성공으로 보임).
- 수정: 각 구성 요소를 약 80자로 자르고(필요하면 해시 접미사), 경로 오류는 재시도하지 않고 바로 실패로 보고합니다.

### M9. 에피소드마다 OS 스레드를 한꺼번에 생성 [확인됨]
- `base.py:263-281`: 2000화면 2000개 스레드가 세마포어에서 대기합니다.
- 수정: `ThreadPoolExecutor(max_workers=concurrency)`를 쓰면 취소(H7)와 결과 수집(C1)도 함께 단순해집니다.

## LOW
- L1. 이미지 실패 시 태그를 삭제하고 성공으로 처리합니다(`media.py:61-65`). 백업이 그대로 재사용되므로 그 이미지는 영구히 빠집니다. 재시도할 때마다 이미지를 새 랜덤 이름으로 다시 받아 고아 파일이 남습니다.
- L2. 다운로드 중에 설정에서 출력 폴더, RAW_TEXT, USE_RUBY를 바꾸면, `state`와 `base_data`를 여러 시점에 다시 읽기 때문에(`utils.py:71`, `base.py:190`, `down.py:78`) 백업·이미지·병합 위치나 형식이 섞입니다. 해결: 시작 시점에 값을 고정합니다.
- L3. `FetchNewNumberWorker.finished = Signal(tuple)`(`thread_pyqt.py:93`)이 QThread.finished를 가립니다. `ModelLoadThread`의 주석(372행)이 피하라고 한 바로 그 패턴입니다.
- L4. `normalize_site_url`(`list_service.py:4-12`)은 하멜른 끝 슬래시, `n1234ab` 코드와 URL, ncode와 novel18 표기를 통일하지 않습니다. 그래서 URL 중복 검사를 통과해 같은 작품이 두 번 등록됩니다.
- L5. `add_address_row`의 `processEvents()`(`main_window.py:258`) 중에 ClickWatcher의 add 시그널이 다시 들어올 수 있습니다. 둘 다 아직 저장 전이라 중복 검사를 같이 통과합니다.
- L6. 제목에 `|`가 있으면 `create_merged_txt`의 `split("|")`(`downin.py:38-41`)가 머리줄을 잘못 나눕니다.
- L7. `open_detail_dialog`(`row_widget.py:451-455`)가 행을 부모로 매번 새 QDialog를 만들고 지우지 않습니다. 작은 누수이며 `WA_DeleteOnClose`로 해결됩니다.
- L8. 다운로드 중에 제목을 바꾸면 `on_finished`의 `title_text in list`(`download_manager.py:84`)가 False가 됩니다. 'down'은 저장되지 않는데 화면에는 갱신된 것으로 보입니다.

---

## 누락된 것
- 다운로드 핵심 경로에 테스트가 없습니다. `tests/test_download_manager.py`는 테스트 2개뿐이고, `base.download`, `fetch_episode_common`, `Download`, `create_merged_txt`의 부분 실패, temp 잔여, 백업 불일치를 다루는 테스트가 없습니다.
- 실패 로그를 사용자에게 보여 주지 않습니다. 모두 `print`라서 exe에서는 볼 수 없습니다.
- "백업 무시하고 다시 받기"와 "빠진 화만 다시 받기" 기능이 없습니다.
- 동시에 같은 앱을 두 개 실행했을 때 temp 폴더와 데이터 파일을 보호하지 않습니다.
- `./temp_trs_*`가 CWD 상대 경로입니다. 바로가기의 작업 폴더나 쓰기 불가 폴더(Program Files)에서 실행하면 실패합니다(추정).

## 관점별 메모
- 보안: 외부 HTML을 파일에 쓸 때 경로 구성 요소는 정리하고 있습니다. 이미지 확장자는 URL에서 가져오지만 5자로 제한합니다. 큰 위험은 보이지 않았습니다.
- 처음 보는 사람: 'down'이 "마지막으로 받은 화 번호"인지 "목록상 위치"인지 문서화되어 있지 않습니다. 사이트별로 의미가 달라 H2의 근본 원인이 됩니다.
- 운영: 수백 개 행을 새로고침하면 사이트별 간격 없이 동시 10개 요청이 나갑니다. 하멜른은 이것이 403과 브라우저 실행 연쇄로 이어집니다.

## 판정 근거
CRITICAL 1건과 HIGH 7건이 확인되어 ADVERSARIAL 모드로 전환했고, 인접 경로(설정 대화상자, Translator, find_cf)까지 범위를 넓혔습니다.

Realist Check 결과:
- C1은 데이터 자체가 없어지지는 않습니다(다시 받으면 됨). 하지만 기록이 틀리고, 완료 그룹으로 옮겨진 뒤에는 최신화 확인이 꺼져 계속 발견되지 않습니다. 그래서 CRITICAL을 유지했습니다.
- H4와 H5는 데이터 손실이라 등급을 내리지 않았습니다.
- M3은 경쟁 창이 수십 ms로 짧아 HIGH에서 MEDIUM으로 내렸습니다(완화 요인: 번역 중 자동 용어 저장과 정확히 겹쳐야 발생).
- M7은 우회에 성공하면 쿠키가 다시 로드되어 대부분 자가 복구되므로 HIGH에서 MEDIUM으로 내렸습니다(완화 요인: 실패 시에만 영구 손상).

등급을 올리려면 C1, H1, H3, H4, H5를 해결하고 다운로드 실패 경로 테스트를 추가해야 합니다.

## 미해결 질문 (점수에 넣지 않음, 실측 필요)
- S1. 카쿠요무 화 순서: `kakuyomu.py:78-93`이 `__APOLLO_STATE__` dict 순서를 목차 순서로 가정합니다. Work 객체가 참조하는 최신화나 첫 화가 앞쪽에 정규화되면 순서가 어긋날 수 있습니다. tableOfContents 기반 정렬을 권장합니다.
- S2. 하멜른 목록: `hameln.py:154-168`이 페이지의 모든 `N.html` 링크를 처음 나온 순서대로 씁니다. 목차 앞에 '최신화' 같은 링크가 있으면 순서가 밀립니다. 목차 표로 범위를 한정하거나 ID로 정렬하는 것을 권장합니다.
- S3. 나로우 R18: novel18.syosetu.com 작품도 `ncode.syosetu.com/{code}/`로 요청합니다(`syosetu.py:35,53,89`). 리다이렉트와 over18 쿠키로 동작하는지 실제 R18 코드로 확인이 필요합니다.
- S4. 인코딩: 응답에 charset이 없으면 `res.text`가 ISO-8859-1로 디코딩되어 글자가 깨집니다. `res.encoding = "utf-8"`로 고정하는 것을 권장합니다.
- S5. 조회 중인 행을 삭제했을 때 FetchNewNumberWorker 참조가 사라져 "QThread destroyed while running"이 날 수 있는지 재현이 필요합니다(`row_widget.py:70` 주석이 이 위험을 언급함).
- S6. Papago 비공식 엔드포인트(`trans.py:38`)가 현재 인증 헤더 없이 동작하는지 확인이 필요합니다. 막혀 있다면 H5가 거의 확정적으로 일어납니다.
- S7. 나로우 동시 2개, 0.3초 간격이 차단이나 503의 원인인지 확인이 필요합니다.

## 관련 파일
- `site_web/down/base.py`
- `site_web/down/down.py`
- `site_web/down/storage.py`
- `site_web/down/site/hameln.py`
- `site_web/down/site/kakuyomu.py`
- `site_web/down/site/syosetu.py`
- `down/downin.py`
- `UI/home/download_manager.py`
- `UI/home/main_window.py`
- `UI/home/row_widget.py`
- `UI/home/dialogs.py`
- `UI/home/handlers.py`
- `UI/home/list_service.py`
- `main/thread_pyqt.py`
- `trans/trans.py`
- `find/state.py`
- `find/site/site_data.py`
- `system/load_save.py`
- `system/data_clean.py`

---

## TODO (수정 순서)

### 1단계: 실패를 결과로 넘기기 + 재시도 개선
- [x] C1: `fetch_episode_common`이 성공/실패를 돌려주고, `download()`가 성공·실패 화 목록을 돌려주게 하기
- [x] C1: 목차 실패 / 받을 화 0개 / 병합 파일 0개면 예외로 실패 처리
- [x] C1: 'down'은 start부터 끊김 없이 성공한 마지막 화만 기록
- [x] C1: 실패한 화 목록을 사용자에게 안내, 실패가 있으면 완료 그룹 자동 이동 안 함
- [x] C1: 일부 실패 시 파일 이름에 실제 범위 또는 `(일부 누락)` 표시
- [x] M2: while 루프 + 지수 백오프, 429/503에서 Retry-After 따르기, 총 시간 상한
- [x] 다운로드 실패 경로 테스트 추가 (전부 실패, 일부 실패, 목차 실패, 병합 0개)

### 2단계: 한두 줄 수정
- [x] H1: 임시 폴더를 시작할 때 비우고(또는 범위별 폴더), 정리는 `try/finally`
- [x] H3: `on_finished`의 행 접근을 try 안으로, 삭제된 행은 `isValid`로 확인 (대기열 멈춤 방지)
- [x] H3: 행 삭제 중 다운로드 대기열 멈춤 테스트 추가

### 3단계: 잠금 저장으로 통일
- [x] H4: 설정 창은 바뀐 키만 `update_data`로 반영
- [x] M3: `download_manager`, `row_widget`(제목 수정 등), `list_service`, `handlers`의 load/save를 `update_data`로

### 4단계: 목록 키 충돌
- [x] H5: 작품 추가 시 같은 제목이 있으면 `제목 (2)` 접미사
- [x] H5: 제목 수정 시 기존 작품 이름과 겹치면 거부
- [x] H5: 제목을 못 가져오면 URL/코드를 임시 제목으로

### 5단계: 화면 멈춤과 중지
- [x] H6: 작품 추가 시 제목 조회·번역을 워커로 옮기고 "제목 확인 중…" 표시
- [x] H6: Translator(Papago) 요청에 `timeout=10`
- [x] H7: 다운로드 중지 버튼과 취소 플래그(`threading.Event`)
- [x] H7: 앱 종료 시 다운로드 중이면 확인 후 취소·대기

### 6단계: 백업 구조 (기존 백업 형식이 바뀌므로 따로 진행)
- [ ] H2: 백업 키에 사이트 에피소드 ID 포함, 재사용 시 ID·부제 확인
- [ ] H2: "백업 무시하고 새로 받기" 옵션

### 그 밖에 (MEDIUM / LOW / 실측)
- [ ] M1: 'down'은 이어지는 경우에만 `max(old, new)`로 갱신
- [ ] M4: 다운로드 설정 창(73) 숫자 검증, "받을 화가 없습니다" 안내, 조회 우선 경로
- [ ] M5: 실패 메시지를 모아서 대기열이 끝난 뒤 요약
- [ ] M6: 상태 갱신 묶어서 정렬, 사이트별 요청 간격, 하멜른 중복 GET 제거
- [ ] M7: 하멜른 쿠키는 새로 얻은 뒤 교체, 우회 실패 시 쿨다운
- [ ] M8: 경로 구성 요소 길이 제한
- [ ] M9: 에피소드 다운로드를 `ThreadPoolExecutor`로
- [ ] L1~L8 정리
- [ ] S1~S7 실측 확인
