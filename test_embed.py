"""Offline embed.py tests without a model or local server."""
from contextlib import redirect_stderr, redirect_stdout
import io
import sqlite3
import unittest
from unittest.mock import patch

import embed
import ingest
import threads


class Embeddings(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ingest.init(self.db)
        self.db.executescript(threads.SCHEMA)
        self.db.executescript(embed.SCHEMA)
        self.names = ("misc", "tech")
        self.stdout = redirect_stdout(io.StringIO())
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)
        api = patch("embed.api", side_effect=self.api)
        self.mock = api.start()
        self.addCleanup(api.stop)
        self.digest = "test"
        self.key = embed.model_key()

    def api(self, endpoint, payload=None):
        if endpoint == "/api/tags":
            return {"models": [{"name": embed.MODEL, "digest": self.digest}]}
        self.assertEqual(endpoint, "/api/embed")
        self.assertFalse(payload["truncate"])
        def vector(text):
            pair = [3, 0] if "wifi" in text else [0, 4]
            return pair + [0] * 766
        return {"embeddings": [vector(text) for text in payload["input"]]}

    def add(self, key, body, parent=None, name="misc"):
        ref = f"In-Reply-To: <{parent}>\n" if parent else ""
        raw = f"Message-ID: <{key}>\nSubject: test\n{ref}\n{body}".encode()
        with self.db:
            return ingest.store(self.db, ingest.parse(raw, name))[0]

    def build(self, **kw):
        threads.update(self.db, self.names)
        return embed.build(self.db, self.names, self.key, **kw)

    def test_coverage(self):
        for body in ("", "a" * 1501, "à🦊 xyz\n" * 1000, "x" * 5000):
            end = 0
            for start, stop, prompt in embed.passages("é" * 500, body):
                self.assertLessEqual(start, end)
                self.assertGreaterEqual(stop, end)
                self.assertLess(len(prompt.encode()), 2048)
                self.assertTrue(prompt.endswith(body[start:stop]))
                end = stop
            self.assertEqual(end, len(body))

    def test_incremental(self):
        mid = self.add("a", "foo")
        self.add("b", "bar")
        with self.assertRaisesRegex(ValueError, "threads.py"):
            embed.build(self.db, self.names, self.key)
        self.assertEqual(self.build(limit=1), 1)
        self.assertEqual(self.build(), 1)
        self.mock.reset_mock()
        self.assertEqual(self.build(), 0)
        self.mock.assert_not_called()
        self.add("a", "foo")
        self.assertEqual(self.build(), 0)
        self.add("a", "foo " * 500)
        self.assertEqual(self.build(), 2)
        with self.db:
            self.db.execute("DELETE FROM mail WHERE id=?", (mid,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM embeddings").fetchone(), (1,))

    def test_restart_long_mail(self):
        self.add("a", "x" * 5000)
        real = embed.encode
        with patch("embed.encode", side_effect=[real(["x"]), ValueError("stop")]):
            with self.assertRaisesRegex(ValueError, "stop"):
                self.build(batch_size=1)
        self.assertEqual(self.db.execute("SELECT count(*),sum(final) FROM embeddings").fetchone(), (1, 0))
        self.assertEqual(self.build(), 3)
        self.assertEqual(self.db.execute("SELECT count(*),sum(final) FROM embeddings").fetchone(), (4, 1))

    def test_search_distinct_threads(self):
        self.add("a", "other")
        mid = self.add("b", "wifi", "a")
        self.add("c", "other")
        self.add("d", "wifi", name="tech")
        self.build()
        hits = embed.search(self.db, ("misc",), self.key, "wifi", 5)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0][:2], (1, mid))
        self.assertEqual(hits[1][0], 0)
        self.digest = "second"
        self.key = embed.model_key()
        with redirect_stderr(io.StringIO()) as err, self.assertRaisesRegex(ValueError, "No vectors"):
            embed.search(self.db, self.names, self.key, "wifi", 5)
        self.assertIn("Partial index", err.getvalue())
        self.assertEqual(self.build(), 4)

    def test_invalid_vectors(self):
        for bad in ([], [[0]], [[0] * 768], [[float("nan")] * 768]):
            with patch("embed.api", return_value={"embeddings": bad}), self.assertRaises(ValueError):
                embed.encode(["test"])

    def test_concurrent_edit(self):
        self.add("a", "before")
        def changed(prompts):
            self.add("a", "after")
            return [bytes(embed.VECTOR.size)]
        with patch("embed.encode", side_effect=changed), self.assertRaisesRegex(ValueError, "changed"):
            self.build()
        self.assertEqual(self.db.execute("SELECT count(*) FROM embeddings").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
