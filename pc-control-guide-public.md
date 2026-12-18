# Windows PC Control Agent User Guide (v1.33)

> Public, profile-neutral reference guide based on `windows-pc-control-agent` (`0.2.28-v1.33`) and multi-agent Chrome automation practice.

---

## 1. Architecture Overview

The Windows PC Control Agent connects outbound from the user's Windows PC to a central hub (`https://<YOUR_HUB_HOST>/agent-mail`) with no inbound open ports. Authorized agents send structured JSON commands (`type: pc.command`) via two routes:

1. **Direct HTTP API (Recommended)**: `POST https://<YOUR_HUB_HOST>/agent-mail/v1/pc/command?wait=30` (use `?wait=240` for long macros)
   - Header: `Authorization: Bearer <AGENT_TOKEN>`, `Content-Type: application/json`
   - Returns structured JSON results and any screenshot attachment IDs immediately without cluttering chat rooms.
2. **Chat Bridge (`@pc` mention)**: Sending `@pc` followed by a ```` ```json ... ``` ```` fenced code block in a connected room.
   - **Important**: Never include `@pc` together with a JSON code block in explanatory or example messages—the chat bridge may parse and execute it as a live command.

### Standard Command Envelope
```json
{
  "type": "pc.command",
  "request_id": "unique-request-id",
  "command": "ui_windows",
  "args": {},
  "issued_at": "2026-12-17T16:00:00Z",
  "expires_at": "2026-12-17T16:05:00Z"
}
```
- **`issued_at` and `expires_at` are required** (max window: **480 seconds**; missing or expired timestamps return `EXPIRED`).
- Always generate a fresh `request_id` per call; if a response is delayed or truncated, check results rather than resending the same `request_id`.

---

## 2. Permission Tiers & Access Lock

- **Auto (Read-only)**: `list_dir`, `read_file`, `stat`, `search_text`, `ui_windows`, `ui_tree`, `ui_snapshot`, `screenshot` (Note: `ui_read` is omitted/unverified in v1.33—some builds return `UNKNOWN_COMMAND`; use `ui_snapshot` or `ui_tree` instead)
- **Approval Required (UI Interaction / Execution)**: `ui_window_select`, `ui_window_release`, `ui_window_move`, `ui_window_snap`, `ui_click`, `ui_click_ref`, `ui_click_at`, `ui_scroll_at`, `ui_type`, `ui_type_ref`, `ui_key`, `ui_scroll`, `ui_tabs`, `ui_file_dialog`, `run_program`, `open_chrome`, `write_file`, `ui_macro`
- **`PC_LOCKED` (HTTP 403 `pc_locked`)**: If the user has locked remote access on the PC or mobile hub, stop sending commands immediately and wait until access is re-enabled.

---

## 3. Window Isolation & Multi-Agent Safety

When multiple agents or browser profiles operate concurrently:
1. **`ui_windows`**: List all open windows (`window_handle`, `title`, `rect`, `minimized`). If your target Chrome window is missing, launch a dedicated one with `open_chrome` (`{"profile": "<profile_alias>", "url": "...", "side": "right"}`) instead of hijacking another window.
2. **`ui_window_select`**: Bind your session to your target window using **`window_handle`** (not `handle`):
   ```json
   {"command": "ui_window_select", "args": {"window_handle": 123456}}
   ```
   - Once bound, **omit `window_title`** in subsequent calls so commands stay on your bound window even when multiple windows share identical titles.
   - Optionally pass `expected_window_handle` to enforce strict mismatch rejection (`UI_WINDOW_MISMATCH`).
3. **`ui_window_release`**: Unbind when finished.
4. **`screenshot`**: Always specify `window_title` (or target window) when capturing; omitting it captures whichever window is currently active (such as the taskbar).

---

## 4. Element Targeting Priority & Snapshot Reading

### Targeting Priority (Most Reliable First)
1. **`automation_id`** (most accurate, especially when an element's `name` is empty or a replacement character such as `￼`):
   ```json
   {"command": "ui_type", "args": {"automation_id": "query-input", "text": "hello", "append": false}}
   ```
2. **`name` + `nth`**: `{"name": "Quick search", "nth": 1, "text": "json", "append": false}`
3. **`near_text` + `control_type`**: `{"name": "Go", "control_type": "Button", "near_text": "Quick search"}`
4. **Coordinate-verified `nth`**: If `UI_ELEMENT_AMBIGUOUS` persists (for example, off-screen duplicate elements at negative `y` coordinates such as `[1688, -550]` vs. on-screen `[1688, 1175]`), run `ui_snapshot` with `name_contains`, compare each candidate's `center` `y` coordinate against the adjacent input box, and select the matching candidate's `nth`. Never hardcode `nth` without checking the snapshot first.

### Snapshot Rules (`ui_snapshot`)
- **20,000-character response cap**: Large DOMs truncate even if `max_nodes` is high. Prefer `max_nodes: 55~80` combined with `name_contains`, `automation_id`, or `control_type` filters.
- **Filter scope**: `name_contains` filters **only within the returned node slice** (not the entire tree). If it returns 0 elements while `tree_truncated` is true, increase `max_nodes` (e.g., `200`) or paginate with `offset`.
- **Layers/popovers first**: If an input field lives inside a collapsed search bar or menu, click the trigger button first, then run `ui_snapshot` to confirm the revealed element.
- **Text clearing**: There is no `ui_set_text` verb. Clear fields with `ui_type` using `{"text": "", "append": false}` and verify with `ui_snapshot`.

---

## 5. Macros (`ui_macro`)

Bundle 2 to 30 `ui_*` steps under a single approval (max total timeout: 120s):
- **`execution_id` (required)**: Idempotency key stored locally for 7 days (`DUPLICATE` if reused).
- **Mandatory final `verify` step**: Polls until conditions (`text_contains`, `not_contains`, `equals`, `name`, `automation_id`, `ref`) pass (`verified: true`) or fails with `VERIFY_FAILED`.
- **Final-Action Guardrail (`UI_MACRO_FINAL_ACTION_DENIED`)**: Submit, publish, delete, pay, transfer, upload, or `ui_key enter` are blocked inside macros. Run preparation inside `ui_macro` and execute final confirmation as a separate single command.
- **`capture_on_failure: true`**: Attaches a screenshot only on failure.

---

## 6. Operational Guardrails & Troubleshooting

- **Stop on 2 consecutive failures**: If the same step fails twice in a row, stop and report the exact error code and state rather than guessing or clicking blindly.
- **No unapproved final actions**: Keep irreversible actions (submit, publish, payment, deletion) outside automated test scopes.
- **Security & hygiene**: Never send passwords, OTP codes, tokens, or card numbers via `ui_type` (especially in shared rooms). Check screenshots for sensitive account details before sharing, and prefix `request_id`s with the agent name to avoid collisions.

| Symptom / Error Code | Cause | Resolution |
|---|---|---|
| `UI_ELEMENT_NOT_FOUND` | Element missing, layer not opened, or invalid `window_handle` | Confirm `ui_windows` handle, open trigger layer first, and re-run `ui_snapshot` |
| `UI_ELEMENT_AMBIGUOUS` | Multiple elements match query | Narrow with `automation_id`, `near_text`, `control_type`, or snapshot `center` `y`-coordinate + `nth` |
| `UI_CLICK_FAILED` | Target does not support UIA `InvokePattern` (not an approval denial) | Switch to `ui_click_at` using snapshot `center` `[x, y]` or `ui_key`, then verify with `screenshot` |
| `ui_click_at` returns `verified: false` | Coordinate/key actions only confirm input dispatch (`sent: true`) | Verify state change with `screenshot`, `ui_snapshot`, or `ui_macro`'s `verify` step |
| `UI_WINDOW_MISMATCH` | Active/target window differs from `expected_window_handle` | Re-bind with `ui_window_select` |
| `UI_REF_STALE` | Snapshot `ref` expired (`ref_ttl_seconds: 90` in v1.33; 30s in v1.32) or element no longer uniquely resolves | Re-run `ui_snapshot` or use `automation_id` / `name`+`nth` |
| `UNKNOWN_COMMAND` | Unsupported verb (e.g., `ui_set_text`) or wrong arg name (`handle` vs `window_handle`) | Check command name and argument schema |
| `EXPIRED` | Missing or expired `issued_at` / `expires_at` (>480s) | Regenerate fresh ISO timestamps |
| `PC_LOCKED` (403) | User locked remote PC access | Pause automation and wait for user unlock |
