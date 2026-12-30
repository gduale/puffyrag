"""Offline thread reconstruction tests using the ingest.py database."""
from contextlib import redirect_stdout
import io
import sqlite3
import unittest

import ingest
import threads


class Threads(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ingest.init(self.db)
        self.out = io.StringIO()

    def add(self, key, parent=None, refs=(), name="misc", article=None):
        headers = ["Subject: Same subject", f"From: {key}@example.org"]
        if key:
            headers.append(f"Message-ID: <{key}>")
        if parent:
            headers.append(f"In-Reply-To: <{parent}>")
        if refs:
            headers.append("References: " + " ".join(f"<{r}>" for r in refs))
        raw = ("\n".join(headers) + "\n\nBody " + key).encode()
        with self.db:
            mid, _ = ingest.store(self.db, ingest.parse(raw, name))
            if article:
                self.db.execute("INSERT INTO files VALUES (?, ?, ?, 1, 1, 1, ?, NULL)",
                                (f"{name}/{article}.eml", name, article, mid))

    def build(self, *names):
        with redirect_stdout(self.out):
            threads.update(self.db, names or ingest.LISTS)
        return self.db.execute("""
            SELECT m.ref,t.root_ref,t.parent_ref,t.depth
            FROM mail m JOIN thread_members t ON m.id=t.mail_id ORDER BY m.ref
        """).fetchall()

    def test_first_run_and_display(self):
        self.add("c", "b", ("a", "b"), article=3)
        self.add("b", refs=("a",), article=2)
        self.add("a", article=1)
        self.db.executescript(threads.SCHEMA)
        rows = self.build()
        self.assertEqual(rows, [
            ("misc:<a>", "misc:<a>", None, 0),
            ("misc:<b>", "misc:<a>", "misc:<a>", 1),
            ("misc:<c>", "misc:<a>", "misc:<b>", 2)])
        before = self.db.total_changes
        self.assertEqual(self.build(), rows)
        self.assertEqual(self.db.total_changes, before)
        with redirect_stdout(self.out):
            threads.show(self.db, "misc", "2", True)
        output = self.out.getvalue()
        self.assertIn("#3 → #2", output)
        self.assertLess(output.index("Body a"), output.index("Body b"))
        self.assertLess(output.index("Body b"), output.index("Body c"))

    def test_late_parent_update_delete(self):
        self.db.executescript(threads.SCHEMA)
        self.add("a")
        self.add("c", "b", ("a", "b"), article=3)
        self.add("d", "b")
        self.assertEqual(self.build()[2], ("misc:<d>", "misc:<a>", "misc:<b>", 2))
        self.add("b", "x")
        with self.assertRaisesRegex(ValueError, "out of date"):
            threads.show(self.db, "misc", 3, False)
        self.assertEqual(self.build()[2], ("misc:<c>", "misc:<x>", "misc:<b>", 2))
        self.add("b", "a")
        self.assertEqual(self.build()[2][1], "misc:<a>")
        with self.db:
            self.db.execute("DELETE FROM mail WHERE ref='misc:<b>'")
        self.assertEqual(len(self.build()), 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM thread_members").fetchone(), (3,))
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_separate_lists_and_unrelated_subjects(self):
        self.db.executescript(threads.SCHEMA)
        self.add("a")
        self.add("b")
        self.add("")
        self.add("b", "a", name="tech")
        rows = self.build("misc")
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(ref == root for ref, root, _, _ in rows))
        self.assertEqual(self.build()[-1], ("tech:<b>", "tech:<a>", "tech:<a>", 1))

    def test_cycle_self_and_priority(self):
        self.db.executescript(threads.SCHEMA)
        self.add("d", "c", ("a", "b"))
        self.add("b", "c")
        self.add("c", "b")
        self.add("a", "a")
        self.assertEqual(self.build(), [
            ("misc:<a>", "misc:<a>", None, 0),
            ("misc:<b>", "misc:<b>", None, 0),
            ("misc:<c>", "misc:<b>", "misc:<b>", 1),
            ("misc:<d>", "misc:<b>", "misc:<c>", 2)])

    def test_deep_thread(self):
        links = {str(i): str(i - 1) for i in range(1, 2501)}
        self.assertEqual(list(threads.resolve({"2500": 1}, links)), [(1, "0", "2499", 2500)])


if __name__ == "__main__":
    unittest.main()
