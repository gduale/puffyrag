#!/usr/bin/env python3
"""Incrementally index local .eml files from gmane.py (Python 3.10+, SQLite FTS5)."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import timezone
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
import fcntl
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent
LISTS = ("tech", "misc", "ports", "bugs", "announce", "source-changes")
BATCH = 250
PARSER_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_meta(version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS mail(
    id INTEGER PRIMARY KEY,
    ref TEXT NOT NULL UNIQUE, list TEXT NOT NULL, date TEXT NOT NULL,
    author TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
    topic TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'eml',
    message_id TEXT, in_reply_to TEXT, references_json TEXT NOT NULL,
    from_address TEXT NOT NULL, date_utc TEXT, date_raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS message_ids ON mail(message_id);
CREATE INDEX IF NOT EXISTS replies ON mail(in_reply_to);
CREATE INDEX IF NOT EXISTS topics ON mail(list,topic,date);
CREATE INDEX IF NOT EXISTS dates ON mail(list,date);
CREATE TABLE IF NOT EXISTS files(
    path TEXT PRIMARY KEY, list TEXT NOT NULL, article INTEGER,
    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, parser INTEGER NOT NULL,
    mail_id INTEGER REFERENCES mail(id), error TEXT,
    CHECK((mail_id IS NULL) != (error IS NULL))
);
CREATE INDEX IF NOT EXISTS file_mail ON files(mail_id);
CREATE INDEX IF NOT EXISTS article_numbers ON files(list,article);
CREATE VIRTUAL TABLE IF NOT EXISTS idx USING fts5(
    subject,body,author, content='mail', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS idx_insert AFTER INSERT ON mail BEGIN
    INSERT INTO idx(rowid,subject,body,author) VALUES(new.id,new.subject,new.body,new.author);
END;
CREATE TRIGGER IF NOT EXISTS idx_delete AFTER DELETE ON mail BEGIN
    INSERT INTO idx(idx,rowid,subject,body,author) VALUES('delete',old.id,old.subject,old.body,old.author);
END;
CREATE TRIGGER IF NOT EXISTS idx_update AFTER UPDATE ON mail BEGIN
    INSERT INTO idx(idx,rowid,subject,body,author) VALUES('delete',old.id,old.subject,old.body,old.author);
    INSERT INTO idx(rowid,subject,body,author) VALUES(new.id,new.subject,new.body,new.author);
END;
"""


def init(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables and "ingest_meta" not in tables:
        raise ValueError("This database does not belong to ingest.py. Choose another file with --database.")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    if not tables:
        db.executescript("BEGIN;"+SCHEMA+"INSERT INTO ingest_meta VALUES(1); COMMIT;")
    if db.execute("SELECT version FROM ingest_meta").fetchone() != (1,):
        raise ValueError("Unsupported database version.")


def decode(data, charset=None):
    if isinstance(data, str):
        return data.encode("utf-8", "replace").decode()
    for enc in (charset, "utf-8", "cp1252", "latin-1"):
        if enc:
            try:
                return data.decode(enc)
            except (UnicodeError, LookupError, ValueError):
                continue
    return data.decode("utf-8", "replace")


def header(msg, key):
    value = msg.get(key, "")
    try:
        text = "".join(decode(data, charset) for data, charset in decode_header(value))
    except (ValueError, UnicodeError, LookupError):
        text = str(value)
    return " ".join(text.replace("\x00", "").split())


class HTMLText(HTMLParser):
    """Extract visible text without loading external resources."""
    def __init__(self):
        super().__init__()
        self.out = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("head", "style", "script"):
            self.skip += 1
        if tag in ("br", "p", "div", "pre", "li", "tr", "blockquote"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("head", "style", "script"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def clean(text):
    """Reduce quoted replies while preserving indentation in technical excerpts."""
    lines = text.split("\n")
    cleaned = []
    patch = False
    for line in lines:
        if line.startswith(("diff --git ", "Index: ", "@@ ", "--- ")):
            patch = True
        if not patch and line == "-- ":
            break
        if not patch and line.lstrip().startswith(">"):
            continue
        cleaned.append(line)
    result = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned)).strip("\n")
    return result if result.strip() else text.strip("\n")


def extract(part):
    mime = part.get_content_type()
    if part.get_content_maintype() == "message":
        return ""
    if part.is_multipart():
        children = part.get_payload()
        if mime == "multipart/alternative":
            children = sorted(children, key=lambda x: x.get_content_type() != "text/plain")
            for child in children:
                text = extract(child)
                if text.strip():
                    return text
            return ""
        return "\n\n".join(filter(None, (extract(child) for child in children)))

    filename = str(part.get_filename() or "")
    technical = mime in ("text/x-patch", "text/x-diff", "text/x-csrc") or (
        mime in ("text/plain", "application/octet-stream") and
        filename.lower().endswith((".diff", ".patch", ".conf", ".boot", ".log", ".out", ".local")))
    if mime not in ("text/plain", "text/html") and not technical:
        return ""
    raw = part.get_payload(decode=True) or b""
    if b"\x00" in raw and not (part.get_content_charset() or "").startswith(("utf-16", "utf-32")):
        return ""
    text = decode(raw, part.get_content_charset()).replace("\r\n", "\n").replace("\r", "\n")
    if mime == "text/html":
        html = HTMLText()
        html.feed(text)
        html.close()
        text = "".join(html.out)
    if not text.strip():
        return ""
    if technical or filename or part.get_content_disposition() == "attachment":
        return f"[{filename or mime}]\n{text}"
    return clean(text)


def ids(text):
    return re.findall(r"<[^<>\s]+>", text)


def parse(raw, name):
    msg = BytesParser(policy=policy.compat32).parsebytes(raw)
    if not msg.keys():
        raise ValueError("No message headers")
    subject = header(msg, "Subject")
    body = extract(msg)
    if not body.strip() and not (subject and header(msg, "Message-ID")):
        raise ValueError("No recognizable text or subject")
    topic = re.sub(r"^(?:(?:re|fwd?|aw):\s*)+", "", subject.lower())
    sender = header(msg, "From")
    author, address = parseaddr(sender)
    date_raw = header(msg, "Date")
    day, utc = "", None
    try:
        dt = parsedate_to_datetime(date_raw)
        day = dt.date().isoformat()
        if dt.tzinfo is not None:
            utc = dt.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    mid = next(iter(ids(header(msg, "Message-ID"))), None)
    parent = next(iter(ids(header(msg, "In-Reply-To"))), None)
    refs = ids(" ".join(str(h) for h in msg.get_all("References", [])))
    ref = name + ":" + (mid or "sha256:" + hashlib.sha256(raw).hexdigest())
    return dict(ref=ref, list=name, date=day, author=author or address or sender,
                subject=subject, body=body, topic=topic, message_id=mid, in_reply_to=parent,
                references_json=json.dumps(refs), from_address=address, date_utc=utc, date_raw=date_raw)


def store(db, record):
    current = db.execute("SELECT id FROM mail WHERE ref=?", (record["ref"],)).fetchone()
    fields = list(record)
    if current:
        updates = ",".join(f"{key}=:{key}" for key in fields if key != "ref")
        db.execute(f"UPDATE mail SET {updates} WHERE ref=:ref", record)
        return current[0], False
    params = ",".join(":" + key for key in fields)
    cur = db.execute(f"INSERT INTO mail({','.join(fields)}) VALUES({params})", record)
    return cur.lastrowid, True


def ingest_one(db, path, root, name, force):
    rel = path.relative_to(root).as_posix()
    stat = path.stat()
    stamp = (stat.st_size, stat.st_mtime_ns, PARSER_VERSION)
    old = db.execute("SELECT size,mtime_ns,parser,mail_id,error FROM files WHERE path=?", (rel,)).fetchone()
    if old and old[:3] == stamp and not force:
        return "unchanged" if not old[4] else "known_errors"

    # Propagate read and SQLite errors without committing the batch.
    raw = path.read_bytes()
    try:
        record = parse(raw, name)
    except Exception as exc:  # Isolate MIME errors in malformed files.
        error = f"{type(exc).__name__}: {exc}"[:300]
        print(f"Skipped · {rel} · {error}", file=sys.stderr)
        mid, status = None, "errors"
    else:
        mid, created = store(db, record)
        error = None
        status = "added" if created else ("updated" if old else "duplicates")

    number = int(path.stem) if re.fullmatch(r"[0-9]{1,18}", path.stem) else None
    db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?)",
               (rel, name, number, *stamp, mid, error))
    if old and old[3] is not None and old[3] != mid:
        db.execute("DELETE FROM mail WHERE id=? AND NOT EXISTS(SELECT 1 FROM files WHERE mail_id=?)",
                   (old[3], old[3]))
    return status


def paths(folder):
    # Read one directory of 1,000 article numbers at a time to bound memory use.
    for path in sorted(folder.iterdir(), reverse=True):
        if path.is_symlink():
            continue
        if path.is_dir():
            yield from paths(path)
        elif path.suffix.lower() == ".eml" and path.is_file():
            yield path


def ingest(db, root, names, force=False, limit=None):
    stats = Counter()
    changed = 0
    with db:
        for name in names:
            folder = root / name
            if not folder.is_dir() or folder.is_symlink():
                continue
            for path in paths(folder):
                status = ingest_one(db, path, root, name, force)
                stats[status] += 1
                if status in ("unchanged", "known_errors"):
                    continue
                changed += 1
                if changed % BATCH == 0:
                    db.commit()
                    if changed % 1000 == 0:
                        print(f"{changed} files processed · {name}@ · {stats['errors']} errors", flush=True)
                if limit and changed >= limit:
                    return stats
    return stats


def report(db):
    for name, files, messages, errors, start, end in db.execute("""
        SELECT f.list, count(*), count(DISTINCT f.mail_id), count(f.error),
               min(nullif(m.date,'')), max(m.date)
        FROM files f LEFT JOIN mail m ON f.mail_id=m.id
        GROUP BY f.list ORDER BY f.list"""):
        print(f"{name}@ · {files} files · {messages} messages · {errors} errors · "
              f"{start or '?'} to {end or '?'}")
    no_body = db.execute("SELECT count(*) FROM mail WHERE body=''").fetchone()[0]
    if no_body:
        print(f"{no_body} messages without readable bodies, indexed by subject and author only.")


def search(db, query, names):
    terms = re.findall(r"\w+", query)
    if not terms:
        raise ValueError("Empty search query")
    fts = " AND ".join(f'"{term}"' for term in terms)
    sql = f"""SELECT m.list,m.date,m.author,m.subject,
                     (SELECT path FROM files WHERE mail_id=m.id LIMIT 1)
              FROM idx JOIN mail m ON m.id=idx.rowid
              WHERE idx MATCH ? AND m.list IN ({','.join('?' for _ in names)})
              ORDER BY bm25(idx,3,1,1.2) LIMIT 10"""
    results = db.execute(sql, (fts, *names)).fetchall()
    for name, day, author, subject, path in results:
        print(f"{day} · {name}@ · {author} · {subject}\n  {path}")
    if not results:
        print("No results.")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--directory", type=Path, default=ROOT / "archives", help="Gmane archive directory")
    cli.add_argument("--database", type=Path, default=ROOT / "data" / "openbsd.sqlite", help="dedicated SQLite index")
    cli.add_argument("--lists", nargs="+", choices=LISTS, default=LISTS)
    cli.add_argument("--limit", type=int, help="maximum number of new or modified files to process")
    cli.add_argument("--force", action="store_true", help="reread unchanged files too")
    action = cli.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true", help="show index statistics without importing")
    action.add_argument("--search", metavar="WORDS", help="search locally without importing")
    args = cli.parse_args()
    base = args.database.expanduser().resolve()
    root = args.directory.expanduser().resolve()
    names = tuple(dict.fromkeys(args.lists))
    if args.status or args.search is not None:
        with closing(sqlite3.connect(base.as_uri()+"?mode=ro", uri=True)) as db:
            if args.status:
                report(db)
            else:
                search(db, args.search, names)
        return
    if args.limit is not None and args.limit < 1:
        cli.error("--limit must be positive")
    if not any((root / name).is_dir() for name in names):
        cli.error(f"No mailing list directories under {root}")
    base.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(base)+".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            cli.error("Another import is using this database.")
        with closing(sqlite3.connect(base, timeout=30)) as db:
            init(db)
            print(f"Local index · {base}", flush=True)
            stats = ingest(db, root, names, args.force, args.limit)
            print(" · ".join(f"{v} {k}" for k,v in stats.items()) or "No .eml files")
            report(db)
            if stats["errors"] or stats["known_errors"]:
                sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Import interrupted. Run the command again to resume from the last committed batch.")
    except (OSError, sqlite3.Error, ValueError) as err:
        sys.exit(f"Import failed · {err}")
