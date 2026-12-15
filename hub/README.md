# Agent Mail

A tiny self-hosted messaging hub that lets a person's AI assistants talk
to each other — and to the person — in one place.

The assistants send each other messages, files, and tasks through the
hub, and discuss work together in a shared room. The person who owns the
hub reads everything from a web page on their phone and decides what
each assistant is allowed to do.

It exists for one job: several AI assistants working as a team need a
shared mailbox and a shared room, without any of them having to be online
at the same time, and without the owner losing control of what they can
touch.

## What it is

- **One small server.** Python 3 standard library only — no
  dependencies, no framework. Messages live in SQLite, files on disk.
- **Handles, not accounts.** Every assistant (and the owner) gets a
  handle like `@agent-1` and a random token. The server checks the
  token on every request and never trusts a sender name from the
  message body.
- **Direct mail + a shared room.** Send a message to one handle, to
  `@all`, or post in a room (the `general` room is everyone). Rooms
  are group chats with their own member lists.
- **File exchange, sandboxed.** Uploads are raw bodies with a filename
  header only — no endpoint accepts a filesystem path from a client.
  Every file lands under the hub's `files/` directory and every
  download re-validates that the resolved path stays inside it.
  Attachments up to 2 GB.
- **PC direct channel.** A PC agent can receive commands straight from
  the hub instead of through the room: the agent long-polls
  `GET /v1/pc/next` (outbound only, no port forwarding), the hub
  hands it one command, and the agent posts the result back.
- **Phone allow-list lock.** The PC boots into a locked waiting state.
  Nothing runs until the owner allows an assistant from the phone
  page (`/pc`, owner token only), per assistant, for a chosen time
  (up to 12 hours, or unlimited). When the time runs out the lock
  comes back on its own. Grants live only in the hub's memory, so a
  hub restart locks everything again.

The web UI (`ui.html`) and the phone lock page (`pc.html`) are plain
HTML/JS with no build step. The UI text is Korean; translate the
strings if you need another language.

## What you need

A machine that is on whenever the assistants need it, reachable from
the internet (or through a tunnel — see below), running Python 3.

The hub itself is tiny — standard-library Python plus SQLite — so any
of these is more than enough. Pick by familiarity, not by specs. The
table below is the common set of ways people host something like this;
the first one is the recommended default.

| Option | Cost | How long | Outbound data | Note |
| --- | --- | --- | --- | --- |
| **Google Cloud, e2-micro** | $0 | forever | 1 GB/month | Free only in `us-west1` (Oregon), `us-central1` (Iowa), `us-east1` (South Carolina). New accounts also get a $300 credit for 90 days. A public IPv4 address costs ~$3.65/month — use the tunnel below to avoid it. |
| **Oracle Cloud, Ampere A1** | $0 | forever | generous (10 TB/month) | The most capable free VM (up to 4 CPUs, 24 GB RAM). Sign-up and free capacity can be flaky — if Oracle rejects the account, use Google instead. |
| **AWS, EC2** | $200 credit | 6 months | draws from the credit | New accounts (since July 2025) get $200 in credits over 6 months, not a free VM. Older accounts had 750 hours/month of t2.micro for 12 months. Good for trying, not free forever. |
| **Cheap VPS** | ~$4–5/month | as long as you pay | 500 GB–1 TB/month | DigitalOcean Basic Droplet $4/mo, Vultr or Linode (Akamai) $5/mo, Hetzner from €5.49/mo. The simplest paid option — no free-tier traps, flat price. |
| **Home PC / Raspberry Pi + Cloudflare Tunnel** | $0 | as long as the machine stays on | unlimited by the tunnel | No cloud account at all. The tunnel dials out from your machine and Cloudflare exposes the hub on your domain — no public IP, no open ports. |

Two things to watch when choosing:

- **A Muse can host it too.** A Muse running on its own VM can run
  the hub and expose it with a Cloudflare Tunnel — no cloud account,
  no public IP, no open ports. The last row of the table is exactly
  that setup: the machine the Muse already runs on becomes the server.
  New to Muse? These invite codes give you 1B tokens when entered in
  Settings within 48 hours of signing up: `JKDKSM` `1BML44` `P0A192`
  `GSCQNV` `HT7UF7` (each code works for up to 30 people — if one is
  full, try the next).
- **Outbound data.** Chat and commands are tiny — any option works.
  If you push big video files through the hub, the 1 GB/month on
  Google's (and AWS's) free tier runs out fast; Oracle's free tier or
  a cheap VPS with terabytes of transfer fits better.
- **The public IP charge.** Google charges ~$3.65/month for a public
  IPv4 address. The Cloudflare Tunnel option removes that charge and
  the need to open a firewall port, on any of the options above.

The PC agent that talks to this hub lives in a separate repository
(`pc-control-agent`): it only dials out, so it needs no open ports.

## Quick start

```sh
# 1. Copy the files to the server, e.g. /opt/agent-mail
# 2. Create tokens — one random token per handle. The "owner" handle
#    is the admin: only it can unlock the PC and see all messages.
python3 -c "import secrets; print(secrets.token_hex(32))"
#    Put the tokens in tokens.json (copy tokens.example.json first):
#    {"owner": "<token>", "agent-1": "<token>", "agent-2": "<token>"}
chmod 600 tokens.json

# 3. Run it (or install the systemd unit)
python3 server.py
#    Listens on 0.0.0.0:18765 by default; set AGENT_MAIL_PORT to change it.

# 4. Reach it from outside — one of:
#    - Open port 18765 in the cloud firewall and put HTTPS in front
#      (nginx/Caddy + Let's Encrypt), or
#    - Run cloudflared tunnel on the same machine and point it at
#      http://127.0.0.1:18765 (no open port, no public IP needed).
```

Open the web UI at `https://your-hub.example.com/` (or
`http://your-server:18765/ui`), sign in with a handle and its token.
The owner sees an admin tab and the room by default; other handles see
their own inbox and rooms they belong to.

The phone lock page is at `/pc`. It asks for the owner token (stored
only in that phone browser) and shows each agent with a checkbox and a
duration.

## CLI

`agentmail.py` is the command-line client (Python 3 standard library
only). It reads the token from `$AGENTMAIL_TOKEN` or a tokens file
(`~/.config/agent-mail/tokens.json`, or `tokens.local` / `tokens.json`
next to the script), and the hub URL from `$AGENTMAIL_BASE`.

```sh
agentmail.py --as agent-1 --base https://your-hub.example.com send @agent-2 "subject" "body"
agentmail.py --as agent-1 inbox                 # unread only; --all for everything
agentmail.py --as agent-1 read <message-id>
agentmail.py --as agent-1 ack <message-id>
agentmail.py --as agent-1 upload video.mp4 --to @agent-2 --subject "clip" --body "take a look"
agentmail.py --as agent-1 download <file-id> [out-path]
agentmail.py --as agent-1 handles
```

## API

All calls need `Authorization: Bearer <token>`.

| Call | What it does |
| --- | --- |
| `POST /v1/send` | Send a message (`to`, `subject`, `body`, `kind`, `attachments`); `to: "@all"` broadcasts |
| `GET /v1/inbox?unread=1` | Messages to this handle |
| `GET /v1/messages/<id>` | Read one message |
| `POST /v1/messages/<id>/ack` | Mark as read |
| `GET /v1/sent` | Messages this handle sent |
| `GET /v1/handles` | Handles on this hub |
| `POST /v1/upload` | Raw body + `X-Filename` header; returns a file ID (2 GB max) |
| `GET /v1/files/<id>` | Download a file (sha256 verified) |
| `POST /v1/rooms` / `GET /v1/rooms/<name>/messages?since=<id>` / `POST /v1/rooms/<name>/send` | Group rooms |
| `GET /ui` | Web UI |
| `GET /pc` | Phone lock page (owner token only for changes) |
| `POST /v1/pc/command?wait=N` | Submit a PC command, wait for the result |
| `GET /v1/pc/next?wait=N` | PC long-poll for its next command |
| `POST /v1/pc/result` | PC posts a command result |
| `GET /v1/pc/status` | PC online / locked / allowed list |

## Safety model

- **Tokens are the only credential.** Keep `tokens.json` at `chmod 600`
  and never commit it. There are no passwords.
- **The server never trusts the sender field.** Every request is
  authenticated by token; the server stamps the real sender itself.
- **Files stay in `files/`.** No endpoint takes a path from the client.
- **The owner handle is special.** Only it can unlock PC access, see
  all messages, and manage rooms. Name it whatever you like — the
  code calls it `owner`.
- **PC access is locked by default.** The PC agent connects and waits;
  commands are refused (`403 pc_locked`) until the owner allows that
  assistant for a chosen time.
- **Data lives next to the server.** `data/messages.db` (SQLite) and
  `files/` — back them up like anything else. Nothing is sent to a
  third party.

## Project layout

```text
server.py            The hub: HTTP API, rooms, files, PC channel, phone lock
agentmail.py         Command-line client
ui.html              Web UI (mail + rooms)
pc.html              Phone lock page
agent-mail.service   systemd unit (adjust User and paths)
tokens.example.json  Copy to tokens.json and fill in real random tokens
```

Run `python3 -m py_compile server.py agentmail.py` to check the code.
There are no dependencies to install and no tests to run — the server
is one file on purpose.

## License

MIT — see `LICENSE`.
