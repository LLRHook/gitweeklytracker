"""Offline daily export checks with explicit synthetic repositories only."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import git_tracker


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 7, 12, tzinfo=timezone.utc).astimezone(tz)


def make_repo(root, name, rows):
    """Import empty commits at local civil times with independent author offsets."""
    repo = root / name
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    history = []
    for when, author, offset in rows:
        stamp = int(datetime.fromisoformat(when).timestamp())
        history.append(
            f"commit refs/heads/main\nauthor Fiction <{author}> {stamp} {offset}\n"
            f"committer Fiction <fixture@example.test> {stamp} +0000\n"
            "data 6\nhidden\n\n"
        )
    if history:
        subprocess.run(
            ["git", "-C", str(repo), "fast-import", "--quiet"],
            input="".join(history).encode(), check=True,
        )
    return str(repo)


class TestDailyExport(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "daily.json"
        for key, value in {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }.items():
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
            else:
                self.addCleanup(os.environ.pop, key)
            os.environ[key] = value
        self.enterContext(patch.object(git_tracker, "datetime", FixedClock))
        self.email = "ember@example.test"

    def check_file(self, days, complete=True):
        doc = json.loads(self.out.read_bytes().decode("utf-8"))
        self.assertEqual(doc, {
            "format": "gitweekly.daily", "version": 1, "complete": complete,
            "days": [{"date": day, "commits": count} for day, count in days],
        })
        self.assertIs(doc["complete"], complete)
        self.assertIs(type(doc["version"]), int)
        for row in doc["days"]:
            self.assertIs(type(row["commits"]), int)

    def test_same_report_and_one_log_per_root_with_overlapping_filters(self):
        first = make_repo(self.root, "first", [
            ("2026-02-20", self.email, "+0000"),
            ("2026-03-02T00:05", self.email, "-1200"),
            ("2026-03-02T23:55", self.email, "+1400"),
            ("2026-03-03", "other@example.test", "+0000"),
            ("2026-03-05", self.email, "+0000"),
        ])
        second = make_repo(self.root, "second", [("2026-03-02", self.email, "-1200")])
        inputs = (["ember", self.email], [first, second, first])
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as run:
            legacy = git_tracker.get_git_analytics(*inputs, max_workers=1)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(self.out.exists())
            run.reset_mock()
            report = git_tracker.get_git_analytics(*inputs, max_workers=2, daily_json=self.out)
            self.assertCountEqual(
                [call.args[0][:3] for call in run.call_args_list],
                [["git", "-C", path] for path in (first, second)],
            )
            for call in run.call_args_list:
                self.assertIn("log", call.args[0])
        self.assertEqual(report, legacy)
        self.assertEqual(report.total_commits, 8)
        self.assertEqual(sum(report.daily_activity.values()), 8)
        self.check_file([("2026-03-02", 3), ("2026-03-05", 1)])

    def test_cli_keeps_terminal_output_and_accepts_explicit_destination(self):
        repo = make_repo(self.root, "sample", [("2026-03-02", self.email, "+0000")])
        with patch.object(git_tracker, "load_env_config", return_value=([self.email], [repo])):
            with redirect_stdout(io.StringIO()) as original:
                git_tracker.main([])
            self.assertFalse(self.out.exists())
            with redirect_stdout(io.StringIO()) as exported:
                git_tracker.main(["--daily-json", str(self.out)])
            self.assertEqual(original.getvalue(), exported.getvalue())
            self.check_file([("2026-03-02", 1)])
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as error:
                git_tracker.main(["--daily-json", str(self.root / "missing" / "report.json")])
            self.assertEqual(error.exception.code, 2)

    def test_no_discovery_and_missing_inputs_cannot_look_complete(self):
        make_repo(self.root, "unselected", [("2026-03-02", self.email, "+0000")])
        with patch.object(git_tracker, "_discover_repos", side_effect=AssertionError), \
                patch.object(subprocess, "Popen", side_effect=AssertionError):
            for emails, paths in (([self.email], None), ([], [str(self.root)])):
                with self.assertRaises(ValueError):
                    git_tracker.get_git_analytics(emails, paths, daily_json=self.out)
            self.assertFalse(self.out.exists())
            report = git_tracker.get_git_analytics(
                [self.email], [str(self.root), str(self.root / "missing")], daily_json=self.out
            )
            self.assertEqual(len(report.incomplete_repos), 2)
            self.check_file([], complete=False)

    def test_failed_repo_excluded_and_no_matches_stay_empty(self):
        repo = make_repo(self.root, "selected", [("2026-03-02", self.email, "+0000")])
        # Without binding Git to this exact root it would read the parent again.
        bad = Path(repo) / "broken"
        (bad / ".git").mkdir(parents=True)
        report = git_tracker.get_git_analytics(
            [self.email], [repo, str(bad)], max_workers=1, daily_json=self.out
        )
        self.assertEqual(len(report.incomplete_repos), 1)
        self.check_file([("2026-03-02", 1)], complete=False)
        git_tracker.get_git_analytics(["other@example.test"], [repo], daily_json=self.out)
        self.check_file([])

    def test_named_linked_worktree_uses_its_mailmap(self):
        repo = make_repo(self.root, "main", [("2026-03-02", "old@example.test", "+0000")])
        linked = self.root / "linked"
        subprocess.run(
            ["git", "-C", repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD"],
            check=True,
        )
        (linked / ".mailmap").write_text(
            f"Fiction <{self.email}> <old@example.test>\n", encoding="utf-8"
        )
        report = git_tracker.get_git_analytics(
            ["ember", self.email], [str(linked)], daily_json=self.out
        )
        self.assertEqual(report.total_commits, 2)
        self.check_file([("2026-03-02", 1)])

    def test_malformed_or_truncated_commit_marks_daily_data_incomplete(self):
        repo = make_repo(self.root, "sample", [])
        for raw in (b"\x1ebad\x1fFiction\x1fember@example.test\0", b"\x1epartial"):
            agg = git_tracker._parse_numstat_stream(
                [raw], repo, "sample", [self.email], collect_daily=True
            )
            with patch.object(git_tracker, "_collect_repo_data", return_value=agg):
                git_tracker.get_git_analytics([self.email], [repo], daily_json=self.out)
            self.check_file([], complete=False)
