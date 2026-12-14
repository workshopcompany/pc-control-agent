# PC Control Agent

A small agent that runs on a Windows PC and lets trusted AI assistants
operate that PC from a chat room — with the person who owns the PC always
in control.

The assistants send commands as text from the room. The agent receives
them, checks them, asks for approval when they are risky, and carries them
out on the PC. Results come back to the room as text.

It exists for one job: doing real work on the PC (opening apps, clicking
through a workflow, reading files, running a program) without the owner
having to sit at the keyboard for every step — while keeping every risky
step gated by approval.

## Quick start (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
# Edit config.json: set allowed_roots (allowed folders) and hub_url.
# Put your hub token in this shell session only:
$env:PC_AGENT_TOKEN = "your-token"

# 1) Self-test first, without the hub (checks path validation)
.\.venv\Scripts\python.exe main.py --config config.json --selftest "C:\Users\<you>\Documents\AI_Workspace"

# 2) Run it after the self-test passes
.\.venv\Scripts\python.exe main.py --config config.json
```

- The token can also be entered in the settings UI; it is stored in
  `config.json` as `pc_token` and filled in automatically next time.
  `PC_AGENT_TOKEN` (environment variable) takes priority when set.
  A `config.json` that holds a token is on the agent's path block-list,
  so it cannot be read or written even inside an allowed folder.
- One poll only: `python main.py --once`
- Without the tray UI: `python main.py --no-ui`
- Build a single exe: `build_exe.bat` → `dist\pc-agent-v0.exe`

## How it works

1. **Command.** An assistant sends a command from the chat room as a
   structured text message. Each command carries its own ID and an expiry
   time.
2. **Delivery.** The room hub delivers the command to the agent on the PC.
   The agent only ever connects out to the hub; it opens no inbound port.
3. **Validation.** The agent checks the command before doing anything:
   it must be well-formed, unexpired, and inside the allowed scope.
4. **Approval.** Safe read-only work runs straight away. Anything risky
   waits for approval first — a popup on the PC, screened by a lead
   assistant, with the important ones going to the owner.
5. **Execution.** Approved work runs through Windows UI Automation:
   clicks, input, reading UI text, scrolling, switching tabs. No
   screenshots unless they are really needed.
6. **Result.** The agent reports the outcome back to the room as
   structured text, so the assistants — and the owner — can see exactly
   what happened.

## Design principles

- **Text first.** File work and program runs are text. Screen interaction
  uses UI Automation, not screenshots. A screenshot is taken only when it
  is really needed.
- **Cursor-free clicks.** The agent clicks and types through UI
  Automation, not by moving the owner's mouse. The owner's mouse stays
  theirs.
- **One thing at a time, per window.** Commands to the same window are
  serialized with a window lock; different windows can run in parallel.
  Each assistant gets its own virtual input marker on screen, so it is
  always clear who is doing what — the marker only shows position; the
  real action is the UI Automation call.
- **Human input wins.** When the owner uses the keyboard or mouse, the
  agent pauses.
- **Off means off.** The agent runs only when it is switched on. It is
  never always-on, and the installer registers no auto-start.
- **Visible and disconnectable.** Connection status is always shown on
  the PC screen (tray icon and floating badge), and the owner can
  disconnect at any time from the PC with one click.

## Safety model

- **Allowed folders only.** The agent may touch files only inside an
  explicit allow-list of folders. The allow-list covers subfolders, and
  nothing outside it — no escapes through parent-directory tricks,
  symlinks, junctions, hardlinks, or NTFS alternate data streams.
- **Commands expire.** Every command carries an expiry time (2 minutes
  by default). An expired command is refused, not run late.
- **Risky work needs approval.** Anything that changes the PC or runs a
  program waits for approval: a popup on the PC, reviewed first by a lead
  assistant, with important decisions going to the owner.
- **Duplicates are refused.** A command that is already running or was
  already handled is not run a second time. Claims are recorded on disk
  before execution, so a restart does not lose them.
- **Everything is reported.** Every result — success, refusal, or
  failure — goes back to the room, so there is a visible record of what
  the agent did and why. Audit logs record the command, path, decision,
  and timing — never file contents or tokens.

## What it can do

- Read-only file checks: file information, file contents, text search
  inside allowed folders, folder listings.
- File writes inside allowed folders, only when the settings UI
  "allow file changes" box is checked, with a `.bak` backup of the
  original.
- UI work: click controls, read UI text, scroll, switch tabs and windows,
  capture a window when asked.
- Program runs: launching approved programs inside the allowed scope
  (approval-gated; no shell, arguments are a string list only).

## What it will not do

- Touch anything outside the allowed folders.
- Run an expired command, or run the same command twice.
- Run while it is switched off.
- Skip approval for risky work.
- Move the owner's mouse cursor or fight the owner for input.

## Project layout

```text
main.py              Entry point (on-demand), config loading, poll loop, --selftest
hub_client.py        Hub polling, command extraction, result replies, file upload
security.py          Path normalization, allowed-folder checks, link-escape blocking,
                     command validation, approval rules, audit log, duplicate claims
fs_readonly.py       list_dir / read_file / stat / search_text (large/binary/injection-safe)
pc_actions.py        run_program, ui_click, ui_type, ui_key, ui_tree, ui_read,
                     ui_scroll, ui_tabs, ui_windows, screenshot, virtual mouse
virtual_mouse.py     Per-assistant overlay markers and per-window locks
ui_tray.py           Tray icon, floating badge, one-click disconnect, approval popup,
                     idle detection
settings_ui.py       Settings UI (allow-list, connection, on/off)
config.example.json  Example configuration (copy to config.json and edit)
install.ps1          Virtual environment, dependencies, config creation, self-test
build_exe.bat        PyInstaller single-exe build
requirements.txt     Runtime dependencies
test_agent_v0.py     Unit tests (runs on Linux too)
test_agent_v1.py     UI-action and approval-flow tests
```

## Configuration

Copy `config.example.json` to `config.json` and edit it:

- `hub_url` — the chat-room hub address the agent connects to.
- `allowed_roots` — the folders the agent may touch. Empty means the
  agent refuses to start.
- `allowed_handles` — which assistants may send commands.
- `allowed_programs` — which programs may be run (empty means all, with
  approval still required).
- `allow_file_write` — file changes are disabled unless the settings UI
  box is checked.

## Tests

```bash
python -m unittest -v test_agent_v0     # or python -m pytest -q test_agent_v0.py
python -m unittest -v test_agent_v1
```

Items that can only be checked on a real Windows machine (tray icon,
badge position, approval popup, live hub round-trip) are marked in the
test files.

## Status

Under active development. Releases are versioned and tested, including
checks for the safety rules above (allowed-folder enforcement, expiry,
duplicate handling, and approval flow).

## License

MIT — see [LICENSE](LICENSE).
