"""Offline tests. Run with python3 -m unittest."""
import io
import mailbox
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import gmane
import export_mbox


RAW = b"Message-ID: <test@example.invalid>\r\n\r\nFrom a\r\n.dot\r\n\xff\r\n"


class Fake:
    def __init__(self):
        self.last = 5
        self.calls = []
        self.failure = None

    def close(self):
        pass

    def select(self, name):
        return 1, self.last

    def get(self, name, number):
        self.calls.append((name, number))
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure
        return None if number == 4 else RAW


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.reader = Path(tmp.name), Fake()

    def run_batch(self, limit=None, names=("tech",)):
        with patch("gmane.time.sleep") as pauses, redirect_stdout(io.StringIO()):
            gmane.collect(self.root, names, limit, 0, self.reader)
        return [c.args[0] for c in pauses.call_args_list]

    def test_wire(self):
        src = b"220 10 <test@example.invalid> article\r\n" + RAW.replace(b".dot", b"..dot")
        self.assertEqual(gmane.article(io.BytesIO(src + b".\r\n"), 10), RAW)
        with self.assertRaises(ConnectionError):
            gmane.article(io.BytesIO(src), 10)
        self.assertIsNone(gmane.article(io.BytesIO(b"423 gone\r\n"), 10))
        with self.assertRaises(gmane.Stop):
            gmane.article(io.BytesIO(b"400 slow down\r\n"), 10)

    def test_resume_and_update(self):
        self.run_batch(2)
        self.reader.last = 7
        self.run_batch()
        self.run_batch()
        self.assertEqual([num for _, num in self.reader.calls], [5,4,6,7,3,2,1])
        self.assertEqual(gmane.load(self.root)["lists"]["tech"]["missing"], 1)
        self.assertEqual(len(list(self.root.rglob("*.eml"))), 6)

    def test_resume_french_checkpoint(self):
        old = self.root / "etat.json"
        old.write_text('{"version":1,"listes":{"tech":{"mails":1,"absents":0,"haut":5,'
                       '"bas":5}},"requêtes":1,"reprise":0}', encoding="utf-8")
        self.run_batch(1)
        self.assertEqual(self.reader.calls, [("tech", 4)])
        self.assertEqual(gmane.load(self.root)["lists"]["tech"]["low"], 4)
        self.assertTrue(old.exists())

    def test_cooldown(self):
        self.reader.last = 205
        with patch("gmane.time.time", return_value=1000):
            self.assertEqual(self.run_batch(201), [10, 10])

    def test_missing_and_local_files_do_not_count(self):
        self.reader.last = 103
        gmane.atomic(gmane.eml(self.root, "tech", 103), RAW)
        with patch("gmane.time.time", return_value=1000):
            # One existing file and one missing article (#4) out of 101.
            self.assertEqual(self.run_batch(101), [])
            self.assertEqual(gmane.load(self.root)["downloaded"], 99)
            self.assertEqual(self.run_batch(2), [10])

    def test_legacy_state_and_restart_during_pause(self):
        gmane.save(self.root, {"version": 1, "lists": {"misc": {"mails": 99, "missing": 2}},
                               "requests": 101, "resume_at": 0})
        with patch("gmane.time.time", return_value=1000):
            self.assertEqual(self.run_batch(1), [])
            self.assertEqual(gmane.load(self.root)["resume_at"], 1010)
        with patch("gmane.time.time", return_value=1004):
            self.assertEqual(self.run_batch(2), [6])

    def test_retry(self):
        self.reader.failure = ConnectionResetError("test")
        waits = self.run_batch(1)
        self.assertGreater(waits[-1], 59)
        self.assertEqual(self.reader.calls, [("tech",5),("tech",5)])

    def test_stop(self):
        self.reader.failure = gmane.Stop("400")
        with self.assertRaises(gmane.Stop):
            self.run_batch()
        state = gmane.load(self.root)
        self.assertNotIn("high", state["lists"]["tech"])
        self.assertGreater(state["resume_at"]-gmane.time.time(),1799)

    def test_restart_after_write_and_lock(self):
        with gmane.exclusive(self.root):
            with self.assertRaises(gmane.Stop), gmane.exclusive(self.root):
                pass
        gmane.atomic(gmane.eml(self.root, "tech", 5), RAW)
        self.run_batch(1)
        self.assertEqual(self.reader.calls, [])
        self.run_batch(1, ("tech","misc"))
        self.assertEqual(self.reader.calls, [("misc",5)])

    def test_mbox(self):
        self.run_batch()
        dest = self.root / "example.mbox"
        self.assertEqual(export_mbox.export(self.root,"tech",dest),4)
        with self.assertRaises(FileExistsError):
            export_mbox.export(self.root,"tech",dest)
        box = mailbox.mbox(dest, create=False)
        try:
            self.assertEqual(len(box),4)
        finally:
            box.close()


if __name__ == "__main__":
    unittest.main()
