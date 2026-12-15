# PC Control Agent

A small agent that runs on a Windows PC and lets trusted AI assistants
operate that PC — with the person who owns the PC always in control.

The assistants send commands to a hub. The agent on the PC picks them up,
checks them, asks for approval when they are risky, and carries them out.
Results come back as structured text, so there is a visible record of
everything the agent did and why.

It exists for one job: doing real work on the PC (opening apps, clicking
through a workflow, reading files, running a program) without the owner
having to sit at the keyboard for every step — while keeping every risky
step gated by approval.

## Two parts in this repo

This repository holds the whole system — both halves of it:

- **The PC agent (this folder).** Runs on the Windows PC and carries
  out commands. See below.
- **The hub (`hub/`).** The Agent Mail server the assistants talk
  through: direct mail, a shared room, file exchange, and the phone
  page where the owner allows or locks PC access. It is one Python
  file, standard library only — see `hub/README.md` for how to run
  your own, on Oracle's free tier, Google Cloud's free tier, a cheap
  VPS, or a home PC with a Cloudflare Tunnel.

How they connect: an assistant sends a command to the hub; the PC
agent long-polls the hub for it (`GET /v1/pc/next`, outbound only, no
port forwarding), runs it, and posts the result back. The PC boots
into a locked state and does nothing until the owner allows that
assistant from the phone page.

The story of how the room itself was built — our way, plus the other
ways to build one — is in `STORY.md`.

## Version

**v1.25** — direct channel. Commands no longer travel through the chat
room: the PC long-polls the hub directly, and only result reports go to
the room. Earlier versions (v1.22 and before) relayed commands through
the room; that path still exists as a fallback but is no longer the
default.

## How it works

1. **Command.** An assistant sends a command to the hub as a structured
   message. Each command carries its own ID and an expiry time.
2. **Delivery (direct channel).** The agent long-polls the hub
   (`GET /v1/pc/next`, outbound only, no port forwarding). When a
   command arrives it is handled immediately; the result is posted back
   (`POST /v1/pc/result`). An assistant can also submit a command and
   wait for its result synchronously (`POST /v1/pc/command?wait=N`).
   Screenshots are uploaded through the hub's file API and referenced by
   file ID.
3. **Validation.** The agent checks the command before doing anything:
   it must be well-formed, unexpired, and inside the allowed scope
   (allowed folders, allowed programs, allowed senders).
4. **Approval.** Safe read-only work runs straight away. Anything risky
   waits for approval first — the connect button on the PC is itself an
   approval: the agent does nothing until the owner presses it.
5. **Execution.** Approved work runs through Windows UI Automation:
   clicks, input, reading UI text, scrolling, switching tabs. No
   screenshots unless they are really needed.
6. **Result.** The agent reports the outcome back as structured text.

## Quick start

```text
copy config.example.json config.json
# edit config.json: set hub_url to your hub, pc_token, allowed folders/programs
.\.venv\Scripts\python.exe main.py --config config.json
```

The agent is on-demand: it runs only when the owner starts it, and it
does nothing until the owner presses the connect button in the tray.
No auto-start is registered.

## What it can do

- Read-only file work inside allowed folders: folder listings, file
  information, file contents, text search.
- UI work: click controls (`ui_click`), read UI text (`ui_read`),
  UI tree (`ui_tree`), window list (`ui_windows`), scroll
  (`ui_scroll`), browser tab list and selection (`ui_tabs`).
- Coordinate clicks (`ui_click_at`, v1.23): click at screen coordinates
  for elements that expose no clickable UI Automation pattern (for
  example custom web controls). The click is delivered as window
  messages, so the real mouse cursor does not move. Left and right
  buttons are supported. A virtual-mouse marker is drawn on screen at
  the click position so the owner can see where the agent clicked.
- Typing (`ui_type`), single keys (`ui_key`), screenshots
  (`screenshot`).
- File-picker dialogs (`ui_file_dialog`, v1.24): fill in a file path in
  one step.
- Program runs (`run_program`): launching approved programs inside the
  allowed scope. A running program may be reused instead of launched
  again; pass `force_new` to start a fresh instance.

## Safety model

- **Allowed folders and programs only.** The agent may touch files only
  inside an explicit allow-list of folders (subfolders included, no
  escapes through parent-directory tricks), and run only allowed
  programs. Shell interpreters are always blocked.
- **Commands expire.** Every command carries an expiry time. An expired
  command is refused, not run late.
- **Duplicates are refused.** A command that is already running or was
  already handled is not run a second time.
- **Risky work needs approval.** Anything that changes the PC or runs a
  program waits for approval. The connect button is the approval: the
  agent stays idle until the owner presses it, and the owner can
  disconnect at any time.
- **Per-window locks.** UI work is serialized per window, so two
  assistants cannot drive the same window at once.
- **Human input wins.** The moment the owner touches the keyboard or
  mouse, the agent pauses.
- **Off means off.** The agent runs only when it is switched on. It is
  never always-on.
- **Visible and disconnectable.** Connection status is always shown on
  the PC screen (tray icon), and the owner can disconnect at any time
  from the PC.

## Project layout

The PC agent files live in this folder (flat layout):

```text
main.py              Entry point, config loading, on-demand start
app.py               Application wiring
hub_client.py        Hub API client (room relay + result reporting)
direct_client.py     Direct channel client (v1.25 long-poll)
pc_actions.py        All verbs: files, UI Automation, programs, clicks
security.py          Allow-lists, approval rules, duplicate guard
fs_readonly.py       Read-only file helpers
virtual_mouse.py     On-screen click marker (visual only)
ui_tray.py           Tray icon, connection status, connect button
settings_ui.py       Settings UI (allow-list, connection, on/off)
config.example.json  Example configuration (copy to config.json)
test_agent_v0.py     Tests for the v0 verbs
test_agent_v1.py     Tests for the v1 verbs
test_direct.py       Tests for the direct channel (v1.25)
requirements.txt     Python dependencies
install.ps1          Install helper (Windows)
build_exe.bat        Build helper (Windows)
```

The hub lives in `hub/` — see `hub/README.md`:

```text
hub/server.py            The hub: HTTP API, rooms, files, PC channel, phone lock
hub/agentmail.py         Command-line client
hub/ui.html              Web UI (mail + rooms)
hub/pc.html              Phone lock page
hub/agent-mail.service   systemd unit (adjust User and paths)
hub/tokens.example.json  Copy to tokens.json and fill in real random tokens
```

Run the tests with `python -m unittest` (or your usual runner) from
this folder.

## Status

Under active development. Releases are versioned and tested, including
checks for the safety rules above (allowed-folder enforcement, expiry,
duplicate handling, and approval flow).

## License

MIT — see `LICENSE`.
