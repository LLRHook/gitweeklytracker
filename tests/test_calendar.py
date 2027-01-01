"""Exercise the count-only route using only local synthetic histories."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import git_tracker as gt


def stamp(iso):
    return int(datetime.fromisoformat(iso).timestamp())


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "PRIVATE root"
        self.file = self.tmp / "PRIVATE result.json"
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
        }))
        subprocess.run(["git", "init", "-q", "-b", "main", self.root], check=True)
        self.period = gt.Calendar(date(2026, 3, 7), date(2026, 3, 10), timezone.utc)
        self.emails = ["PRIVATE@example.test", "@example.test"]

    def history(self, *instants):
        # Distinct committer and author years. HEAD is deliberately much older.
        records = []
        for index, instant in enumerate(instants):
            author = "other@elsewhere.test" if instant is None else "PRIVATE@example.test"
            when = stamp(instant or "2026-03-07T12:00:00Z")
            records.append(
                f"commit refs/heads/main\nauthor Private <{author}> {when} +1100\n"
                f"committer Test <test@example.test> {1600000000 + index} +0000\n"
                "data 7\nPRIVATE\n\n"
            )
        subprocess.run(["git", "-C", self.root, "fast-import", "--quiet"],
                       input="".join(records).encode(), check=True)

    def check(self, rows, complete=True):
        self.assertEqual(json.loads(self.file.read_bytes()), {
            "format": "gitweekly.daily", "version": 1, "complete": complete,
            "days": [{"date": day, "commits": count} for day, count in rows],
        })

    def test_author_interval_dedup_and_no_diff(self):
        self.history("2026-03-06T23:59:59Z", "2026-03-07T00:00:00Z", None,
                     "2026-03-09T23:59:59Z", "2026-03-10T00:00:00Z")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as proc:
            roots = [str(self.root), str(self.root) + "/."]
            self.assertTrue(gt.export_calendar(self.file, self.emails, roots, self.period))
        self.assertEqual(proc.call_count, 1)
        argv = proc.call_args.args[0]
        self.assertIn("--format=tformat:%at", argv)
        self.assertIn("--no-patch", argv)
        self.assertFalse(any(s.startswith(("--numstat", "--since", "--until")) for s in argv))
        self.check([("2026-03-07", 1), ("2026-03-08", 0), ("2026-03-09", 1)])

    def test_dst_and_zone(self):
        period = gt._calendar_args(["2026-03-08", "2026-03-10"], "America/New_York")
        self.history("2026-03-08T04:59:59Z", "2026-03-08T05:00:00Z", "2026-03-09T03:59:59Z",
                     "2026-03-09T04:00:00Z", "2026-03-10T04:00:00Z")
        self.assertTrue(gt.export_calendar(self.file, self.emails, [str(self.root)], period))
        self.check([("2026-03-08", 2), ("2026-03-09", 1)])

    def test_fold_counts_both_instants(self):
        period = gt._calendar_args(["2026-11-01", "2026-11-02"], "America/New_York")
        self.history("2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00")
        self.assertTrue(gt.export_calendar(self.file, self.emails, [str(self.root)], period))
        self.check([("2026-11-01", 2)])

    def test_new_repository(self):
        self.assertTrue(gt.export_calendar(self.file, self.emails, [str(self.root)], self.period))
        self.check([("2026-03-07", 0), ("2026-03-08", 0), ("2026-03-09", 0)])

    def test_empty_filters_and_implicit_roots_rejected(self):
        for emails, roots in [([], []), ([" "], [str(self.root)]), (self.emails, None)]:
            with self.subTest(emails=emails), self.assertRaises(ValueError):
                gt.export_calendar(self.file, emails, roots, self.period)
        self.assertFalse(self.file.exists())

    def test_missing_root_and_broken_git_never_fill_zero(self):
        self.history("2026-03-08T05:15:00Z")
        broken = self.tmp / "broken"
        (broken / ".git").mkdir(parents=True)
        roots = [str(self.root), str(self.tmp / "missing"), str(broken)]
        self.assertFalse(gt.export_calendar(self.file, self.emails, roots, self.period, max_workers=2))
        self.check([("2026-03-08", 1)], False)
        self.assertFalse(gt.export_calendar(self.file, self.emails, [roots[1]], self.period))
        self.check([], False)

    def test_malformed_stream_discards_entire_root(self):
        row = str(stamp("2026-03-08T00:00:00Z")).encode() + b"\n"
        self.assertEqual(gt._calendar_counts([row[:2], row[2:] + row], self.period),
                         Counter({date(2026, 3, 8): 2}))
        for bad in (b"bad\n", b"\n", b"9" * 21, b"999999999999999999\n", row[:-1]):
            self.assertIsNone(gt._calendar_counts([row, bad], self.period))

    def run_cli(self, args, roots=None):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(gt, "load_env_config", return_value=(self.emails, roots or [str(self.root)])),
              redirect_stdout(out), redirect_stderr(err)):
            try:
                gt.main(args)
                code = 0
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("PRIVATE", out.getvalue() + err.getvalue())
        return code

    def test_cli_exit_codes(self):
        args = ["--calendar", "2026-03-07", "2026-03-10", "--zone", "UTC",
                "--daily-json", str(self.file)]
        self.assertEqual(self.run_cli(args), 0)
        self.assertEqual(self.run_cli(args, [str(self.tmp)]), 1)
        self.check([], False)

    def test_cli_preserves_target_when_invalid(self):
        self.file.write_bytes(b"previous")
        dest = ["--daily-json", str(self.file)]
        valid = ["--calendar", "2026-03-07", "2026-03-10"]
        for args in (valid, ["--zone", "UTC"] + dest, valid + ["--zone", "bad/zone"] + dest,
                     ["--calendar", "20260307", "2026-03-10"] + dest,
                     ["--calendar", "2026-03-07", "2026-03-07"] + dest):
            self.assertEqual(self.run_cli(args), 2)
            self.assertEqual(self.file.read_bytes(), b"previous")

    def test_atomic_publish_error(self):
        self.file.write_bytes(b"previous")
        files = set(self.tmp.iterdir())
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            gt.export_calendar(self.file, self.emails, [str(self.root)], self.period)
        self.assertEqual(self.file.read_bytes(), b"previous")
        self.assertEqual(set(self.tmp.iterdir()), files)


if __name__ == "__main__":
    unittest.main()
