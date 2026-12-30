#!/usr/bin/env python3
"""Build and browse threads from messages indexed by ingest.py."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from ingest import ROOT, LISTS


# Prevent the terminal from interpreting control sequences in messages.
CONTROLS = {code: None for code in (*range(32), *range(127, 160)) if code not in (9, 10)}


# Triggers mark lists for rebuilding on the next run.
# A newly imported ancestor can change an entire existing thread.
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS thread_members(
    mail_id INTEGER PRIMARY KEY REFERENCES mail(id) ON DELETE CASCADE,
    root_ref TEXT NOT NULL,
    parent_ref TEXT,
    depth INTEGER NOT NULL CHECK(depth >= 0)
);
CREATE INDEX IF NOT EXISTS thread_roots ON thread_members(root_ref);
CREATE TABLE IF NOT EXISTS thread_dirty(list TEXT PRIMARY KEY);
INSERT OR IGNORE INTO thread_dirty SELECT DISTINCT list FROM mail;
CREATE TRIGGER IF NOT EXISTS thread_insert AFTER INSERT ON mail BEGIN
    INSERT OR IGNORE INTO thread_dirty VALUES(new.list);
END;
CREATE TRIGGER IF NOT EXISTS thread_delete AFTER DELETE ON mail BEGIN
    INSERT OR IGNORE INTO thread_dirty VALUES(old.list);
END;
CREATE TRIGGER IF NOT EXISTS thread_update
AFTER UPDATE OF list,ref,in_reply_to,references_json ON mail
WHEN old.list != new.list OR old.ref != new.ref
  OR old.in_reply_to IS NOT new.in_reply_to OR old.references_json != new.references_json
BEGIN
    INSERT OR IGNORE INTO thread_dirty VALUES(old.list);
    INSERT OR IGNORE INTO thread_dirty VALUES(new.list);
END;
COMMIT;
"""

UPSERT = """
INSERT INTO thread_members(mail_id, root_ref, parent_ref, depth) VALUES(?,?,?,?)
ON CONFLICT(mail_id) DO UPDATE SET
    root_ref=excluded.root_ref, parent_ref=excluded.parent_ref, depth=excluded.depth
WHERE root_ref != excluded.root_ref OR parent_ref IS NOT excluded.parent_ref
   OR depth != excluded.depth
"""


def parents(db, name):
    """Assign one parent per message. Keep missing IDs as virtual nodes."""
    messages = {}
    links = {}
    inferred = {}
    prefix = name + ":"
    rows = db.execute("""
        SELECT id,ref,in_reply_to,references_json FROM mail
        WHERE list=? ORDER BY id
    """, (name,))
    for mid, ref, reply, raw in rows:
        messages[ref] = mid
        refs = [prefix + item for item in json.loads(raw) if prefix + item != ref]
        parent = prefix + reply if reply else None
        if not parent or parent == ref:
            parent = refs[-1] if refs else None
        links[ref] = parent

        # Infer a chain only up to the selected parent. A message's own
        # headers take precedence over hints from its descendants.
        if parent in refs:
            for older, newer in zip(refs, refs[1:refs.index(parent) + 1]):
                if older != newer:
                    inferred.setdefault(newer, older)
    for child, parent in inferred.items():
        if not links.get(child):
            links[child] = parent
    return messages, links


def resolve(messages, links):
    """Use iterative traversal and memoization to handle deeply nested threads."""
    known = {}
    for ref, mid in messages.items():
        path = {}
        node = ref
        while node not in known:
            if node in path:
                # Break cycles at the same point regardless of import order.
                root = min(list(path)[path[node]:])
                links[root] = None
                node = ref
                path.clear()
                continue
            parent = links.get(node)
            if parent is None:
                known[node] = (node, 0)
                break
            path[node] = len(path)
            node = parent
        root, depth = known[node]
        for child in reversed(path):
            depth += 1
            known[child] = (root, depth)
        yield mid, root, links[ref], depth


def update(db, names):
    for name in names:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM thread_dirty WHERE list=?", (name,)).fetchone():
                continue
            messages, links = parents(db, name)
            count = db.executemany(UPSERT, resolve(messages, links)).rowcount
            del messages, links
            db.execute("DELETE FROM thread_dirty WHERE list=?", (name,))
        print(f"{name}@ · {count} thread assignments added or updated")


def report(db, names):
    for name in names:
        total, indexed, roots, missing = db.execute("""
            SELECT count(*), count(t.mail_id), count(DISTINCT t.root_ref),
                   count(t.parent_ref) - count(p.id)
            FROM mail m LEFT JOIN thread_members t ON t.mail_id=m.id
            LEFT JOIN mail p ON p.ref=t.parent_ref WHERE m.list=?
        """, (name,)).fetchone()
        dirty = db.execute("SELECT 1 FROM thread_dirty WHERE list=?", (name,)).fetchone()
        if total or dirty:
            suffix = " · run python3 threads.py to update" if dirty else ""
            print(f"{name}@ · {roots} threads · {indexed}/{total} messages assigned"
                  f" · {missing} replies without a local parent{suffix}")


def show(db, name, article, full):
    if db.execute("SELECT 1 FROM thread_dirty WHERE list=?", (name,)).fetchone():
        raise ValueError(f"{name}@ is out of date. Run python3 threads.py.")
    row = db.execute("""
        SELECT t.root_ref FROM files f JOIN thread_members t ON t.mail_id=f.mail_id
        WHERE f.list=? AND f.article=?
    """, (name, article)).fetchone()
    if not row:
        raise ValueError(f"Article {name}@ #{article} not found in the thread index.")
    rows = db.execute("""
        SELECT t.depth, m.date, m.author, m.subject, m.ref, t.parent_ref,
               (SELECT min(article) FROM files WHERE mail_id=m.id),
               CASE WHEN ? THEN m.body END
        FROM thread_members t JOIN mail m ON m.id=t.mail_id
        WHERE t.root_ref=?
        ORDER BY t.depth, coalesce(m.date_utc, m.date), m.id
    """, (full, row[0])).fetchall()
    labels = {r[4]: f"#{r[6]}" if r[6] is not None else r[4] for r in rows}
    root = labels.get(row[0], row[0] + " (missing)")
    print(f"{name}@ · {len(rows)} messages · root {root}".translate(CONTROLS))
    for depth, day, author, subject, ref, parent, _, body in rows:
        reply = ""
        if parent:
            reply = " → " + labels.get(parent, parent + " (missing)")
        indent = "  " * min(depth, 12)
        line = f"{indent}{labels[ref]}{reply} · {day or '?'} · {author} · {subject}"
        print(line.translate(CONTROLS))
        if full:
            print((body or "[no readable text]").translate(CONTROLS), end="\n\n")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--database", type=Path, default=ROOT / "data" / "openbsd.sqlite")
    action = cli.add_mutually_exclusive_group()
    action.add_argument("--lists", nargs="+", choices=LISTS, help="update only these lists")
    action.add_argument("--status", action="store_true", help="show statistics without changing the index")
    action.add_argument("--thread", nargs=2, metavar=("LIST", "ARTICLE"),
                        help="show the thread for a Gmane article, e.g. misc 277570")
    cli.add_argument("--text", action="store_true", help="include message bodies with --thread")
    args = cli.parse_args()
    if args.text and not args.thread:
        cli.error("--text requires --thread")
    if args.thread and (args.thread[0] not in LISTS or not args.thread[1].isdecimal()):
        cli.error("--thread expects a list and article number, e.g. misc 277570")
    base = args.database.expanduser().resolve()
    if not base.is_file():
        cli.error(f"Database missing ({base}). Run python3 ingest.py first.")
    mode = "ro" if args.status or args.thread else "rw"
    with closing(sqlite3.connect(base.as_uri() + "?mode=" + mode, uri=True, timeout=30)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "ingest_meta" not in tables or db.execute("SELECT version FROM ingest_meta").fetchone() != (1,):
            cli.error("Database incompatible with ingest.py.")
        if "thread_members" not in tables:
            if mode == "ro":
                cli.error("Missing thread index. Run python3 threads.py first.")
            with db:
                db.executescript(SCHEMA)
        names = tuple(dict.fromkeys(args.lists or LISTS))
        if mode == "rw":
            update(db, names)
        db.execute("BEGIN")
        if args.thread:
            show(db, *args.thread, args.text)
        else:
            report(db, names)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted. Run the command again to resume.")
    except (OSError, sqlite3.Error, ValueError) as err:
        sys.exit(f"Threads · {err}")
