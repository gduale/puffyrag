#!/usr/bin/env python3
"""Index messages with EmbeddingGemma and search threads using local Ollama."""
import argparse
from contextlib import closing
import heapq
from http.client import HTTPConnection, HTTPException
import json
import math
from operator import mul
from pathlib import Path
import sqlite3
import struct
import sys

from ingest import ROOT, LISTS
from threads import CONTROLS

MODEL = "embeddinggemma:latest"
VERSION = "v1"  # Bump this when changing chunk boundaries or prefixes.
VECTOR = struct.Struct("<768f")
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS embeddings(
    mail_id INTEGER NOT NULL REFERENCES mail(id) ON DELETE CASCADE,
    model TEXT NOT NULL, part INTEGER NOT NULL,
    start INTEGER NOT NULL, stop INTEGER NOT NULL, final INTEGER NOT NULL,
    vector BLOB NOT NULL CHECK(length(vector)=3072),
    UNIQUE(mail_id,model,part)
);
CREATE INDEX IF NOT EXISTS embedding_done ON embeddings(mail_id,model) WHERE final=1;
CREATE TRIGGER IF NOT EXISTS embedding_update AFTER UPDATE OF subject,body ON mail
WHEN old.subject != new.subject OR old.body != new.body
BEGIN
    DELETE FROM embeddings WHERE mail_id=new.id;
END;
COMMIT;
"""


def api(endpoint, payload=None, timeout=180):
    """Connect directly to loopback without proxies or redirects."""
    with closing(HTTPConnection("127.0.0.1", 11434, timeout=timeout)) as client:
        try:
            if payload is None:
                client.request("GET", endpoint)
            else:
                client.request("POST", endpoint, json.dumps(payload),
                               {"Content-Type": "application/json"})
            response = client.getresponse()
            data = json.load(response)
        except (OSError, HTTPException) as exc:
            raise ValueError(f"Cannot reach local Ollama ({exc}). Run ollama serve.") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid Ollama response.")
    if response.status != 200 or "error" in data:
        raise ValueError(f"Ollama · {data.get('error', response.status)}")
    return data


def model_key():
    for item in api("/api/tags").get("models", []):
        if item.get("name") == MODEL and item.get("digest"):
            return f"{MODEL}/{VERSION}/{item['digest']}"
    raise ValueError("Model missing. Run ollama pull embeddinggemma.")


def encode(texts):
    data = api("/api/embed", {"model": MODEL, "input": texts, "truncate": False})
    vectors = data.get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise ValueError("Ollama returned the wrong number of vectors.")
    result = []
    for vector in vectors:
        if not isinstance(vector, list) or len(vector) != 768 or not all(
                isinstance(x, (int, float)) for x in vector):
            raise ValueError("Invalid Ollama vector. Expected 768 values.")
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or not norm:
            raise ValueError("Zero or non-finite Ollama vector.")
        result.append(VECTOR.pack(*(x / norm for x in vector)))
    return result


def passages(subject, body):
    """Character offsets into mail.body, including Unicode text."""
    title = subject.encode()[:320].decode(errors="ignore") or "none"
    start = 0
    while True:
        # Limit bytes to accommodate dense logs and diffs.
        piece = body[start:start+1500].encode()[:1500].decode(errors="ignore")
        if start + len(piece) < len(body):
            cut = max(piece.rfind("\n"), piece.rfind(" "))
            if cut >= len(piece) * 0.75:
                piece = piece[:cut+1]
        stop = start + len(piece)
        yield start, stop, f"title: {title} | text: {piece}"
        if stop == len(body):
            break
        start = stop - 120


def placeholders(names):
    return ",".join("?" for _ in names)


def check_threads(db, names):
    dirty = db.execute(f"SELECT list FROM thread_dirty WHERE list IN ({placeholders(names)})",
                       names).fetchone()
    if dirty:
        raise ValueError(f"Threads on {dirty[0]}@ are out of date. Run python3 threads.py.")


def pending(db, names, key, limit):
    """Read in pages to release SQLite during inference."""
    cursor = -1
    while limit is None or limit > 0:
        rows = db.execute(f"""
            SELECT m.id, m.subject, m.body,
                   (SELECT count(*) FROM embeddings WHERE mail_id=m.id AND model=?)
            FROM mail m JOIN thread_members t ON m.id=t.mail_id
            WHERE m.id>? AND m.list IN ({placeholders(names)})
              AND NOT EXISTS (SELECT 1 FROM embeddings
                              WHERE mail_id=m.id AND model=? AND final=1)
            ORDER BY m.id LIMIT ?
        """, (key, cursor, *names, key, min(64, limit or 64))).fetchall()
        if not rows:
            return
        for mid, subject, body, done in rows:
            for part, (start, stop, prompt) in enumerate(passages(subject, body)):
                if part >= done:
                    yield (mid, key, part, start, stop, int(stop == len(body))), prompt, (subject, body)
        cursor = rows[-1][0]
        if limit is not None:
            limit -= len(rows)


def save_batch(db, batch, key):
    blobs = encode([prompt for _, prompt, _ in batch])
    if model_key() != key:
        raise ValueError("The model changed during indexing. Run embed.py again.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        # Another import may have updated a message during inference.
        for mid, source in {row[0]: src for row, _, src in batch}.items():
            current = db.execute("SELECT subject,body FROM mail WHERE id=?", (mid,)).fetchone()
            if current != source:
                raise ValueError("A message changed during indexing. Run embed.py again.")
        db.executemany("""
            INSERT INTO embeddings(mail_id,model,part,start,stop,final,vector)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(mail_id,model,part) DO NOTHING
        """, [(*row, blob) for (row, _, _), blob in zip(batch, blobs, strict=True)])


def build(db, names, key, limit=None, batch_size=16):
    check_threads(db, names)
    batch = []
    count = messages = 0
    for item in pending(db, names, key, limit):
        batch.append(item)
        messages += item[0][-1]
        if len(batch) == batch_size:
            save_batch(db, batch, key)
            count += len(batch)
            batch.clear()
            if count == batch_size or count % 100 < batch_size:
                print(f"{count} passages embedded · {messages} messages complete", flush=True)
    if batch:
        save_batch(db, batch, key)
        count += len(batch)
    print(f"{count} new vectors · {messages} messages complete")
    return count


def report(db, names, initialized=True):
    for name in names:
        total = db.execute("SELECT count(*) FROM mail WHERE list=?", (name,)).fetchone()[0]
        if not total:
            continue
        rows = db.execute("""
            SELECT e.model, sum(e.final), count(*) FROM embeddings e
            JOIN mail m ON m.id=e.mail_id WHERE m.list=? GROUP BY e.model
        """, (name,)).fetchall() if initialized else []
        if not rows:
            print(f"{name}@ · 0/{total} messages · 0 vectors")
        for model, complete, count in rows:
            print(f"{name}@ · {complete}/{total} messages · {count} vectors · {model[:38]}")


def search(db, names, key, query, top):
    check_threads(db, names)
    if not query.strip():
        raise ValueError("Empty query.")
    total, complete = db.execute(f"""
        SELECT count(*), count(e.mail_id) FROM mail m
        LEFT JOIN embeddings e ON e.mail_id=m.id AND e.model=? AND e.final=1
        WHERE m.list IN ({placeholders(names)})
    """, (key, *names)).fetchone()
    if complete < total:
        print(f"Partial index · {complete}/{total} messages fully processed."
              " Run python3 embed.py again to finish.", file=sys.stderr)
    vector = VECTOR.unpack(encode(["task: search result | query: " + query.strip()])[0])
    if model_key() != key:
        raise ValueError("The model changed during the search.")
    best = {}
    rows = db.execute(f"""
        SELECT t.root_ref,e.mail_id,e.start,e.stop,e.vector
        FROM embeddings e JOIN thread_members t ON t.mail_id=e.mail_id
        JOIN mail m ON m.id=e.mail_id
        WHERE e.model=? AND m.list IN ({placeholders(names)})
    """, (key, *names))
    for root, mid, start, stop, blob in rows:
        score = sum(map(mul, vector, VECTOR.unpack(blob)))
        if root not in best or score > best[root][0]:
            best[root] = (score, mid, start, stop)
    if not best:
        raise ValueError("No vectors for this model and these lists. Run python3 embed.py.")
    return heapq.nlargest(top, best.values())


def display(db, hits):
    for score, mid, start, stop in hits:
        name, article, date, subject, author, body = db.execute("""
            SELECT list,(SELECT min(article) FROM files WHERE mail_id=m.id),
                   date,subject,author,body FROM mail m WHERE m.id=?
        """, (mid,)).fetchone()
        label = f"#{article}" if article is not None else f"mail {mid}"
        line = f"{score:.3f} · {name}@ {label} · {date} · {author} · {subject}"
        print(line.translate(CONTROLS))
        snippet = " ".join(body[start:stop].split())
        if snippet:
            print("  " + snippet[:240].translate(CONTROLS) + ("…" if len(snippet) > 240 else ""))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--database", type=Path, default=ROOT / "data" / "openbsd.sqlite")
    cli.add_argument("--lists", nargs="+", choices=LISTS, default=LISTS)
    action = cli.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true", help="show progress without contacting Ollama")
    action.add_argument("--search", metavar="QUESTION", help="search by meaning and group results by thread")
    action.add_argument("--limit", type=int, help="maximum number of messages to process")
    cli.add_argument("--batch", type=int, default=16, help="passages per Ollama call (default 16)")
    cli.add_argument("--top", type=int, default=5, help="maximum number of threads to display")
    args = cli.parse_args()
    if args.top < 1 or args.batch < 1 or (args.limit is not None and args.limit < 1):
        cli.error("--top, --batch and --limit must be positive.")
    base = args.database.expanduser().resolve()
    if not base.is_file():
        cli.error("Database missing. Run python3 ingest.py and then python3 threads.py.")
    names = tuple(dict.fromkeys(args.lists))
    mode = "ro" if args.status or args.search is not None else "rw"
    with closing(sqlite3.connect(base.as_uri() + "?mode=" + mode, uri=True, timeout=30)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "ingest_meta" not in tables or db.execute("SELECT version FROM ingest_meta").fetchone() != (1,):
            cli.error("Database incompatible with ingest.py.")
        if not {"thread_members", "thread_dirty"} <= tables:
            cli.error("Missing thread index. Run python3 threads.py.")
        if mode == "rw":
            check_threads(db, names)
            key = model_key()
            db.executescript(SCHEMA)
            print(f"Local indexing · {key[:38]}", flush=True)
            build(db, names, key, args.limit, args.batch)
        elif "embeddings" not in tables and not args.status:
            cli.error("Missing index. Run python3 embed.py.")
        db.execute("BEGIN")
        if args.search is not None:
            display(db, search(db, names, model_key(), args.search, args.top))
        else:
            report(db, names, mode == "rw" or "embeddings" in tables)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted. Run again to resume from the last committed batch.")
    except (OSError, sqlite3.Error, ValueError) as err:
        sys.exit(f"Vector index · {err}")
