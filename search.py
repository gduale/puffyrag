#!/usr/bin/env python3
"""Search OpenBSD threads by keyword and meaning in read-only mode."""
import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
import sys

import embed
from ingest import ROOT, LISTS
from threads import CONTROLS

# Keep short technical terms (pf, wg, fxp0) in English and French queries.
STOP = set("""
a ai au aux avec ce ces cet cette comment dans de des du en est et faire faut il
je la le les ma mes mon ne on ou par pas peut pour pourquoi que quel quelle quels
quelles qui se son sous sur un une utiliser vous
an and are for from how in is it my of on or the to what when why with
""".split())


def keywords(query):
    # Literal FTS expressions also protect names such as pkg_add.
    words = list(dict.fromkeys(re.findall(r"[^\W_]+(?:_[^\W_]+)*", query.lower())))
    if not words:
        raise ValueError("Enter a question or keywords.")
    terms = [w for w in words if w not in STOP and len(w) > 1 and w != "openbsd"]
    return [f'"{w}"' for w in (terms or words)[:64]]


@dataclass(frozen=True)
class Hit:
    root: str
    mid: int
    start: int | None = None
    stop: int | None = None


def lexical(db, names, fts, limit):
    rows = db.execute(f"""
        SELECT t.root_ref, m.id FROM idx
        JOIN mail m ON m.id=idx.rowid JOIN thread_members t ON t.mail_id=m.id
        WHERE idx MATCH ? AND m.list IN ({embed.placeholders(names)})
        ORDER BY bm25(idx,3,1,1.2), m.id
    """, (fts, *names))
    hits = {}
    for root, mid in rows:
        hits.setdefault(root, Hit(root, mid))
        if len(hits) >= limit:
            break
    return list(hits.values())


def semantic(db, names, query, limit):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone():
        raise ValueError("Missing vector index. Run python3 embed.py.")
    hits = []
    for _, mid, start, stop in embed.search(db, names, embed.model_key(), query, limit):
        root, = db.execute("SELECT root_ref FROM thread_members WHERE mail_id=?", (mid,)).fetchone()
        hits.append(Hit(root, mid, start, stop))
    return hits


def coverage(db, hits, terms):
    """Measure keyword coverage with the same FTS5 tokenizer."""
    counts = {hit.mid: 0 for hit in hits}
    sql = f"SELECT rowid FROM idx WHERE idx MATCH ? AND rowid IN ({embed.placeholders(counts)})"
    for term in terms:
        for mid, in db.execute(sql, (term, *counts)):
            counts[mid] += 1
    return {mid: count / len(terms) for mid, count in counts.items()}


def fuse(text, vectors, top, weights):
    """Weighted reciprocal rank fusion with one vote per engine per thread."""
    ranks = {}
    for engine, hits in enumerate((text, vectors)):
        for position, hit in enumerate(hits, 1):
            ranks.setdefault(hit.root, [None, None])[engine] = position

    ranked = []
    for tr, vr in ranks.values():
        # One common word in a long question contributes little to the score.
        lexical_score = weights.get(text[tr-1].mid, 1) / (20 + tr) if tr else 0
        semantic_score = 1 / (20 + vr) if vr else 0
        hit = text[tr-1] if lexical_score >= semantic_score else vectors[vr-1]
        ranked.append((lexical_score + semantic_score, hit, tr, vr))
    for _, hit, tr, vr in sorted(ranked, key=lambda row: row[0], reverse=True)[:top]:
        yield hit, tr, vr


def result(db, hit, tr, vr, fts):
    name, article, date, author, subject, ref, body, size = db.execute("""
        SELECT m.list, (SELECT min(article) FROM files WHERE mail_id=m.id),
               m.date, m.author, m.subject, m.ref, m.body,
               (SELECT count(*) FROM thread_members WHERE root_ref=?)
        FROM mail m WHERE m.id=?
    """, (hit.root, hit.mid)).fetchone()
    if hit.start is None:
        excerpt, = db.execute("""
            SELECT snippet(idx,1,char(1),'',' … ',40) FROM idx WHERE idx MATCH ? AND rowid=?
        """, (fts, hit.mid)).fetchone()
        # A long log line can push the first match past the display
        # limit even in a forty-word excerpt.
        excerpt = " ".join(excerpt.split())
        first = excerpt.find("\x01")
        if first > 160:
            excerpt = "… " + excerpt[first-140:]
        excerpt = excerpt.replace("\x01", "")
    else:
        excerpt = body[hit.start:hit.stop]
    excerpt = " ".join(excerpt.split())
    return dict(list=name, article=article, date=date, author=author, subject=subject,
                mail_id=hit.mid, ref=ref, root_ref=hit.root, messages=size,
                text_rank=tr, semantic_rank=vr,
                excerpt=excerpt[:320] + ("…" if len(excerpt) > 320 else ""))


def search(db, query, names=LISTS, top=5, mode="hybrid"):
    terms = keywords(query)
    fts = " OR ".join(terms)
    embed.check_threads(db, names)
    limit = max(50, top)
    text = lexical(db, names, fts, limit) if mode != "semantic" else []
    vectors = []
    if mode != "text":
        try:
            vectors = semantic(db, names, query, limit)
        except ValueError as exc:
            if mode != "hybrid":
                raise
            print(f"{exc} Using keyword search only.", file=sys.stderr)
    weights = coverage(db, text, terms) if text and vectors and len(terms) > 1 else {}
    return [result(db, hit, tr, vr, fts) for hit, tr, vr in fuse(text, vectors, top, weights)]


def display(results):
    if not results:
        print("No results.")
    for i, row in enumerate(results, 1):
        article = row["article"]
        label = f"#{article}" if article is not None else f"mail {row['mail_id']}"
        ranks = []
        if row["text_rank"]:
            ranks.append(f"text {row['text_rank']}")
        if row["semantic_rank"]:
            ranks.append(f"semantic {row['semantic_rank']}")
        header = f"{i}. {row['subject']} · {row['list']}@ {label} · {row['date'] or '?'}"
        details = f"   {row['author']} · {row['messages']} msg · {' + '.join(ranks)}"
        print(header.translate(CONTROLS))
        print(details.translate(CONTROLS))
        if row["excerpt"]:
            print("   " + row["excerpt"].translate(CONTROLS))
        print()


@contextmanager
def open_index(path):
    """Open a consistent read-only snapshot of messages and threads."""
    base = path.expanduser().resolve()
    if not base.is_file():
        raise ValueError("Database missing. Run python3 ingest.py and then python3 threads.py.")
    with closing(sqlite3.connect(base.as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"mail", "files", "idx", "ingest_meta"} <= tables or db.execute(
                "SELECT version FROM ingest_meta").fetchone() != (1,):
            raise ValueError("Database incompatible with ingest.py.")
        if not {"thread_members", "thread_dirty"} <= tables:
            raise ValueError("Missing thread index. Run python3 threads.py.")
        yield db


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("question", nargs="?", help="question or keywords")
    cli.add_argument("--search", metavar="QUESTION", help="alternative syntax for the query")
    cli.add_argument("--database", type=Path, default=ROOT / "data" / "openbsd.sqlite")
    cli.add_argument("--lists", nargs="+", choices=LISTS, default=LISTS)
    cli.add_argument("--top", type=int, default=5, help="maximum number of threads (default 5)")
    cli.add_argument("--mode", choices=("hybrid", "text", "semantic"), default="hybrid")
    cli.add_argument("--json", action="store_true", help="print results as JSON")
    args = cli.parse_args()
    if (args.question is None) == (args.search is None):
        cli.error("Provide exactly one question, directly or with --search.")
    if args.top < 1:
        cli.error("--top must be positive.")
    names = tuple(dict.fromkeys(args.lists))
    with open_index(args.database) as db:
        rows = search(db, args.question or args.search or "", names, args.top, args.mode)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        display(rows)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Search interrupted.")
    except (OSError, sqlite3.Error, ValueError) as err:
        sys.exit(f"Search failed · {err}")
