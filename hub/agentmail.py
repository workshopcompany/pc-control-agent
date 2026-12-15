#!/usr/bin/env python3
"""Agent Mail CLI. Usage:
  agentmail.py [--as HANDLE] [--base URL] send @to "subject" "body" [--kind task] [--attach FILE_ID ...]
  agentmail.py [--as HANDLE] inbox [--all]
  agentmail.py [--as HANDLE] read <id>
  agentmail.py [--as HANDLE] ack <id>
  agentmail.py [--as HANDLE] handles
  agentmail.py [--as HANDLE] upload <path> [--to @handle] [--subject S] [--body B]
  agentmail.py [--as HANDLE] download <file_id> [out_path]
Token: $AGENTMAIL_TOKEN, else a tokens file (~/.config/agent-mail/tokens.json,
or tokens.local / tokens.json next to this script) keyed by --as (default my-agent).
Base: $AGENTMAIL_BASE, else http://127.0.0.1:18765 on the hub machine;
set AGENTMAIL_BASE=https://your-server.example.com from outside (needs firewall open).
Files are confined server-side to the hub's files/ directory (sandbox rule).
"""
import argparse, hashlib, json, os, sys, urllib.request, urllib.parse

def token_for(handle):
    if os.environ.get("AGENTMAIL_TOKEN"):
        return os.environ["AGENTMAIL_TOKEN"]
    for p in [os.path.expanduser("~/.config/agent-mail/tokens.json"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "tokens.local"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "tokens.json")]:
        if os.path.exists(p):
            with open(p) as f:
                d = json.load(f)
            if handle in d:
                return d[handle]
    sys.exit(f"no token found for @{handle}")

def call(base, tok, method, path, payload=None):
    req = urllib.request.Request(base + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')}")

def upload(base, tok, path, to=None, subject=None, body=None):
    size = os.path.getsize(path)
    headers = {"Authorization": f"Bearer {tok}",
               "Content-Type": "application/octet-stream",
               "Content-Length": str(size),
               "X-Filename": urllib.parse.quote(os.path.basename(path))}
    if to: headers["X-To"] = urllib.parse.quote(to)
    if subject: headers["X-Subject"] = urllib.parse.quote(subject)
    if body: headers["X-Body"] = urllib.parse.quote(body)
    with open(path, "rb") as f:
        req = urllib.request.Request(base + "/v1/upload", method="POST",
                                     data=f, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')}")

def download(base, tok, file_id, out_path=None):
    meta = call(base, tok, "GET", f"/v1/files/{file_id}/meta")
    out_path = out_path or meta["filename"]
    req = urllib.request.Request(base + f"/v1/files/{file_id}", method="GET",
        headers={"Authorization": f"Bearer {tok}"})
    h = hashlib.sha256(); written = 0
    try:
        with urllib.request.urlopen(req, timeout=3600) as r, open(out_path, "wb") as out:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk: break
                out.write(chunk); h.update(chunk); written += len(chunk)
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')}")
    return {"file_id": file_id, "saved_to": out_path, "size": written,
            "sha256": h.hexdigest(), "sha256_match": h.hexdigest() == meta["sha256"]}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--as", dest="handle", default=os.environ.get("AGENTMAIL_AS", "my-agent"))
    ap.add_argument("--base", default=os.environ.get("AGENTMAIL_BASE", "http://127.0.0.1:18765"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send"); s.add_argument("to"); s.add_argument("subject"); s.add_argument("body")
    s.add_argument("--kind", default="message")
    s.add_argument("--attach", action="append", default=[], metavar="FILE_ID")
    i = sub.add_parser("inbox"); i.add_argument("--all", action="store_true")
    r = sub.add_parser("read"); r.add_argument("id")
    a = sub.add_parser("ack"); a.add_argument("id")
    sub.add_parser("handles")
    u = sub.add_parser("upload"); u.add_argument("path")
    u.add_argument("--to"); u.add_argument("--subject"); u.add_argument("--body")
    d = sub.add_parser("download"); d.add_argument("file_id"); d.add_argument("out_path", nargs="?")
    args = ap.parse_args()
    tok = token_for(args.handle.lstrip("@"))
    if args.cmd == "send":
        out = call(args.base, tok, "POST", "/v1/send",
                   {"to": args.to, "subject": args.subject, "body": args.body,
                    "kind": args.kind, "attachments": args.attach})
    elif args.cmd == "inbox":
        out = call(args.base, tok, "GET", "/v1/inbox" + ("" if args.all else "?unread=1"))
    elif args.cmd == "read":
        out = call(args.base, tok, "GET", f"/v1/messages/{args.id}")
    elif args.cmd == "ack":
        out = call(args.base, tok, "POST", f"/v1/messages/{args.id}/ack", {})
    elif args.cmd == "upload":
        out = upload(args.base, tok, args.path, args.to, args.subject, args.body)
    elif args.cmd == "download":
        out = download(args.base, tok, args.file_id, args.out_path)
    else:
        out = call(args.base, tok, "GET", "/v1/handles")
    print(json.dumps(out, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
