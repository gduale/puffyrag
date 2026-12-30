"""Offline tests for message selection and citations in ask.py."""
from contextlib import redirect_stdout
import io
import json
import sqlite3
import unittest
from unittest.mock import patch

import ask
import ingest
import search
import threads


class Ask(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ingest.init(self.db)
        self.db.executescript(threads.SCHEMA)
        self.add(10, "Question", "a" * 25000 + " target term")
        self.add(11, "Re: Question", "Suggestion", 10)
        self.add(12, "Re: Question", "Confirmed", 11)
        self.add(13, "Re: Question", "Unrelated")
        with redirect_stdout(io.StringIO()):
            threads.update(self.db, ("misc",))
        self.sources = ask.context(self.db, [ask.select_thread(self.db, "misc", "11")])

    def add(self, article, subject, body, parent=None):
        ref = f"In-Reply-To: <{parent}>\n" if parent else ""
        raw = f"Subject: {subject}\nMessage-ID: <{article}>\n{ref}\n{body}".encode()
        with self.db:
            mid, _ = ingest.store(self.db, ingest.parse(raw, "misc"))
            self.db.execute("INSERT INTO files VALUES(?,?,?,1,1,1,?,NULL)",
                            (f"misc/{article}.eml", "misc", article, mid))

    def test_select_context(self):
        self.assertEqual([s["article"] for s in self.sources], [10, 11, 12])
        self.assertLessEqual(sum(len(s["excerpt"].encode()) for s in self.sources), 15000)
        with self.assertRaisesRegex(ValueError, "not found"):
            ask.select_thread(self.db, "misc", "404")
        self.add(14, "more", "reply", 12)
        with self.assertRaisesRegex(ValueError, "threads.py"):
            ask.select_thread(self.db, "misc", "11")

    def test_keep_match(self):
        hits = search.search(self.db, "target", top=1, mode="text")
        sources = ask.context(self.db, hits)
        self.assertIn("target term", sources[0]["excerpt"])
        self.assertEqual(sources[2]["excerpt"], "Confirmed")

    def test_citations(self):
        data = {"paragraphs": [{"text": "Test.", "sources": [3, 2, 3]},
                                {"text": "Next.", "sources": [2]}]}
        result = ask.assemble(data, self.sources)
        self.assertEqual(result["answer"], "Test. [1] [2]\n\nNext. [2]")
        self.assertEqual([s["article"] for s in result["sources"]], [12, 11])
        self.assertEqual([s["id"] for s in result["sources"]], [1, 2])

    def test_invalid_references(self):
        for bad in ([0], [4], [-1], [True], [], ["2"], None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ask.assemble({"paragraphs": [{"text": "Test", "sources": bad}]}, self.sources)

    def test_no_evidence(self):
        with patch("embed.api") as api:
            result = ask.answer("Why?", [])
            api.assert_not_called()
        self.assertEqual(result, ask.assemble({"paragraphs": []}, self.sources))
        self.assertEqual(result["sources"], [])

    def test_multilingual_no_evidence(self):
        for question, code in [("Pourquoi ?", "fr"), ("Why?", "en"), ("¿Por qué?", "es")]:
            with self.subTest(question=question), patch("embed.api") as api:
                self.assertEqual(ask.answer(question, [])["answer"], ask.NO_EVIDENCE[code])
                api.assert_not_called()
        result = ask.assemble({"language": "es", "paragraphs": []}, self.sources)
        self.assertEqual(result, {"answer": ask.NO_EVIDENCE["es"], "sources": []})

    def test_language_switch(self):
        messages = ask.prompt("What changed?", self.sources, "Quel problème ?")
        inputs = json.loads(messages[-1]["content"])
        self.assertEqual(inputs["question"], "What changed?")
        self.assertEqual(inputs["previous_question"], "Quel problème ?")
        self.assertIn("language", ask.schema(3)["required"])

    def test_local_only(self):
        for item in ({"name": "other"}, {"name": ask.MODEL, "remote_host": "example.org"}):
            with patch("embed.api", return_value={"models": [item]}) as api:
                with self.assertRaises(ValueError):
                    ask.answer("Why?", self.sources)
                api.assert_called_once_with("/api/tags")

    def test_chat(self):
        tags = {"models": [{"name": ask.MODEL}]}
        output = {"language": "en", "paragraphs": [{"text": "Solved.", "sources": [3]}]}
        response = {"message": {"content": json.dumps(output)}}
        with patch("embed.api", side_effect=[tags, response]) as api:
            answer = ask.answer("What was the solution?", self.sources)
        endpoint, payload = api.call_args.args
        self.assertEqual(endpoint, "/api/chat")
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        inputs = json.loads(payload["messages"][1]["content"])
        self.assertEqual(inputs["question"], "What was the solution?")
        self.assertEqual(inputs["mails"][2]["text"], "Confirmed")
        self.assertEqual(answer["sources"][0]["article"], 12)
        for bad in ({"done_reason": "length"}, {"message": {"content": "oops"}}):
            with patch("embed.api", side_effect=[tags, bad]), self.assertRaises(ValueError):
                ask.answer("What was the solution?", self.sources)


if __name__ == "__main__":
    unittest.main()
