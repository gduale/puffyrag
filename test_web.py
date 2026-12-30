"""Test the web server with a temporary database and no network or Ollama."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import ingest
import threads
import web


class Web(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name) / "test.sqlite"
        db = sqlite3.connect(self.base)
        self.addCleanup(db.close)
        ingest.init(db)
        db.executescript(threads.SCHEMA)
        with db:
            for article, name, headers, body in [
                    (10, "misc", "", "WireGuard configuration"),
                    (11, "misc", "In-Reply-To: <10>\n", "Confirmed"),
                    (12, "tech", "", "Driver discussion")]:
                raw = f"Message-ID: <{article}>\nSubject: Test\n{headers}\n{body}".encode()
                mid, _ = ingest.store(db, ingest.parse(raw, name))
                db.execute("INSERT INTO files VALUES(?,?,?,1,1,1,?,NULL)",
                           (f"{name}/{article}.eml", name, article, mid))
        with redirect_stdout(io.StringIO()):
            threads.update(db, ("misc", "tech"))

    def run_query(self, path, **data):
        return web.query(self.base, web.ask.MODEL, "/api/" + path, data)

    def test_browse_and_read(self):
        recent = self.run_query("recent", list="misc")
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["messages"], 2)
        results = self.run_query("search", question="wireguard", mode="text")
        thread = self.run_query("thread", mid=results[0]["mail_id"])
        self.assertEqual([m["article"] for m in thread], [10, 11])
        self.assertEqual(thread[1]["parent"], thread[0]["mail_id"])

    def test_follow_up(self):
        with patch("ask.answer", return_value={"answer": "Test"}) as respond:
            self.run_query("ask", question="What next?", previous="WireGuard", mode="text")
            question, sources, _ = respond.call_args.args
            self.assertEqual(question, "What next?")
            self.assertEqual(respond.call_args.kwargs["previous"], "WireGuard")
            self.assertEqual([s["article"] for s in sources], [10, 11])
            self.run_query("ask", mid=sources[1]["mail_id"], question="Summarize")
            self.assertEqual(len(respond.call_args.args[1]), 2)
            with self.assertRaises(ValueError):
                self.run_query("ask", mid=sources[1]["mail_id"], question="Summarize", list="tech")

    def test_offline(self):
        with patch("embed.api", side_effect=ValueError("offline")):
            info = web.status(self.base, web.ask.MODEL)
            self.assertFalse(info["online"])
            self.assertEqual(len(info["lists"]), 2)
            self.assertTrue(self.run_query("search", question="driver", mode="text"))
            self.assertEqual(self.run_query("ask", question="absent", mode="text")["sources"], [])

    def test_invalid_queries(self):
        for params in ({"list": "other"}, {"top": 0}, {"top": True}, {"mode": "bad"},
                       {"mid": -1}, {"mid": 400}, {"previous": []}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.run_query("ask", question="Test", **params)
        with self.assertRaises(ValueError):
            self.run_query("search", question="x" * 1801)

    def test_read_only(self):
        with web.search.open_index(self.base) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("CREATE TABLE forbidden(x)")


if __name__ == "__main__":
    unittest.main()
