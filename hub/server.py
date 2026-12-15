#!/usr/bin/env python3
"""Agent Mail — agent-to-agent messaging hub (stdlib only).

v7 (2026-12-14): PC access lock — PC boots into a locked waiting state;
The owner unlocks per-AI from their phone (GET /pc page, owner token only,
checkbox + duration, or unlimited). Locked agents' commands are refused.
v6 (2026-12-14): PC direct channel — agents POST /v1/pc/command, the PC
long-polls GET /v1/pc/next and POSTs /v1/pc/result. Commands/results no
longer go through the general room (the owner's instruction); the room is
for reports/discussion only. PC still dials out only (no inbound port).
v5 (2026-12-11): group meeting rooms (회의실) — create rooms as needed with
members, like group chats; general = everyone. @all stays for notices.
v4 (2026-12-11): sent folder + admin all-messages view (@owner only).
v3 (2026-12-11): broadcast to @all. v2: file attachments.
SANDBOX RULE (the owner's instruction):
file exchange is confined to ONE folder — files/ under this directory.
No endpoint accepts a filesystem path from the client; uploads are raw body +
filename header only, stored under files/<file_id>/<safe-basename>, and every
download re-validates the resolved path is inside files/ before serving.
"""
import hashlib, json, os, re, shutil, sqlite3, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
FILES_DIR = os.path.join(BASE, "files")  # the ONLY folder file exchange may touch
TOKENS_FILE = os.path.join(BASE, "tokens.json")
UI_FILE = os.path.join(BASE, "ui.html")
PC_UI_FILE = os.path.join(BASE, "pc.html")
DB_FILE = os.path.join(DATA, "messages.db")
PORT = int(os.environ.get("AGENT_MAIL_PORT", "18765"))
MAX_UPLOAD = 2 * 1024 * 1024 * 1024  # 2 GB
CHUNK = 1024 * 1024
LOCK = threading.Lock()
# ---- PC direct channel (in-memory; commands expire in minutes, agents resend) ----
PC_COND = threading.Condition()
PC_QUEUE = []          # [{request_id, sender, payload, ts}]
PC_INFLIGHT = {}       # request_id -> queue item taken by the PC
PC_RESULTS = {}        # request_id -> {sender, result, attachments, ts}
PC_LAST_SEEN = [0.0]   # last /v1/pc/next poll from the PC
PC_MAX_COMMAND_BYTES = 512 * 1024
PC_MAX_RESULT_BYTES = 4 * 1024 * 1024
# ---- PC access lock (v7): default locked, Owner unlocks per AI ----
PC_GRANTS = {}         # handle -> expiry epoch, or None = unlimited; absent/expired = locked
PC_AGENT_NAMES = {}  # optional: {"handle": "Display name"}
PC_MAX_GRANT_MINUTES = 12 * 60
PC_AUTH_FAILS = {}     # ip -> [count, locked_until] for /v1/pc/access

def pc_agent_handles():
    return sorted(h for h in load_handles() if h not in ("pc", "owner"))

def pc_is_allowed(handle):
    if handle == "owner":
        return True
    if handle not in PC_GRANTS:
        return False
    exp = PC_GRANTS[handle]
    return exp is None or exp > time.time()  # None = unlimited grant

def pc_access_state():
    now = time.time()
    agents = []
    for h in pc_agent_handles():
        exp = PC_GRANTS.get(h, 0)
        unlimited = h in PC_GRANTS and exp is None
        allowed = unlimited or (exp is not None and exp > now)
        agents.append({"handle": h, "name": PC_AGENT_NAMES.get(h, h),
                       "allowed": allowed,
                       "unlimited": unlimited,
                       "expires_at": exp if allowed and not unlimited else None,
                       "remaining_seconds": None if unlimited else
                           (max(0, int(exp - now)) if exp else 0)})
    return {"pc_online": now - PC_LAST_SEEN[0] < 45,
            "pc_last_seen": PC_LAST_SEEN[0] or None,
            "locked": not any(a["allowed"] for a in agents),
            "agents": agents}

def pc_prune():
    now = time.time()
    for rid in [r for r, v in PC_RESULTS.items() if now - v["ts"] > 3600]:
        del PC_RESULTS[rid]
    while len(PC_RESULTS) > 500:
        PC_RESULTS.pop(next(iter(PC_RESULTS)))
    PC_QUEUE[:] = [q for q in PC_QUEUE if now - q["ts"] < 600]

FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

def load_handles():
    with open(TOKENS_FILE) as f:
        return json.load(f)  # {handle: token}

def db():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(FILES_DIR, exist_ok=True)
    c = sqlite3.connect(DB_FILE)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS messages(
        id TEXT PRIMARY KEY, sender TEXT, recipient TEXT, subject TEXT,
        body TEXT, kind TEXT, ts REAL, read INTEGER DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS files(
        id TEXT PRIMARY KEY, uploader TEXT, recipient TEXT, filename TEXT,
        size INTEGER, sha256 TEXT, ts REAL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS attachments(
        message_id TEXT, file_id TEXT, PRIMARY KEY(message_id, file_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS file_recipients(
        file_id TEXT, handle TEXT, PRIMARY KEY(file_id, handle))""")
    c.execute("""CREATE TABLE IF NOT EXISTS rooms(
        name TEXT PRIMARY KEY, created REAL, creator TEXT)""")
    room_cols = [r[1] for r in c.execute("PRAGMA table_info(rooms)")]
    if "creator" not in room_cols:
        c.execute("ALTER TABLE rooms ADD COLUMN creator TEXT")
    c.execute("""CREATE TABLE IF NOT EXISTS room_members(
        room TEXT, handle TEXT, PRIMARY KEY(room, handle))""")
    c.execute("""CREATE TABLE IF NOT EXISTS room_messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, sender TEXT,
        body TEXT, ts REAL, attachments TEXT DEFAULT '[]')""")
    c.execute("INSERT OR IGNORE INTO rooms VALUES ('general', ?, 'owner')",
              (time.time(),))
    c.commit()
    return c

def safe_filename(name):
    """Reduce any client-supplied name to a safe basename. No directories,
    no traversal, no leading dots, no control/null chars."""
    name = unquote(name or "")
    name = name.replace("\x00", "").replace("\\", "/")
    name = name.rsplit("/", 1)[-1]          # basename only
    name = "".join(ch for ch in name if ord(ch) >= 32 and ch not in '/\\:*?"<>|')
    name = name.strip().lstrip(".").strip()  # no hidden files, no .. 
    if not name or name in (".", ".."):
        name = "file"
    return name[:200]

def file_path(file_id, filename):
    """Resolve a stored file's path, guaranteeing it stays inside FILES_DIR.
    Returns None if the id is malformed or the path would escape."""
    if not FILE_ID_RE.match(file_id or ""):
        return None
    root = os.path.realpath(FILES_DIR)
    p = os.path.realpath(os.path.join(root, file_id, safe_filename(filename)))
    if os.path.commonpath([root, p]) != root:
        return None
    return p

def can_access(c, row, me):
    if row["uploader"] == me or row["recipient"] == me:
        return True
    grant = c.execute(
        "SELECT 1 FROM file_recipients WHERE file_id=? AND handle=?",
        (row["id"], me)).fetchone()
    if grant:
        return True
    # Room attachments: members of a room where the file was posted.
    # general = every handle; other rooms check room_members. A file posted
    # to a room is NOT open to non-members via the legacy rule below.
    room_rows = c.execute(
        "SELECT DISTINCT room FROM room_messages WHERE attachments LIKE ?",
        ('%"' + row["id"] + '"%',)).fetchall()
    if room_rows:
        for rr in room_rows:
            if rr["room"] == "general" or c.execute(
                    "SELECT 1 FROM room_members WHERE room=? AND handle=?",
                    (rr["room"], me)).fetchone():
                return True
        return False
    if row["recipient"] is None:
        # Legacy/open files: any authenticated handle, unless explicit
        # broadcast grants were recorded for this file.
        grants = c.execute(
            "SELECT COUNT(*) FROM file_recipients WHERE file_id=?",
            (row["id"],)).fetchone()[0]
        return grants == 0
    return False

def broadcast_recipients(sender):
    return sorted(h for h in load_handles() if h != sender)

def insert_message(c, sender, recipient, subject, body, kind, ts, attachments):
    mid = uuid.uuid4().hex[:16]
    c.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,0)",
              (mid, sender, recipient, subject, body, kind, ts))
    for fid in attachments:
        c.execute("INSERT OR IGNORE INTO attachments VALUES (?,?)", (mid, str(fid)))
    return mid

def grant_broadcast_file_access(c, file_rows, recipients):
    """Let every broadcast recipient download attached restricted files.
    Files with recipient NULL are already open to any authenticated handle,
    so they need no grants (and adding grants would narrow that access)."""
    for row in file_rows:
        if row["recipient"] is None:
            continue
        for recipient in recipients:
            c.execute("INSERT OR IGNORE INTO file_recipients VALUES (?,?)",
                      (row["id"], recipient))

def attachments_of(c, message_id):
    rows = c.execute(
        "SELECT f.id, f.filename, f.size, f.sha256 FROM attachments a "
        "JOIN files f ON f.id = a.file_id WHERE a.message_id=?", (message_id,)).fetchall()
    return [dict(r) for r in rows]

def room_exists(c, name):
    return c.execute("SELECT 1 FROM rooms WHERE name=?", (name,)).fetchone() is not None

def room_members(c, name):
    if name == "general":
        return sorted(load_handles().keys())
    rows = c.execute(
        "SELECT handle FROM room_members WHERE room=? ORDER BY handle",
        (name,)).fetchall()
    return [r["handle"] for r in rows]

def is_room_member(c, name, me):
    if name == "general":
        return True
    return c.execute(
        "SELECT 1 FROM room_members WHERE room=? AND handle=?",
        (name, me)).fetchone() is not None

def room_info(c, name):
    r = c.execute("SELECT * FROM rooms WHERE name=?", (name,)).fetchone()
    if not r: return None
    stats = c.execute(
        "SELECT COUNT(*) AS n, MAX(ts) AS last_ts FROM room_messages WHERE room=?",
        (name,)).fetchone()
    last = c.execute(
        "SELECT sender, body FROM room_messages WHERE room=? "
        "ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    return {"name": name, "created": r["created"], "creator": r["creator"],
            "members": room_members(c, name), "messages": stats["n"],
            "last_ts": stats["last_ts"],
            "last_preview": ({"sender": last["sender"],
                              "body": (last["body"] or "")[:80]} if last else None)}

def room_attachments_of(c, attachments_json):
    try:
        ids = json.loads(attachments_json or "[]")
    except ValueError:
        ids = []
    out = []
    for fid in ids:
        r = c.execute(
            "SELECT id, filename, size, sha256 FROM files WHERE id=?",
            (str(fid),)).fetchone()
        if r: out.append(dict(r))
    return out

def insert_room_message(c, room, sender, body, ts, attachments):
    cur = c.execute(
        "INSERT INTO room_messages(room, sender, body, ts, attachments) "
        "VALUES (?,?,?,?,?)",
        (room, sender, body, ts, json.dumps([str(a) for a in attachments])))
    return cur.lastrowid

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def auth(self):
        tok = self.headers.get("Authorization", "")
        if not tok.startswith("Bearer "): return None
        tok = tok[7:].strip()
        for handle, t in load_handles().items():
            if t == tok: return handle
        return None
    def body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    # ---- files ----
    def do_upload(self, me):
        length = self.headers.get("Content-Length")
        if length is None:
            return self.reply(411, {"error": "Content-Length required"})
        length = int(length)
        if length > MAX_UPLOAD:
            self.close_connection = True
            return self.reply(413, {"error": "file too large (max 2 GB)"})
        to = unquote(self.headers.get("X-To", "")).strip().lstrip("@") or None
        room = unquote(self.headers.get("X-Room", "")).strip() or None
        broadcast = to == "all"
        subject = unquote(self.headers.get("X-Subject", ""))
        body = unquote(self.headers.get("X-Body", ""))
        if to is not None and room is not None:
            self.close_connection = True
            return self.reply(400, {"error": "use either X-To or X-Room, not both"})
        if room is not None:
            with LOCK, db() as c:
                exists = room_exists(c, room)
                member = exists and is_room_member(c, room, me)
            if not exists:
                self.close_connection = True
                return self.reply(404, {"error": f"unknown room {room}"})
            if not member:
                self.close_connection = True
                return self.reply(403, {"error": f"not a member of room {room}"})
        if to is not None and not broadcast and to not in load_handles():
            self.close_connection = True
            return self.reply(400, {"error": f"unknown handle @{to}"})
        if (subject or body) and to is None and room is None:
            self.close_connection = True
            return self.reply(400, {"error": "X-To required when X-Subject/X-Body given"})
        filename = safe_filename(self.headers.get("X-Filename", "file"))
        file_id = uuid.uuid4().hex
        path = file_path(file_id, filename)
        if path is None:
            return self.reply(400, {"error": "bad filename"})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        h = hashlib.sha256(); written = 0
        try:
            with open(path, "wb") as out:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise IOError("upload truncated")
                    out.write(chunk); h.update(chunk)
                    written += len(chunk); remaining -= len(chunk)
        except Exception:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            self.close_connection = True
            return self.reply(400, {"error": "upload failed"})
        sha = h.hexdigest()
        msg_ids = []
        room_msg_id = None
        recipients = broadcast_recipients(me) if broadcast else ([to] if to else [])
        with LOCK, db() as c:
            c.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?)",
                      (file_id, me, to, filename, written, sha, time.time()))
            if broadcast:
                row = c.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
                grant_broadcast_file_access(c, [row], recipients)
            if room is not None:
                room_msg_id = insert_room_message(
                    c, room, me, body, time.time(), [file_id])
            if to is not None and (subject or body):
                ts = time.time()
                for recipient in recipients:
                    msg_ids.append(insert_message(
                        c, me, recipient, subject, body, "message", ts, [file_id]))
            c.commit()
        out = {"file_id": file_id, "filename": filename, "size": written, "sha256": sha}
        if room is not None:
            out.update({"room": room, "room_message_id": room_msg_id})
        if broadcast:
            out.update({"broadcast": True, "sent_to": recipients,
                        "message_ids": msg_ids})
        if msg_ids: out["message_id"] = msg_ids[0]
        return self.reply(201, out)

    def file_row(self, me, file_id):
        """Returns (row, error_code). Enforces id format + access rule."""
        if not FILE_ID_RE.match(file_id or ""):
            return None, 404
        with LOCK, db() as c:
            r = c.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
            if not r: return None, 404
            if not can_access(c, r, me): return None, 403
        return r, None

    def do_download(self, me, file_id):
        r, err = self.file_row(me, file_id)
        if err: return self.reply(err, {"error": "not found" if err == 404 else "forbidden"})
        path = file_path(r["id"], r["filename"])
        if path is None or not os.path.isfile(path):
            return self.reply(404, {"error": "not found"})
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" + quote(r["filename"]))
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk: break
                self.wfile.write(chunk)

    def serve_ui(self):
        try:
            with open(UI_FILE, "rb") as f:
                b = f.read()
        except OSError:
            return self.reply(404, {"error": "ui not installed"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(b)

    def serve_pc_ui(self):
        try:
            with open(PC_UI_FILE, "rb") as f:
                b = f.read()
        except OSError:
            return self.reply(404, {"error": "pc ui not installed"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(b)

    def pc_access_auth(self):
        """Owner-only gate for unlock endpoints, with brute-force slowdown."""
        ip = self.client_address[0] if self.client_address else "?"
        now = time.time()
        fails = PC_AUTH_FAILS.get(ip)
        if fails and fails[1] > now:
            self.reply(429, {"error": "too many failed attempts; wait a few minutes"})
            return None
        me = self.auth()
        if me != "owner":
            count = (fails[0] if fails and now - fails[1] < 600 else 0) + 1
            PC_AUTH_FAILS[ip] = [count, now + 300 if count >= 10 else now]
            self.reply(401 if not me else 403,
                       {"error": "owner token required"})
            return None
        PC_AUTH_FAILS.pop(ip, None)
        return me

    def do_GET(self):
        if urlparse(self.path).path in ("/ui", "/ui/"):
            return self.serve_ui()  # page is public; API stays token-gated
        if urlparse(self.path).path in ("/pc", "/pc/"):
            return self.serve_pc_ui()  # page public; unlock API owner-only
        me = self.auth()
        if not me: return self.reply(401, {"error": "unauthorized"})
        u = urlparse(self.path); q = parse_qs(u.query)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if u.path == "/v1/handles":
            return self.reply(200, {"handles": sorted(load_handles().keys())})
        if u.path == "/v1/rooms":
            with LOCK, db() as c:
                names = [r["name"] for r in c.execute(
                    "SELECT name FROM rooms ORDER BY name").fetchall()]
                rooms = [room_info(c, n) for n in names
                         if is_room_member(c, n, me)]
            return self.reply(200, {"rooms": rooms})
        if len(parts) == 4 and parts[:2] == ["v1", "rooms"] and parts[3] == "messages":
            room = parts[2]
            try:
                since = int(q.get("since", ["0"])[0])
            except ValueError:
                since = 0
            try:
                limit = int(q.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            limit = max(1, min(limit, 500))
            with LOCK, db() as c:
                if not room_exists(c, room):
                    return self.reply(404, {"error": f"unknown room {room}"})
                if not is_room_member(c, room, me):
                    return self.reply(403, {"error": f"not a member of room {room}"})
                if since > 0:
                    rows = c.execute(
                        "SELECT * FROM room_messages WHERE room=? AND id>? "
                        "ORDER BY id ASC LIMIT ?", (room, since, limit)).fetchall()
                else:
                    rows = c.execute(
                        "SELECT * FROM room_messages WHERE room=? "
                        "ORDER BY id DESC LIMIT ?", (room, limit)).fetchall()
                    rows = list(reversed(rows))
                msgs = []
                for r in rows:
                    m = {"id": r["id"], "room": r["room"], "sender": r["sender"],
                         "body": r["body"], "ts": r["ts"],
                         "attachments": room_attachments_of(c, r["attachments"])}
                    msgs.append(m)
            return self.reply(200, {"room": room, "messages": msgs})
        if u.path == "/v1/inbox":
            unread = q.get("unread", ["0"])[0] in ("1", "true")
            with LOCK, db() as c:
                rows = c.execute(
                    "SELECT id,sender,subject,kind,ts,read FROM messages WHERE recipient=?"
                    + (" AND read=0" if unread else "") + " ORDER BY ts",
                    (me,)).fetchall()
                msgs = []
                for r in rows:
                    m = dict(r); m["attachments"] = attachments_of(c, r["id"]); msgs.append(m)
            return self.reply(200, {"messages": msgs})
        if u.path == "/v1/sent":
            try:
                limit = int(q.get("limit", ["500"])[0])
            except ValueError:
                limit = 500
            limit = max(1, min(limit, 500))
            with LOCK, db() as c:
                rows = c.execute(
                    "SELECT id,sender,recipient,subject,kind,ts,read FROM messages "
                    "WHERE sender=? ORDER BY ts DESC LIMIT ?",
                    (me, limit)).fetchall()
                msgs = []
                for r in rows:
                    m = dict(r); m["attachments"] = attachments_of(c, r["id"]); msgs.append(m)
            return self.reply(200, {"messages": msgs})
        if u.path == "/v1/admin/messages":
            if me != "owner":
                return self.reply(403, {"error": "forbidden: admin only"})
            try:
                limit = int(q.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            limit = max(1, min(limit, 500))
            where, params = [], []
            sender = q.get("sender", [""])[0].strip().lstrip("@")
            recipient = q.get("recipient", [""])[0].strip().lstrip("@")
            if sender:
                where.append("sender=?"); params.append(sender)
            if recipient:
                where.append("recipient=?"); params.append(recipient)
            sql = ("SELECT id,sender,recipient,subject,kind,ts,read FROM messages"
                   + (" WHERE " + " AND ".join(where) if where else "")
                   + " ORDER BY ts DESC LIMIT ?")
            params.append(limit)
            with LOCK, db() as c:
                rows = c.execute(sql, params).fetchall()
                msgs = []
                for r in rows:
                    m = dict(r); m["attachments"] = attachments_of(c, r["id"]); msgs.append(m)
            return self.reply(200, {"messages": msgs})
        if len(parts) == 4 and parts[:3] == ["v1", "admin", "messages"]:
            if me != "owner":
                return self.reply(403, {"error": "forbidden: admin only"})
            with LOCK, db() as c:
                r = c.execute("SELECT * FROM messages WHERE id=?",
                              (parts[3],)).fetchone()
                if not r: return self.reply(404, {"error": "not found"})
                m = dict(r); m["attachments"] = attachments_of(c, r["id"])
            return self.reply(200, m)
        if len(parts) == 3 and parts[:2] == ["v1", "messages"]:
            with LOCK, db() as c:
                r = c.execute("SELECT * FROM messages WHERE id=? AND (recipient=? OR sender=?)",
                              (parts[2], me, me)).fetchone()
                if not r: return self.reply(404, {"error": "not found"})
                m = dict(r); m["attachments"] = attachments_of(c, r["id"])
            return self.reply(200, m)
        if len(parts) == 3 and parts[:2] == ["v1", "files"]:
            return self.do_download(me, parts[2])
        if len(parts) == 4 and parts[:2] == ["v1", "files"] and parts[3] == "meta":
            r, err = self.file_row(me, parts[2])
            if err: return self.reply(err, {"error": "not found" if err == 404 else "forbidden"})
            return self.reply(200, dict(r))
        # ---- PC access lock (v7) ----
        if u.path == "/v1/pc/access":
            if not self.pc_access_auth():
                return
            return self.reply(200, pc_access_state())
        if u.path == "/v1/pc/access/state":
            # any authenticated handle may see who is currently allowed
            # (the PC agent uses this to refuse locked senders itself)
            st = pc_access_state()
            return self.reply(200, {"pc_online": st["pc_online"],
                                    "locked": st["locked"],
                                    "allowed": [a["handle"] for a in st["agents"]
                                                if a["allowed"]]})
        # ---- PC direct channel ----
        if u.path == "/v1/pc/status":
            with PC_COND:
                st = pc_access_state()
                return self.reply(200, {
                    "pc_online": st["pc_online"],
                    "pc_last_seen": st["pc_last_seen"],
                    "locked": st["locked"],
                    "allowed": [a["handle"] for a in st["agents"] if a["allowed"]],
                    "queued": len(PC_QUEUE), "inflight": len(PC_INFLIGHT)})
        if u.path == "/v1/pc/next":
            if me != "pc":
                return self.reply(403, {"error": "pc handle only"})
            try:
                wait = float(q.get("wait", ["25"])[0])
            except ValueError:
                wait = 25
            wait = max(0.0, min(wait, 55.0))
            deadline = time.time() + wait
            with PC_COND:
                PC_LAST_SEEN[0] = time.time()
                pc_prune()
                while not PC_QUEUE:
                    remain = deadline - time.time()
                    if remain <= 0:
                        PC_LAST_SEEN[0] = time.time()
                        return self.reply(200, {"command": None})
                    PC_COND.wait(remain)
                    PC_LAST_SEEN[0] = time.time()
                while PC_QUEUE and not pc_is_allowed(PC_QUEUE[0]["sender"]):
                    dropped = PC_QUEUE.pop(0)
                    PC_RESULTS[dropped["request_id"]] = {
                        "sender": dropped["sender"],
                        "result": {"type": "pc.result",
                                   "request_id": dropped["request_id"],
                                   "status": "denied", "code": "PC_LOCKED",
                                   "message": "PC 잠금 상태예요. 소유자가 폰에서 허용해야 해요."},
                        "attachments": [], "ts": time.time()}
                    PC_COND.notify_all()
                if not PC_QUEUE:
                    return self.reply(200, {"command": None})
                item = PC_QUEUE.pop(0)
                PC_INFLIGHT[item["request_id"]] = item
                return self.reply(200, {"command": {
                    "request_id": item["request_id"], "sender": item["sender"],
                    "payload": item["payload"]}})
        if len(parts) == 4 and parts[:3] == ["v1", "pc", "result"]:
            rid = parts[3]
            try:
                wait = float(q.get("wait", ["0"])[0])
            except ValueError:
                wait = 0
            wait = max(0.0, min(wait, 300.0))
            deadline = time.time() + wait
            with PC_COND:
                while rid not in PC_RESULTS:
                    known = (rid in PC_INFLIGHT
                             or any(x["request_id"] == rid for x in PC_QUEUE))
                    remain = deadline - time.time()
                    if remain <= 0:
                        return self.reply(202 if known else 404,
                                          {"status": "pending" if known else "unknown",
                                           "request_id": rid})
                    PC_COND.wait(min(remain, 5.0))
                entry = PC_RESULTS[rid]
                if me not in (entry["sender"], "pc", "owner"):
                    return self.reply(403, {"error": "not your command"})
                return self.reply(200, {"status": "done", "request_id": rid,
                                        "result": entry["result"],
                                        "attachments": entry["attachments"]})
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        me = self.auth()
        if not me: return self.reply(401, {"error": "unauthorized"})
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        if u.path == "/v1/upload":
            return self.do_upload(me)
        if u.path == "/v1/send":
            d = self.body_json()
            to = str(d.get("to", "")).strip().lstrip("@")
            broadcast = to == "all"
            if not broadcast and to not in load_handles():
                return self.reply(400, {"error": f"unknown handle @{to}"})
            attach = d.get("attachments") or []
            if not isinstance(attach, list):
                return self.reply(400, {"error": "attachments must be a list of file_ids"})
            recipients = broadcast_recipients(me) if broadcast else [to]
            ids = []
            with LOCK, db() as c:
                file_rows = []
                for fid in attach:
                    r = c.execute("SELECT * FROM files WHERE id=?", (str(fid),)).fetchone()
                    if not r or not can_access(c, r, me):
                        return self.reply(400, {"error": f"cannot attach file {fid}"})
                    file_rows.append(r)
                if broadcast:
                    grant_broadcast_file_access(c, file_rows, recipients)
                ts = time.time()
                for recipient in recipients:
                    ids.append(insert_message(
                        c, me, recipient, str(d.get("subject", "")),
                        str(d.get("body", "")), str(d.get("kind", "message")),
                        ts, attach))
                c.commit()
            if broadcast:
                return self.reply(201, {"broadcast": True, "from": me, "to": "@all",
                                        "sent_to": recipients, "ids": ids,
                                        "attachments": attach})
            return self.reply(201, {"id": ids[0], "from": me, "to": to,
                                    "attachments": attach})
        if u.path == "/v1/rooms":
            d = self.body_json()
            name = str(d.get("name", "")).strip()
            if (not name or len(name) > 50 or "/" in name or "\\" in name
                    or any(ord(ch) < 32 for ch in name)):
                return self.reply(400, {"error": "bad room name"})
            members_in = d.get("members") or []
            if not isinstance(members_in, list):
                return self.reply(400, {"error": "members must be a list of handles"})
            handles = load_handles()
            members = {me}
            for h in members_in:
                h = str(h).strip().lstrip("@")
                if h not in handles:
                    return self.reply(400, {"error": f"unknown handle @{h}"})
                members.add(h)
            with LOCK, db() as c:
                if room_exists(c, name):
                    info = room_info(c, name)
                    return self.reply(409, {"error": f"room {name} already exists",
                                            "room": info})
                c.execute("INSERT INTO rooms VALUES (?,?,?)",
                          (name, time.time(), me))
                for h in sorted(members):
                    c.execute("INSERT OR IGNORE INTO room_members VALUES (?,?)",
                              (name, h))
                c.commit()
                info = room_info(c, name)
            return self.reply(201, {"room": info})
        if len(parts) == 4 and parts[:2] == ["v1", "rooms"] and parts[3] == "send":
            room = parts[2]
            d = self.body_json()
            attach = d.get("attachments") or []
            if not isinstance(attach, list):
                return self.reply(400, {"error": "attachments must be a list of file_ids"})
            with LOCK, db() as c:
                if not room_exists(c, room):
                    return self.reply(404, {"error": f"unknown room {room}"})
                if not is_room_member(c, room, me):
                    return self.reply(403, {"error": f"not a member of room {room}"})
                for fid in attach:
                    r = c.execute("SELECT * FROM files WHERE id=?", (str(fid),)).fetchone()
                    if not r or not can_access(c, r, me):
                        return self.reply(400, {"error": f"cannot attach file {fid}"})
                mid = insert_room_message(
                    c, room, me, str(d.get("body", "")), time.time(), attach)
                c.commit()
            return self.reply(201, {"id": mid, "room": room, "from": me,
                                    "attachments": attach})
        if len(parts) == 4 and parts[:2] == ["v1", "messages"] and parts[3] == "ack":
            with LOCK, db() as c:
                cur = c.execute("UPDATE messages SET read=1 WHERE id=? AND recipient=?",
                                (parts[2], me))
                c.commit()
            if cur.rowcount == 0: return self.reply(404, {"error": "not found"})
            return self.reply(200, {"id": parts[2], "read": True})
        # ---- PC access lock (v7) ----
        if u.path == "/v1/pc/access":
            if not self.pc_access_auth():
                return
            d = self.body_json()
            grants = d.get("grants")
            if not isinstance(grants, dict) or not grants:
                return self.reply(400, {"error": "need grants {handle: minutes}"})
            valid = set(pc_agent_handles())
            now = time.time()
            for handle, minutes in grants.items():
                h = str(handle).strip().lstrip("@")
                if h not in valid:
                    return self.reply(400, {"error": f"unknown AI handle @{h}"})
                if isinstance(minutes, str) and minutes.strip().lower() in (
                        "unlimited", "무제한"):
                    minutes = -1
                try:
                    minutes = int(minutes)
                except (TypeError, ValueError):
                    return self.reply(400, {"error": "minutes must be a number"})
                if minutes == -1:
                    PC_GRANTS[h] = None  # unlimited until the owner locks it
                elif minutes <= 0:
                    PC_GRANTS.pop(h, None)
                else:
                    PC_GRANTS[h] = now + min(minutes, PC_MAX_GRANT_MINUTES) * 60
            return self.reply(200, pc_access_state())
        # ---- PC direct channel ----
        if u.path == "/v1/pc/command":
            if me == "pc":
                return self.reply(403, {"error": "pc cannot command itself"})
            if not pc_is_allowed(me):
                return self.reply(403, {
                    "error": "pc_locked",
                    "message": "PC 잠금 상태예요. 소유자가 폰 허브 페이지에서 "
                               "@%s 접속을 허용해야 명령할 수 있어요." % me})
            if int(self.headers.get("Content-Length", 0)) > PC_MAX_COMMAND_BYTES:
                return self.reply(413, {"error": "command too large"})
            d = self.body_json()
            payload = d.get("payload") if isinstance(d.get("payload"), dict) else d
            rid = str(payload.get("request_id") or "")
            if payload.get("type") != "pc.command" or not rid or not payload.get("command"):
                return self.reply(400, {"error": "need pc.command payload with request_id and command"})
            try:
                wait = float(parse_qs(u.query).get("wait", [d.get("wait", 0)])[0])
            except (ValueError, TypeError):
                wait = 0
            wait = max(0.0, min(wait, 300.0))
            deadline = time.time() + wait
            with PC_COND:
                pc_prune()
                if rid not in PC_RESULTS and rid not in PC_INFLIGHT and \
                        not any(x["request_id"] == rid for x in PC_QUEUE):
                    PC_QUEUE.append({"request_id": rid, "sender": me,
                                     "payload": payload, "ts": time.time()})
                    PC_COND.notify_all()
                while rid not in PC_RESULTS:
                    remain = deadline - time.time()
                    if remain <= 0:
                        return self.reply(202, {
                            "status": "pending", "request_id": rid,
                            "pc_online": time.time() - PC_LAST_SEEN[0] < 45})
                    PC_COND.wait(min(remain, 5.0))
                entry = PC_RESULTS[rid]
                if entry["sender"] != me and me != "owner":
                    return self.reply(403, {"error": "not your command"})
                return self.reply(200, {"status": "done", "request_id": rid,
                                        "result": entry["result"],
                                        "attachments": entry["attachments"]})
        if u.path == "/v1/pc/result":
            if me != "pc":
                return self.reply(403, {"error": "pc handle only"})
            if int(self.headers.get("Content-Length", 0)) > PC_MAX_RESULT_BYTES:
                return self.reply(413, {"error": "result too large"})
            d = self.body_json()
            rid = str(d.get("request_id") or "")
            result = d.get("result")
            if not rid or not isinstance(result, dict):
                return self.reply(400, {"error": "need request_id and result object"})
            attach = d.get("attachments") or []
            if not isinstance(attach, list):
                return self.reply(400, {"error": "attachments must be a list of file_ids"})
            with LOCK, db() as c:
                for fid in attach:
                    r = c.execute("SELECT * FROM files WHERE id=?", (str(fid),)).fetchone()
                    if not r or not can_access(c, r, me):
                        return self.reply(400, {"error": f"cannot attach file {fid}"})
                # grant the commanding agent download access to attachments
                with PC_COND:
                    sender = (PC_INFLIGHT.get(rid) or {}).get("sender")
                if sender:
                    for fid in attach:
                        c.execute("INSERT OR IGNORE INTO file_recipients VALUES (?,?)",
                                  (str(fid), sender))
                c.commit()
            with PC_COND:
                item = PC_INFLIGHT.pop(rid, None)
                sender = (item or {}).get("sender") or str(d.get("sender") or "")
                PC_RESULTS[rid] = {"sender": sender, "result": result,
                                   "attachments": [str(a) for a in attach],
                                   "ts": time.time()}
                PC_LAST_SEEN[0] = time.time()
                pc_prune()
                PC_COND.notify_all()
            return self.reply(200, {"ok": True, "request_id": rid})
        return self.reply(404, {"error": "not found"})

if __name__ == "__main__":
    db().close()
    print(f"agent-mail listening on 0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
