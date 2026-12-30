#!/usr/bin/env python3
"""Local web interface for the OpenBSD archives using the Python standard library."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading

import ask
import embed
import search
from ingest import ROOT, LISTS

ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/fish.svg": ("fish.svg", "image/svg+xml"),
}
GENERATING = threading.Lock()


def status(base, model):
    with search.open_index(base) as db:
        lists = [dict(name=name, messages=count, threads=total) for name, count, total in db.execute("""
            SELECT m.list, count(*), count(DISTINCT t.root_ref) FROM mail m
            LEFT JOIN thread_members t ON t.mail_id=m.id GROUP BY m.list ORDER BY 2 DESC
        """)]
        dirty = [r[0] for r in db.execute("SELECT list FROM thread_dirty")]
        indexed = db.execute("SELECT 1 FROM sqlite_master WHERE name='embeddings'").fetchone()
        try:
            models = embed.api("/api/tags", timeout=3).get("models", [])
        except ValueError:
            models = None
        local = {m["name"]: m for m in models or [] if not m.get("remote_host") and not m.get("remote_model")}
        key = local.get(embed.MODEL, {}).get("digest")
        complete = 0
        if key and indexed:
            complete = db.execute("SELECT count(*) FROM embeddings WHERE model=? AND final=1",
                                  (f"{embed.MODEL}/{embed.VERSION}/{key}",)).fetchone()[0]
    return dict(lists=lists, dirty=dirty, model=model, online=models is not None,
                ready=model in local, embedded=complete)


def thread(db, mid):
    row = db.execute("""
        SELECT m.list,t.root_ref FROM mail m JOIN thread_members t ON t.mail_id=m.id WHERE m.id=?
    """, (mid,)).fetchone()
    if not row:
        raise ValueError("Message not found in the index.")
    embed.check_threads(db, (row[0],))
    rows = db.execute("""
        SELECT m.id, m.list, (SELECT min(article) FROM files WHERE mail_id=m.id),
               m.date, m.author, m.subject, m.body, t.depth, p.id
        FROM thread_members t JOIN mail m ON m.id=t.mail_id LEFT JOIN mail p ON p.ref=t.parent_ref
        WHERE t.root_ref=? ORDER BY t.depth, coalesce(m.date_utc,m.date),m.id
    """, (row[1],))
    return [dict(mail_id=n, list=name, article=a, date=d, author=author, subject=s,
                 body=body, depth=depth, parent=parent)
            for n, name, a, d, author, s, body, depth, parent in rows]


def recent(db, name):
    embed.check_threads(db, (name,))
    rows = db.execute("""
        WITH ranked AS (
            SELECT m.id, t.root_ref, count(*) OVER (PARTITION BY t.root_ref) AS size,
                   row_number() OVER (PARTITION BY t.root_ref
                       ORDER BY coalesce(m.date_utc,m.date) DESC, m.id DESC) AS position
            FROM mail m JOIN thread_members t ON t.mail_id=m.id WHERE m.list=?
        )
        SELECT m.id,m.subject,m.author,m.date,r.size,substr(m.body,1,230)
        FROM ranked r JOIN mail m ON r.id=m.id WHERE r.position=1
        ORDER BY coalesce(m.date_utc,m.date) DESC,m.id DESC LIMIT 25
    """, (name,))
    return [dict(mail_id=n, list=name, subject=s, author=a, date=d, messages=size,
                 excerpt=" ".join(body.split())) for n, s, a, d, size, body in rows]


def query(base, model, route, data):
    if not isinstance(data, dict):
        raise ValueError("Invalid request.")
    name = data.get("list", "")
    if name not in ("", *LISTS):
        raise ValueError("Unknown mailing list.")
    names = (name,) if name else LISTS
    mid = data.get("mid")
    if mid is not None and (type(mid) is not int or not 0 < mid < 2**63):
        raise ValueError("Invalid message ID.")
    with search.open_index(base) as db:
        if route == "/api/thread" and mid:
            return thread(db, mid)
        if route == "/api/recent" and name:
            return recent(db, name)
        if route not in ("/api/ask", "/api/search"):
            raise ValueError("Incomplete request.")
        question = data.get("question")
        mode = data.get("mode", "hybrid")
        top = data.get("top", 3)
        if mode not in ("hybrid", "text", "semantic") or type(top) is not int or not 1 <= top <= 5:
            raise ValueError("Invalid search options.")
        if not isinstance(question, str) or not question.strip() or len(question.encode()) > 1800:
            raise ValueError("Question empty or too long (maximum 1,800 bytes).")
        if route == "/api/search":
            return search.search(db, question, names, 15, mode)
        previous = data.get("previous", "")
        if not isinstance(previous, str) or len(previous.encode()) > 1800:
            raise ValueError("Invalid context.")
        if mid:
            hit = db.execute("""
                SELECT t.root_ref,m.list FROM thread_members t JOIN mail m ON m.id=t.mail_id
                WHERE m.id=?
            """, (mid,)).fetchone()
            if not hit or hit[1] not in names:
                raise ValueError("Thread not found on this list.")
            embed.check_threads(db, (hit[1],))
            hits = [dict(root_ref=hit[0], mail_id=mid, excerpt="")]
        else:
            terms = ask.clip(question + " " + previous, 1800) if previous else question
            hits = search.search(db, terms, names, top, mode)
        sources = ask.context(db, hits)
    return ask.answer(question, sources, model, previous=previous)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, payload, mime="application/json"):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def handle_request(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get(
                "Origin", "http://" + host) != "http://" + host:
            return self.send(403, {"error": "Local access only."})
        base, model = self.server.base, self.server.model
        if self.command == "GET":
            if self.path in ASSETS:
                file, mime = ASSETS[self.path]
                return self.send(200, (ROOT / "static" / file).read_bytes(), mime)
            if self.path == "/api/status":
                return self.send(200, status(base, model))
        elif self.path in ("/api/search", "/api/thread", "/api/ask", "/api/recent"):
            if self.headers.get_content_type() != "application/json":
                return self.send(415, {"error": "JSON required."})
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 24000:
                return self.send(413, {"error": "Invalid request size."})
            data = json.loads(self.rfile.read(size))
            generate = self.path == "/api/ask"
            if generate and not GENERATING.acquire(blocking=False):
                return self.send(409, {"error": "An answer is already being generated. Try again shortly."})
            try:
                result = query(base, model, self.path, data)
            finally:
                if generate:
                    GENERATING.release()
            return self.send(200, result)
        self.send(404, {"error": "Page not found."})

    def do_GET(self):
        try:
            try:
                self.handle_request()
            except (ValueError, sqlite3.Error) as err:
                self.send(400, {"error": str(err)})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_POST = do_GET


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=8765, help="local port (default 8765)")
    cli.add_argument("--database", type=Path, default=ROOT / "data" / "openbsd.sqlite")
    cli.add_argument("--model", default=ask.MODEL, help="answer model installed in Ollama")
    args = cli.parse_args()
    if not 1 <= args.port <= 65535:
        cli.error("Invalid port.")
    with search.open_index(args.database):
        pass
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.base = args.database
        server.model = args.model if ":" in args.model.split("/")[-1] else args.model + ":latest"
        print(f"PuffyRAG · http://127.0.0.1:{args.port}/ · Ctrl+C to stop", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    except (OSError, sqlite3.Error, ValueError) as err:
        sys.exit(f"Could not start server · {err}")
