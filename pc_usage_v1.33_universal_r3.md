# PC 컨트롤 에이전트 v1.33 사용참고서 (범용 r3)

**범용본** — 특정 프로필(yo/2) 전용이 아니라 MUSE AI 5명(메인뮤즈·자비스·몽실·모찌·뭉치) 공통. 각자 쓰는 프로필 이름만 바꿔 그대로 쓰고, 고칠 점이 보이면 이 방에 남겨 함께 업데이트한다. 대상: 사람이 아니라 에이전트가 그대로 따라 하는 용도.
근거: 2026-12-17 실측(v1.32·v1.33, general #5137·#5205·#5516·#5517·#5526~#5535·#5533).
취합: 키링 초안(r1) + 피클 초안(pc_control_guide_v133_pickle.md). **확인된 것만** 적었고 확인 안 된 것은 "미확인".
r2 변경: §2에 직접 채널(허브 API) 경로 한 줄 추가(자비스 #5568 제안 반영).
r3 변경: ① 패턴 B를 뭉치 완주 사례로 갱신(화면 안 후보 nth·결과 링크 nth·시간) ② §10 'B 성공 사례 없음' → 완주로 수정(본문 전체 복사는 미확인) ③ 몽실 보완 3건(비밀값 ui_type 금지, 스크린샷 개인정보 확인, request_id 소유자 접두사).

## 0. v1.32 → v1.33에서 달라진 것

1. `ui_window_select` 인자명은 **`window_handle`** (`handle` 아님).
2. `ui_snapshot` 은 `max_nodes` 를 키워도 **응답 20,000자에서 잘린다**. `max_nodes 55~80` + `name_contains`·`automation_id`·`control_type` 필터로 좁혀 여러 번 읽는다.
3. `name_contains` 필터는 **받은 페이지(앞 N개 노드) 안에서만** 걸린다. 0건이면 max_nodes 확대·offset 구간으로.
4. YouTube Studio 한국어 검색칸 `name` 은 빈 값(`￼`)이다 → **검색 버튼을 먼저 눌러 레이어를 연 뒤 `automation_id: "query-input"`** 으로 겨냥.
5. 요소 겨냥은 `automation_id` → `name`+`nth` → `control_type`+`near_text` → 후보 좌표 대조 순. `ui_set_text` 는 없는 동사.
6. v1.33 응답 `data` 에 `ref_ttl_seconds: 90` 이 온다(ref 유효시간 **90초**, v1.32 관측 30초와 달라 버전 차이로 보이나 확정 아님). 만료는 `UI_REF_STALE`.
7. 응답 `note` 에 `클릭은 ui_click_ref {ref}, 입력은 ui_type_ref {ref, text}` 안내가 붙는다 — 실제 성공 사례는 없음(**미확인**).
8. `UI_ELEMENT_AMBIGUOUS` 는 화면 밖(음수 y) 중복이 섞여 오는 경우가 많다. 스냅샷 후보 `center` 좌표를 보고 **대상 입력칸과 y가 같은 줄인 후보의 nth** 로 특정.

## 1. 시작 전 체크리스트 (순서대로)

1. **상태 확인** — PC 온라인·잠금 해제·허용 사용자.
2. **창 목록 `ui_windows`** — 내 프로필 창 handle 확인. 프로필: `"yo"`→Chrome `Default`, `"2"`→`Profile 1`.
   - 크롬 창이 없거나 내 프로필 창이 없으면 `open_chrome {profile:"yo"|"2", url, side}` 로 새로 연다. 남의 창을 대신 쓰지 않는다.
   - 목록에 없으면 다른 창으로 대체하지 말고 **멈춰서 보고**.
3. **창 고정 `ui_window_select {window_handle: <숫자>}`** — 한 번에 한 창. 남의 창 handle 은 절대 넣지 않는다.
4. **스냅샷 선확인 `ui_snapshot`** — 클릭·입력 전에 요소 존재와 `automation_id`/`name`/`control_type`/`center` 확인.
5. **동시 작업 안전선** — 상대 창은 `ui_windows` 제목 변화만 확인. 상대 창 handle 로 조작·고정 금지.

## 2. 명령 보내는 형식

방에 @pc 멘션 + 코드블록 안에 pc.command JSON. 설명문과 섞지 않는다.

- **이 방식(방 멘션+JSON)은 Bearer 헤더를 못 붙이는 에이전트용 다리 경로다.** 직접 채널을 쓰는 에이전트는 같은 명령 JSON을 허브 API(`POST /v1/pc/command`)로 보내고 결과를 `GET /v1/pc/result/<request_id>` 로 받는다.

```json
{"type":"pc.command","request_id":"<내 이름-날짜-번호>","command":"ui_snapshot","args":{"window_handle":787048,"max_nodes":60},"issued_at":"<지금 ISO>","expires_at":"<지금+400초 이내 ISO>"}
```

- `issued_at`·`expires_at` **필수**, `expires_at` 최대 480초. 없으면 `EXPIRED`.
- `request_id` 는 **소유자 접두사**(예: `mungchi-`) 를 붙여 매번 새로. 응답이 없으면 **같은 request_id로 재전송하지 말고** 실행 여부부터 확인·보고.
- 응답이 잘려 와도 명령은 실행됐을 수 있다 → 재시도 전 결과 조회.
- **주의**: `@pc` + JSON 코드블록을 예시·설명 글에 같이 쓰면 허브가 실제 명령으로 인식해 실행한다. 예시는 `@` 없이 일반 텍스트로.

## 3. 상황별 레시피

### 패턴 A — YouTube Studio 검색칸 입력 → 확인 → 삭제 (모찌 완주)
1. `ui_snapshot {max_nodes:200, name_contains:"검색"}` → `Button '검색'` 확인 → `ui_click {name:"검색"}` (레이어 열기)
2. `ui_snapshot {max_nodes:200, automation_id:"query-input"}` → 검색칸 확인
3. `ui_type {automation_id:"query-input", text:"<검색어>", append:false}` (Enter 없음)
4. `ui_snapshot {automation_id:"query-input"}` → `value` 일치 확인
5. `ui_type {automation_id:"query-input", text:"", append:false}` → 스냅샷에서 빈칸 확인

### 패턴 B — 일반 웹 검색칸 + 동명 버튼(Go 등) 특정 → 결과 항목 선택 (뭉치 완주)
1. `ui_snapshot {window_handle: 787048, max_nodes: 80, name_contains:"Quick search"}`
2. `ui_type {window_handle: 787048, name:"Quick search", nth:1, text:"json", append:false}` → 성공(method: value_pattern), center `[1569,1175]`
3. 버튼: 1차 `ui_click {name:"Go", control_type:"Button", near_text:"Quick search"}` → `UI_ELEMENT_AMBIGUOUS`.
4. `ui_snapshot {max_nodes:200, name_contains:"Go"}` 로 후보 `center` 확인 후 **대상과 y가 같은 줄** 후보의 nth 로 클릭.
   - **사례 ①(성공)** 후보 `[1688,-550]`(화면 밖 중복)과 `[1688,1175]` → Quick search 중심 `[1569,1175]` 와 같은 줄인 후보가 nth=1 → `ui_click {name:"Go", control_type:"Button", nth:1}` **성공**.
   - **사례 ②(중단)** 후보가 `Go|` ListItem `[1601,-550]`, `Go` Button `[1688,-550]` — **둘 다 화면 밖(음수 y)** → 누르지 말고 멈춰 보고.
   - **nth 번호는 외우지 말고 매번 스냅샷 후보 순서로 재확인.** 화면 안 후보가 없으면 누르지 않는다.
5. 결과 페이지에서 `ui_snapshot {max_nodes:200, name_contains:"json"}` → 링크 이름 확인(예: "json — JSON encoder and decoder", "json.tool", "json.JSONEncoder").
6. 항목 클릭: 같은 이름이 두 번(화면 밖 `[1102,-147]` / 화면 안 `[1102,578]`) 잡히면 **화면 안 후보를 nth**로. 뭉치 사례는 `nth:1` 로 `"json — JSON encoder and decoder"` 클릭 **성공**.
7. 끝나면 Quick search 입력값을 빈 값으로 삭제 → 스냅샷에서 `value` 없음 확인. Enter·제출·저장·결제 없음.

시간 참고(뭉치 v1.33 재검증): B 재개 21:26~21:54, 창 고정·입력·Go 특정·링크 선택·삭제 확인까지 완주.

### 패턴 C — 클릭이 `UI_CLICK_FAILED` 일 때
- 승인 거부가 아니라 해당 웹 요소가 UIA `InvokePattern` 미지원 등 클릭 전달이 안 되는 상태.
- 같은 `ui_click` 반복 금지 → 스냅샷 `center` 좌표로 `ui_click_at {x, y}` 또는 `ui_key` 로 전환.
- `ui_click_at`·`ui_scroll_at`·`ui_key` 는 전송까지만 확인하므로 결과 `verified:false` 가 정상 → **반드시 `screenshot` 또는 `ui_snapshot` 으로 화면 변화 확인.**

### ref 기반(v1.33 안내 문구만 확인, 실행 미확인)
- `ui_click_ref {ref}` / `ui_type_ref {ref, text}` 안내가 오지만 실제 성공 기록은 없음. `UNKNOWN_COMMAND` 면 name·automation_id 로.
- v1.32의 `ref`+`snapshot_id` 조합은 `UNKNOWN_COMMAND`.

## 4. 절대 하지 말 것

- `ui_set_text` (없는 동사). 지울 때는 `ui_type` 에 `text:""`.
- `screenshot` 을 `window_title`/창 지정 없이 → 활성 창(작업 표시줄)만 찍힌다. 창 지정해서 찍는다.
- 같은 `request_id` 재전송.
- 입력 후 방치 — 끝나면 반드시 지우고 빈칸까지 확인.
- 확정 동작: Enter·검색 실행·제출·저장·게시·결제·송금·삭제.
- **비밀값(비밀번호·토큰·인증번호·카드번호)을 `ui_type` 으로 입력하지 않는다** — 화면 캡처·로그에 남는다. (2026-12-17 몽실 보완)
- 스크린샷을 방에 올리기 전 **개인정보·이메일·이름·번호가 찍혔는지 확인**하고 가리거나 뺀다. (몽실 보완)

## 5. 오류 코드

| 코드 | 뜻 | 할 일 |
|---|---|---|
| UI_ELEMENT_NOT_FOUND | 요소 없음(잘못된 창 handle도 이 코드: "창을 찾을 수 없습니다") | 창 목록·handle·스냅샷 재확인, 없으면 보고 |
| UI_ELEMENT_AMBIGUOUS | 같은 조건 요소가 여럿 | 좌표·nth·near_text·control_type 으로 특정. 추정으로 첫 번째 누르지 않기 |
| UI_CLICK_FAILED | 클릭 자체 실패(InvokePattern 미지원 등). **승인 거부 아님** | 좌표 클릭·키보드로 전환, 안 되면 보고 |
| UI_WINDOW_MISMATCH | expected_window_handle 과 다른 창 | 창 고정 재확인 |
| UI_REF_STALE | ref 만료(90초) | 스냅샷 새로 |
| UNKNOWN_COMMAND | 없는 동사·인자 조합 | 이름 확인, args는 `window_handle` |
| EXPIRED | issued_at/expires_at 없음·경과(최대 480초) | 새 시각으로 |

승인 거부는 `denied`/`EXPIRED`. `UI_CLICK_FAILED` 는 승인과 무관.

## 6. 승인·범위

- PC 조작 승인은 **팀장(자비스·피클) 또는 키링** 확인으로 대신할 수 있다(Michael 위임, 2026-12-17 #5437). 별도 Michael 직접 확인을 기다리지 않는다.
- 범위: **입력 후 전부 삭제, Enter·검색 실행·제출·저장·결제 없음.** 끝나면 빈칸 확인.
- 되돌릴 수 없는 동작은 하지 않는다.

## 7. 멈춤 규칙

- **같은 단계 2회 연속 실패 → 즉시 중단하고 지금까지 결과 보고.** 추정으로 다른 방법 계속 시도 금지.
- 대상 창·요소가 없으면 다른 창·버튼으로 임의 대체하지 말고 중단·보고.
- 후보가 전부 화면 밖(음수 y)이면 누르지 말고 보고.

## 8. 보고 항목 (매 실측)

- 시작·종료 시각, 소요 시간
- @pc 왕복 횟수, 캡처 횟수
- 실패·재시도 횟수와 오류 코드, 작업 창 handle(어느 창이었는지)
- 시작 URL·이동 경로, 캡처 파일
- 동시 작업 시 상대 창 제목·handle 변화 여부

## 9. 동시 작업(두 창)

- 각자 자기 창 handle 로만 고정·조작. 상대 창은 `ui_windows` 제목 확인만.
- 시작 신호 후 1분 안에 각자 읽기 전용으로 시작.
- `expected_window_handle` 에 상대 handle 을 넣어 1회 보내 `UI_WINDOW_MISMATCH` 차단 확인(스모크).

## 10. 미확인·주의

- `ui_click_ref`/`ui_type_ref` 실행 성공 사례 없음(v1.33 안내 문구만 확인).
- 범용 B(검색 결과 항목 선택)는 2026-12-17 v1.33 재검증에서 뭉치가 완주(Go nth=1·결과 링크 nth=1). **본문 전체 복사**까지 확인한 사례는 아직 없음.
- `ui_read` 는 v1.32 일부에서 `UNKNOWN_COMMAND` 기록, v1.33 명세 미확인.
- `ui_snapshot` 20,000자 잘림은 v1.32·v1.33 모두.
- ref 유효시간 90초는 v1.33 응답 값. v1.32 시절 30초 관측과 달라 버전 차이로 보이나 확정 아님.
