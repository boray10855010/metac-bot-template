"""Offline tests for the competition live gate (no network, no model calls)."""
import tempfile
import unittest
from pathlib import Path

from competition.gate import DEFAULT_FLAG_FILE, live_enabled


class LiveGate(unittest.TestCase):
    def flag(self, content):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = Path(d.name) / "LIVE_ENABLED"
        if content is not None:
            p.write_text(content, encoding="utf-8")
        return p

    def test_off_when_nothing_set(self):
        self.assertFalse(live_enabled({}, self.flag(None)))

    def test_env_true_enables(self):
        self.assertTrue(live_enabled({"PRAXIS_LIVE_ENABLED": "true"}, self.flag(None)))
        self.assertTrue(live_enabled({"PRAXIS_LIVE_ENABLED": "TRUE"}, self.flag(None)))

    def test_env_other_values_do_not_enable(self):
        for v in ["", "false", "1", "yes"]:
            with self.subTest(v=v):
                self.assertFalse(live_enabled({"PRAXIS_LIVE_ENABLED": v}, self.flag(None)))

    def test_flag_file_true_enables(self):
        self.assertTrue(live_enabled({}, self.flag("true\n")))
        self.assertTrue(live_enabled({}, self.flag("  true  ")))

    def test_flag_file_other_content_does_not_enable(self):
        for c in ["false", "", "True", "truee", "true false", "1"]:
            with self.subTest(c=c):
                self.assertFalse(live_enabled({}, self.flag(c)))

    def test_env_true_overrides_false_file(self):
        self.assertTrue(live_enabled({"PRAXIS_LIVE_ENABLED": "true"}, self.flag("false")))

    def test_missing_or_directory_flag_is_off(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.assertFalse(live_enabled({}, Path(d.name)))
        self.assertFalse(live_enabled({}, Path(d.name) / "nope"))

    def test_committed_flag_file_is_exactly_true(self):
        self.assertEqual(DEFAULT_FLAG_FILE.read_text(encoding="utf-8"), "true\n")
        self.assertTrue(live_enabled({}))


if __name__ == "__main__":
    unittest.main()
