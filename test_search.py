"""Local search with a small FTS5 index and test vectors."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import sqlite3
import unittest
from unittest.mock import patch

import embed
import ingest
import search
import threads


class Search(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ingest.init(self.db)
        self.db.executescript(threads.SCHEMA)
        self.names = ("misc", "tech")
        self.add(1, "WireGuard", "pkg_add -u")
        self.add(2, "Re: WireGuard", "tunnel on Windows", parent=1)
        self.add(3, "Upgrade", "version after sysupgrade")
        self.add(4, "WireGuard", "other list", name="tech")
        with redirect_stdout(io.StringIO()):
            threads.update(self.db, self.names)

    def add(self, article, subject, body, name="misc", parent=None):
        reply = f"In-Reply-To: <{parent}>\n" if parent else ""
        raw = f"Subject: {subject}\nMessage-ID: <{article}>\n{reply}\n{body}".encode()
        with self.db:
            mid, _ = ingest.store(self.db, ingest.parse(raw, name))
            self.db.execute("INSERT INTO files VALUES(?,?,?,1,1,1,?,NULL)",
                            (f"{name}/{article}.eml", name, article, mid))

    def test_text(self):
        with patch("embed.api", side_effect=AssertionError):
            hits = search.search(self.db, "wireguard", mode="text")
        self.assertEqual(len(hits), 2)
        self.assertEqual({r["list"] for r in hits}, set(self.names))
        self.assertEqual(sum(r["messages"] for r in hits), 3)
        rows = search.search(self.db, "pkg_add -u", ("misc",), mode="text")
        self.assertEqual(rows[0]["article"], 1)
        self.assertIn("pkg_add", rows[0]["excerpt"])
        self.assertEqual(json.loads(json.dumps(rows)), rows)
        self.assertEqual(search.search(self.db, "pkg_add", ("tech",), mode="text"), [])

    def test_missing_index_and_server(self):
        with redirect_stderr(io.StringIO()) as err:
            rows = search.search(self.db, "wireguard", top=1)
        self.assertEqual(len(rows), 1)
        self.assertIn("Missing vector index", err.getvalue())
        self.db.executescript(embed.SCHEMA)
        with patch("embed.model_key", side_effect=ValueError("offline")):
            with redirect_stderr(io.StringIO()) as err:
                rows = search.search(self.db, "wireguard")
            self.assertIn("offline", err.getvalue())
            self.assertTrue(all(r["semantic_rank"] is None for r in rows))
            with self.assertRaisesRegex(ValueError, "offline"):
                search.search(self.db, "wireguard", mode="semantic")

    def test_partial_index_different_reply_same_thread(self):
        self.db.executescript(embed.SCHEMA)
        blob = embed.VECTOR.pack(1, *([0] * 767))
        self.db.execute("INSERT INTO embeddings VALUES(2,'key',0,0,6,1,?)", (blob,))
        with patch("embed.model_key", return_value="key"), patch("embed.encode", return_value=[blob]):
            with redirect_stderr(io.StringIO()) as err:
                rows = search.search(self.db, "pkg_add", ("misc",))
                semantic = search.search(self.db, "tunnel", ("misc",), mode="semantic")
        self.assertIn("1/3", err.getvalue())
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["text_rank"], rows[0]["semantic_rank"]), (1, 1))
        self.assertEqual(rows[0]["article"], 1)
        self.assertEqual(semantic[0]["article"], 2)
        self.assertEqual(semantic[0]["excerpt"], "tunnel")
        self.assertIsNone(semantic[0]["text_rank"])

    def test_fusion(self):
        a, b, c = [search.Hit(str(i), i) for i in range(3)]
        fused = list(search.fuse([a, b], [c, b], 2, {}))
        self.assertEqual(fused[0], (b, 2, 2))
        self.assertEqual(len(fused), 2)
        with patch("search.semantic", return_value=[search.Hit("misc:<1>", 1, 0, 7)]):
            rows = search.search(self.db, "version package update failure", ("misc",))
        self.assertEqual(rows[0]["article"], 1)
        self.assertEqual(rows[1]["article"], 3)

    def test_input_and_dirty_threads(self):
        with self.assertRaises(ValueError):
            search.search(self.db, "!!")
        self.assertTrue(search.search(self.db, 'wireguard " OR ( *', mode="text"))
        self.add(5, "new", "thread")
        with self.assertRaisesRegex(ValueError, "threads.py"):
            search.search(self.db, "wireguard")
        self.assertTrue(search.search(self.db, "wireguard", ("tech",), mode="text"))


if __name__ == "__main__":
    unittest.main()
