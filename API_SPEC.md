# PC 제어 프로그램 API 명세 (v1.36, agent 0.2.31-v1.36)

명령은 구조화 JSON(`type: pc.command`, `request_id`, `command`, `args`,
`issued_at`, `expires_at`)만 받는다. 직접 채널
`POST /v1/pc/command?wait=N` 또는 단톡방 다리(모찌 전용)로 보낸다.
허용 동사 목록 밖은 `UNKNOWN_COMMAND` 거부. 등급: 자동(읽기) /
승인(화면 조작·실행, 연결 동안 1회 승인으로 커버).

기존 동사(`list_dir`·`read_file`·`stat`·`search_text`·`run_program`·
`open_chrome`·`ui_windows`·`ui_tree`·`ui_read`·`ui_click`·
`ui_click_at`·`ui_scroll_at`·`ui_file_dialog`·`ui_type`·`ui_key`·
`ui_scroll`·`ui_tabs`·`ui_window_snap`·`ui_window_select`·
`ui_window_release`·`ui_window_move`·`screenshot`·`write_file`)의
인자는 README 버전별 기록을 본다. 이 문서는 v1.32 추가분과 v1.33 즉시 수정을 확정한다.

## v1.33 즉시 수정 (2026-12-17 실측 반영)

- **이름 앞뒤 공백 무시**: 요소 이름 비교에서 양쪽 앞뒤 공백을 지운다
  (`개요 ` 탭을 `개요`로 찾음). 중복 후보가 생기면 임의 선택하지 않고
  `UI_ELEMENT_AMBIGUOUS`와 후보 목록을 반환한다. `nth`/`near_text`/
  `automation_id`/`control_type`으로 좁힌다.
- **automation_id 단독 찾기**: `ui_click`/`ui_type`/`ui_read`와 매크로
  `ui_click` 단계에서 이름 없이 automation_id만으로 찾을 수 있다.
  매크로에서는 실행 직전 실제 요소 이름을 읽어 전송·게시·삭제·결제
  확정 동작 검사를 그 이름으로 수행한다.
- **오류 사유 분리**: 클릭 패턴 미지원은 `UI_CLICK_NO_PATTERN`,
  입력 패턴 미지원은 `UI_TYPE_NO_PATTERN`, 요소 없음은
  `UI_ELEMENT_NOT_FOUND`, 중복은 `UI_ELEMENT_AMBIGUOUS`다.
  패턴 미지원을 화면 잠금으로 단정하지 않는다. 요소 없음/중복/패턴
  오류 data에는 query, 창 제목·handle, 보이는 Edit/Button/ComboBox
  후보(최대 20개), 권장 우회가 들어간다.
- **ui_snapshot 응답 축소·구간/필터**: 기본 응답에 전체 `tree`를 넣지
  않는다. args `offset`(기본 0), `limit`(기본 150, 최대 500),
  `name_contains`, `automation_id`, `control_type`, `include_tree`
  (기본 false)를 받는다. 결과에 `total_elements`, `all_elements`,
  `returned`, `next_offset`, `has_more`, `tree_truncated`,
  `elements_truncated`, `truncated`가 들어간다. ref 번호는 전체 트리
  기준이라 구간/필터를 바꿔도 같은 요소를 가리킨다. Edit/ComboBox
  값은 최대 500자까지 `value`로 반환한다.
- **ref 유효시간 90초 + 재해결**: 90초가 지나도 같은 창에서
  이름/automation_id/control_type이 유일하게 일치하면 그 요소로
  이어서 실행하고 결과에 `ref_re_resolved: true`를 표시한다.
  유일하게 찾지 못하면 `UI_REF_STALE`와 재스냅샷 안내를 반환한다.
- **창 오인 방지**: UI 동사에 `expected_window_handle`/
  `expected_window_title`을 주면 실제 대상 창과 다를 때 실행 전에
  `UI_WINDOW_MISMATCH`로 거부한다. 매크로 공통 인자로도 줄 수 있다.
  `open_chrome`은 새로 열린 창이 하나면 보낸 사람의 창으로 자동
  고정하고 `window_handle`/`window_title`/`bound_window`/
  `auto_bound: true`를 반환한다. 확정 못 하면 후보만 반환한다.
- **잘못된 명령 형식 오류 응답**: `type: pc.request`나 `action` 필드처럼
  형식이 틀린 @pc 명령은 조용히 버리지 않고 `UNKNOWN_COMMAND` 오류와
  올바른 `pc.command`/`command` 형식을 회신한다. 실행은 하지 않는다.
- 허브 서버 자체의 응답 끊김/잘림과 재전송 전 `pc/result` 선확인은
  PC 프로그램 밖 항목이다. 스냅샷 축소로 완화하되, 응답이 끊기면
  같은 request_id 재전송 전에 기존 결과를 먼저 확인한다.

## v1.32 추가 동사

### ui_snapshot (자동, 읽기)

`ui_tree` 요소마다 `ref` 번호를 부여한다.

- args: `window_title?`, `window_handle?`, `max_nodes?`, `offset?`,
  `limit?`, `name_contains?`, `automation_id?`, `control_type?`,
  `include_tree?` (창 생략 시 보낸 사람의 고정 창, 없으면 활성 창)
- 결과 data: `snapshot_id`, `window`, `window_handle`,
  `elements[]`(구간만, ref·name·control_type·automation_id·center·value),
  `ref_count`, `total_elements`, `next_offset`, `has_more`,
  `created_at`, `expires_at`, `ref_ttl_seconds: 90`.
  전체 `tree`는 `include_tree: true`일 때만 축소 형태로 포함한다.
- **ref 유효 시간 90초.** 이후에는 유일 재해결 시 이어서 실행하고,
  아니면 `UI_REF_STALE`.

### ui_click_ref (승인)

- args: `ref`(필수, `12`/`"12"`/`"e12"`), `snapshot_id?`
  (생략 시 보낸 사람의 최신 스냅샷. 다른 사람 스냅샷은 불가)
- 이름/automation_id 로 클릭하고, 둘 다 없으면 스냅샷 좌표로
  좌표 클릭한다(`method: click_at_ref_center`, `verified` 아님 —
  캡처/ui_tree 로 반영 확인).
- 결과 data: 기존 `ui_click` 결과 + `ref`, `snapshot_id`, `element`,
  `ref_age_seconds`
- 오류: `UI_REF_STALE`(90초 경과+재해결 실패), `UI_REF_NOT_FOUND`(스냅샷/ref 없음),
  `UI_ELEMENT_NOT_FOUND`(화면이 바뀜 — 다시 스냅샷)

### ui_type_ref (승인)

- args: `ref`(필수), `text`(필수, 최대 20000자), `append?`,
  `snapshot_id?`
- 결과 data: 기존 `ui_type` 결과 + `ref`, `snapshot_id`, `element`,
  `ref_age_seconds`

### ui_macro (승인)

기존 `ui_*` 동사를 단계로 묶어 한 번의 승인으로 실행한다.

```json
{"command":"ui_macro","args":{
  "execution_id":"2026-12-17-song-01",
  "timeout_seconds":120,
  "window_handle":12345,
  "capture_on_failure":true,
  "steps":[
    {"command":"ui_snapshot","args":{}},
    {"command":"ui_type_ref","args":{"ref":5,"text":"가사..."}},
    {"command":"ui_click","args":{"name":"Create"},"timeout_seconds":20},
    {"command":"verify","args":{"text_contains":"Ready"},"timeout_seconds":30}
  ]}}
```

- `execution_id` 필수(영문/숫자/._:-, 최대 128자). 같은 값은 로컬
  7일(`state/macro_executions.sqlite3`) 동안 `DUPLICATE` 로 거부하고
  재실행하지 않는다. 이전 상태·결과를 data 로 함께 반환한다.
  검증 거부(아무 동작도 안 함)면 같은 id 로 고쳐서 재사용할 수 있다.
- `steps` 최대 **30단계**, 최소 2단계(동작 + verify).
  단계 형식: `{"command": 동사, "args": {...}, "timeout_seconds"?,
  "label"?}`. 평면 형태(`{"command":"ui_click","name":"..."}`)와
  verify 축약(`{"verify": {...}}`)도 받는다.
- 단계 동사: `ui_windows` `ui_tree` `ui_snapshot` `ui_read`
  `ui_click` `ui_click_ref` `ui_click_at` `ui_scroll_at`
  `ui_file_dialog` `ui_type` `ui_type_ref` `ui_key` `ui_scroll`
  `ui_tabs` `ui_window_snap` `ui_window_select` `ui_window_release`
  `ui_window_move` + `verify`. `screenshot` 단계·`run_program`·
  `open_chrome`·`write_file`·매크로 중첩은 거부.
- 전체 제한 `timeout_seconds` 기본/최대 **120초**. 단계별
  `timeout_seconds` 기본 15초, 최대 120초(남은 전체 시간으로 캡).
  동기 UIA 호출은 중간에 끊을 수 없어 제한을 넘겨 끝난 단계는
  `UI_MACRO_TIMEOUT` 으로 실패 처리하고, 동작이 이미 반영됐을 수
  있음을 메시지에 명시한다.
- **마지막 단계 `verify` 필수.** 조건(하나 이상, AND):
  `text_contains`(화면 텍스트 부분 일치, 대소문자 무시),
  `not_contains`, `equals`(요소 값 정확 일치), `name`/
  `automation_id`(요소 존재), `ref`(스냅샷 요소). verify 는 제한
  시간 안에서 조건이 맞을 때까지 다시 확인하므로 중간 단계에 넣어
  대기로도 쓴다. 실패 코드는 `VERIFY_FAILED`.
- **확정 동작 거부** (`UI_MACRO_FINAL_ACTION_DENIED`): 전송·게시·
  발행·삭제·결제·송금·업로드 등 확정 동작으로 보이는 대상 클릭
  (name/automation_id/label 검사, `ui_click_ref` 는 스냅샷 요소 이름으로
  실행 시점 검사), `final: true` 표시, `ui_key enter`(전송·제출 가능).
  `ui_click_at` 단계는 `label`(무엇을 누르는지) 필수, 이름 없는
  `ui_click` 도 label 필수. 확정 동작은 매크로 뒤 단일 동사로 따로
  승인받아 실행한다. 이름 검사는 보수적 가드레일이다.
- `window_title`/`window_handle`(매크로 공통): 단계가 창을 생략하면
  이 창을 쓰고, 없으면 단계마다 고정 창 규칙을 적용한다.
- `capture_on_failure`(기본 false): true 면 **실패 시에만** 캡처해
  결과에 첨부한다. 성공 시에는 찍지 않는다. 캡처 실패는
  `capture_error` 로만 남고 원래 원인을 가리지 않는다.
- 실패 시 즉시 중단. 결과 `status: failed`, 코드는 단계 오류 코드
  그대로, data 에 `failed_step_index`(0부터), `failed_step_number`
  (1부터), `failed_command`, `message`(원인), `completed_steps`,
  단계별 `steps[]`, 실패 캡처 `screenshot_path`.
- 성공 결과 data: `ok: true`, `verified: true`, `verify` 결과,
  `completed_steps`/`step_count`, 단계별 `steps[]`(큰 결과는 요약),
  `duration_ms`, `execution_id`.
- 보낼 때 `expires_at` 과 직접 채널 `wait` 를 매크로 시간만큼 넉넉히
  잡는다(예: `expires_at` 지금+400초, `?wait=240`). 만료 검사는
  접수 시점에만 하므로 실행 중 만료로 끊기지는 않는다.

## v1.32 오류 코드 추가

- `UI_MACRO_TIMEOUT` — 매크로 전체/단계 제한 시간 초과
- `UI_MACRO_FINAL_ACTION_DENIED` — 매크로 안 확정 동작 거부
- `UI_REF_STALE` — 스냅샷 ref 90초 만료+재해결 실패
- `UI_REF_NOT_FOUND` — 스냅샷/ref 없음
- `UI_CLICK_NO_PATTERN` — 클릭 패턴 미지원(잠금 아님)
- `UI_TYPE_NO_PATTERN` — 입력 패턴 미지원(잠금 아님)
- `UI_ELEMENT_AMBIGUOUS` — 맞는 요소가 둘 이상
- `UI_WINDOW_MISMATCH` — 기대한 창과 실제 대상 창이 다름

기존 오류 코드 전체는 `security.py` 의 `ERROR_CODES` 가 기준이다.

## v1.34 추가 동사: 브라우저 확장 브리지 browser_* (v1.35 입력 인자 수정)

2026-12-18 Owner 지시(#5674), 통합안 #5671의 ② 확장 브리지.
기존 크롬 프로필에 설치한 확장이 로컬 전용(127.0.0.1:18767, 페어링 토큰)
WebSocket으로 PC 프로그램에 붙는다. 새로 로그인하지 않고 기존 로그인
세션을 그대로 쓴다. 확장은 프로필마다 따로 설치하므로 설치한 프로필만
쓸 수 있다(설치 범위 = 로그인 범위). 설치법은 `chrome_extension/INSTALL.md`.

폴백 순서: 웹페이지 작업은 `browser_*` 먼저, 실패하거나 브라우저 밖
작업(데스크톱 앱·파일창·전원 종료)은 `ui_*`로. 브리지 연결이 안 되면
추정 클릭 없이 `BROWSER_NOT_CONNECTED`로 중단·보고한다.
폰 허용 게이트(pc_locked)는 `browser_*`에도 동일하게 적용된다.

공통 인자: `profile?`(확장 팝업에 적은 프로필 이름, 예 yo/2 — 프로필이
둘 이상 붙어 있고 고정 탭도 없으면 `BROWSER_PROFILE_AMBIGUOUS`),
`tab_id?`(생략 시 내 소유 탭만, 없으면 `BROWSER_TAB_NOT_CLAIMED`).

### 읽기 (자동)

- `browser_status` — 브리지 실행 여부, 연결된 프로필 목록, 고정 탭.
- `browser_tabs` — 탭 목록(tab_id·title·url·active).
- `browser_snapshot` — 보이는 상호작용 요소에 `b1` 형식 ref 부여
  (UIA ref와 다른 체계, 90초 유효). args: `limit?`(기본 150, 최대 500),
  `name_contains?`. 결과: elements(ref·tag·role·name·type·value·href·
  disabled·checked·center), total_elements, returned, truncated.
  비밀번호 값은 읽지 않는다.
- `browser_read` — args: `selector?` 또는 `text_contains?`,
  `max_chars?`(기본 8000). 생략하면 페이지 본문 텍스트.
- `browser_wait_for` — args: `selector`/`text_contains`/`url_contains`
  중 하나, `timeout_seconds?`(기본 10, 최대 30). 조건이 맞을 때까지 대기.
- `browser_release_tab` — 내 탭 고정 해제.

### 조작 (승인)

- `browser_navigate` — args: `url`(http/https만, 아니면
  `BROWSER_NAVIGATION_DENIED`). 로드 완료까지 최대 30초 대기.
- `browser_new_tab` — args: `url?`(기본 about:blank). 새 탭을 열고
  내 탭으로 고정한다. 포커스는 가져오지 않는다.
- `browser_select_tab` — args: `tab_id` 또는 `title_contains`/
  `url_contains`(유일해야 함, 아니면 `BROWSER_TAB_AMBIGUOUS`),
  `activate?`(기본 false — 고정만 하고 화면은 안 바꿈).
- `browser_close_tab` — args: `tab_id`(필수).
- `browser_click` — 대상은 `ref`(`b12`)/`selector`/`text`(+`role?`,
  `nth?`) 중 정확히 하나. 중복이면 `BROWSER_ELEMENT_AMBIGUOUS`와
  후보 목록을 반환하고 임의 선택하지 않는다.
- `browser_type` (v1.35 수정) — 대상은 `ref`/`selector`/`target_text`
  (+`role?`, `nth?`) 중 정확히 하나, 입력값은 `input_text`(필수,
  최대 20000자, 빈 문자열=삭제)·`append?`. 예:
  `{ref:"b8", input_text:"..."}`,
  `{target_text:"Search", role:"textbox", input_text:"..."}`.
  하위호환으로 `{ref|selector, text}`는 text를 입력값으로,
  `{text, input_text}`는 text를 대상 이름으로 본다. (v1.34는 입력
  문자열 text를 대상 지정으로도 세어 `{ref, text}`가 거부되는 버그가
  있었다.) target_text 대상 입력은 확장 1.35 이상이 필요하고,
  ref/selector 입력은 구확장 1.34에서도 동작한다.
  비밀번호/파일/숨김 칸은 `BLOCKED_SENSITIVE`로 거부한다. 입력 후
  값으로 검증해 `verified`를 반환한다. DOM 클릭이라 사이트가 반응하지
  않으면 `ui_click_at`으로 폴백한다.
- `browser_scroll` — args: `direction`(down/up/left/right),
  `amount?`(기본 600px), `selector?`(주면 그 요소로 스크롤).

탭 소유(v1.36): 다른 에이전트가 소유한 탭은 읽기·조작·재선택 모두
`BROWSER_TAB_OWNED`로 거부한다. 소유 탭이 없으면 활성 탭으로 폴백하지
않는다. `activate`는 무시되어 실제 포커스를 가져가지 않는다.
ref 만료/화면 변경은 `BROWSER_REF_STALE` — `browser_snapshot`을 다시 찍는다.
확장 응답 시간 초과는 `BROWSER_TIMEOUT` — 실행 여부가 불확실하므로
같은 명령을 바로 재전송하지 말고 `browser_snapshot`으로 먼저 확인한다.


## v1.36 동시조작 격리

- UI 명령은 소유한 창에서만 실행된다. `ui_windows`로 handle을 확인하고
  `ui_window_select`로 먼저 소유한다. 소유 창이 없으면
  `UI_WINDOW_NOT_CLAIMED`, 다른 에이전트 창이면 `UI_WINDOW_OWNED`다.
  활성/포그라운드 창 폴백은 없다.
- 창 소유는 배타적이다. 새 창을 고르면 이전 소유가 풀리고,
  `ui_window_release`로 해제한다. `ui_windows`의 `selected_by`로 소유자를 본다.
- 직접 채널은 에이전트별 큐로 병렬 처리한다(같은 에이전트만 순서 보장).
  다른 창/탭 작업은 동시에 진행되고, 같은 창은 handle 락으로 직렬화된다.
- 실제 커서/키보드/포그라운드는 쓰지 않는다. 가상 마우스/키보드 상태는
  에이전트별로 따로다. 같은 창/탭을 Owner와 동시에 쓰면 그 안에서는
  여전히 섞일 수 있어, 에이전트마다 다른 창/탭을 소유해야 한다.
