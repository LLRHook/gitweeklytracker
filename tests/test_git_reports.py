"""Regression and semantic-parity tests for git_tracker.py and git-weekly-report.sh.

Uses only throwaway synthetic repositories (in TemporaryDirectory) and mocked
git streams. Never scans real user directories.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import git_tracker  # noqa: E402


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=full_env,
        check=True,
    )
    return proc.stdout


def _commit(
    repo: Path,
    message: str,
    author_name: str,
    author_email: str,
    when: datetime,
    allow_empty: bool = False,
) -> None:
    iso = when.isoformat()
    env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "GIT_AUTHOR_DATE": iso,
        "GIT_COMMITTER_DATE": iso,
    }
    args = ["commit", "-m", message]
    if allow_empty:
        args.append("--allow-empty")
    _git(repo, *args, env=env)


def _reference_collect_legacy(
    repos: list[str],
    emails: list[str],
    since_iso: str,
    until_iso: str,
) -> dict:
    """Reference implementation matching shortstat + name-only logic."""
    per_repo = []
    day_counts = {d: 0 for d in git_tracker.DAY_NAMES}
    file_counts: dict[str, int] = {}
    all_dates: set[date] = set()

    for repo in repos:
        repo_name = os.path.basename(repo.rstrip("/\\"))
        for email in emails:
            out = git_tracker._run_git(
                repo,
                [
                    "log",
                    "--fixed-strings",
                    "--no-show-signature",
                    f"--author={email}",
                    f"--since={since_iso}",
                    f"--until={until_iso}",
                    "--format=COMMIT:%H|%ai|%s",
                    "--shortstat",
                ],
            )
            commits = 0
            insertions = 0
            deletions = 0
            files_changed = 0
            dates = []
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("COMMIT:"):
                    commits += 1
                    parts = line.split("|")
                    if len(parts) >= 2:
                        d_part = parts[1].split()[0]
                        dates.append(datetime.strptime(d_part, "%Y-%m-%d").date())
                else:
                    m = re.search(r"(\d+) file", line)
                    if m:
                        files_changed += int(m.group(1))
                    m = re.search(r"(\d+) insertion", line)
                    if m:
                        insertions += int(m.group(1))
                    m = re.search(r"(\d+) deletion", line)
                    if m:
                        deletions += int(m.group(1))

            if commits > 0:
                per_repo.append(
                    (repo_name, email, commits, insertions, deletions, files_changed)
                )
                for d in dates:
                    day_counts[git_tracker.DAY_NAMES[d.weekday()]] += 1
                    all_dates.add(d)
                fout = git_tracker._run_git(
                    repo,
                    [
                        "-c",
                        "core.quotepath=false",
                        "log",
                        "--fixed-strings",
                        "--no-show-signature",
                        f"--author={email}",
                        f"--since={since_iso}",
                        f"--until={until_iso}",
                        "--name-only",
                        "--format=",
                    ],
                )
                for line in fout.splitlines():
                    line = line.strip()
                    if line:
                        key = f"{repo_name}/{line}"
                        file_counts[key] = file_counts.get(key, 0) + 1

    return {
        "per_repo": per_repo,
        "daily_activity": day_counts,
        "file_counts": file_counts,
        "longest_streak": git_tracker._compute_streak_from_dates(all_dates),
        "total_commits": sum(r[2] for r in per_repo),
        "total_insertions": sum(r[3] for r in per_repo),
        "total_deletions": sum(r[4] for r in per_repo),
        "active_repo_count": len({r[0] for r in per_repo}),
    }


def _create_edge_case_corpus(root: Path, now: datetime) -> list[Path]:
    """Build synthetic repos exercising renames, binaries, spaces, merges, empty, TZ, multi-author."""
    # Repo 1: rich edge cases
    r1 = root / "alpha"
    r1.mkdir()
    _git(r1, "init", "-b", "main")

    # Commit 1 (4 days ago): root commit with spaces, binary, nested file
    (r1 / "src" / "sub").mkdir(parents=True)
    (r1 / "src" / "sub" / "old file.txt").write_text(
        "l1\nl2\nl3\nl4\nl5\n", encoding="utf-8"
    )
    (r1 / "bin.dat").write_bytes(b"\x00\x01\x02\x03\xff")
    (r1 / "root.txt").write_text("root1\nroot2\n", encoding="utf-8")
    _git(r1, "add", ".")
    _commit(r1, "init | COMMIT: root", "Alice Dev", "alice+dev@example.com", now - timedelta(days=4))

    # Commit 2 (3 days ago): pure rename inside subdir
    _git(r1, "mv", "src/sub/old file.txt", "src/sub/new file.txt")
    _commit(r1, "pure rename", "Alice Dev", "alice+dev@example.com", now - timedelta(days=3))

    # Commit 3 (2 days ago): rename across dirs + edit + rename into root
    _git(r1, "mv", "src/sub/new file.txt", "src/renamed.txt")
    with open(r1 / "src" / "renamed.txt", "a", encoding="utf-8") as f:
        f.write("extra line\n")
    (r1 / "sub2").mkdir()
    (r1 / "sub2" / "move_up.txt").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")
    _git(r1, "add", ".")
    _commit(r1, "rename and edit", "Alice Dev", "alice+dev@example.com", now - timedelta(days=2))

    # Commit 4 (2 days ago): move_up out of subdir to root + delete root.txt
    _git(r1, "mv", "sub2/move_up.txt", "move_up.txt")
    _git(r1, "rm", "root.txt")
    _commit(r1, "move to root and delete", "Alice Dev", "alice+dev@example.com", now - timedelta(days=2, hours=-1))

    # Commit 5 (1 day ago): empty commit
    _commit(r1, "empty commit", "Alice Dev", "alice+dev@example.com", now - timedelta(days=1), allow_empty=True)

    # Commit 6 & 7 & merge (1 day ago): branch + merge commit by Bob
    _git(r1, "checkout", "-b", "feat")
    (r1 / "feat.py").write_text("print('hi')\nprint('bye')\n", encoding="utf-8")
    _git(r1, "add", "feat.py")
    _commit(r1, "feat work", "Bob Builder", "bob@example.com", now - timedelta(days=1, hours=-2))
    _git(r1, "checkout", "main")
    (r1 / "main.py").write_text("x = 1\n", encoding="utf-8")
    _git(r1, "add", "main.py")
    _commit(r1, "main work", "Bob Builder", "bob@example.com", now - timedelta(days=1, hours=-3))
    env_merge = {
        "GIT_AUTHOR_NAME": "Bob Builder",
        "GIT_AUTHOR_EMAIL": "bob@example.com",
        "GIT_COMMITTER_NAME": "Bob Builder",
        "GIT_COMMITTER_EMAIL": "bob@example.com",
        "GIT_AUTHOR_DATE": (now - timedelta(days=1, hours=-4)).isoformat(),
        "GIT_COMMITTER_DATE": (now - timedelta(days=1, hours=-4)).isoformat(),
    }
    _git(r1, "merge", "--no-ff", "feat", "-m", "merge feat", env=env_merge)

    # Commit 8 (old, 30 days ago - must be excluded from 7-day window)
    (r1 / "old.txt").write_text("ancient\n", encoding="utf-8")
    _git(r1, "add", "old.txt")
    _commit(r1, "old commit", "Alice Dev", "alice+dev@example.com", now - timedelta(days=30))

    # Commit 9 (unrelated author - must be excluded)
    (r1 / "stranger.txt").write_text("nope\n", encoding="utf-8")
    _git(r1, "add", "stranger.txt")
    _commit(r1, "stranger commit", "Carol", "carol@other.org", now - timedelta(hours=3))

    # Repo 2: non-UTC timezone author date + unicode filename
    r2 = root / "beta"
    r2.mkdir()
    _git(r2, "init", "-b", "main")
    (r2 / "café.txt").write_text("coffee\nespresso\n", encoding="utf-8")
    _git(r2, "add", ".")
    tz_plus9 = timezone(timedelta(hours=9))
    _commit(
        r2,
        "unicode and tz",
        "Alice Dev",
        "alice+dev@example.com",
        (now - timedelta(hours=4)).astimezone(tz_plus9),
    )

    # Repo 3: completely empty repo (unborn HEAD)
    r3 = root / "empty_repo"
    r3.mkdir()
    _git(r3, "init", "-b", "main")

    # Repo 4: commits only from non-matching author
    r4 = root / "other_only"
    r4.mkdir()
    _git(r4, "init", "-b", "main")
    (r4 / "x.txt").write_text("1\n", encoding="utf-8")
    _git(r4, "add", ".")
    _commit(r4, "other", "Carol", "carol@other.org", now - timedelta(hours=2))

    return [r1, r2, r3, r4]


def _create_signed_commit_repo(repo: Path, now: datetime) -> None:
    """Create a synthetic repo with a gpgsig-bearing commit and log.showSignature=true."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "signed.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    _git(repo, "add", "signed.py")
    _commit(repo, "base", "Alice", "alice@example.com", now - timedelta(hours=2))

    # Rewrite HEAD commit with an embedded gpgsig header so git triggers signature verification
    raw_commit = _git(repo, "cat-file", "commit", "HEAD")
    header_part, body_part = raw_commit.split("\n\n", 1)
    fake_sig = (
        "gpgsig -----BEGIN PGP SIGNATURE-----\n"
        " \n"
        " iQEzBAABCAAdFiEEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
        " -----END PGP SIGNATURE-----"
    )
    signed_obj = f"{header_part}\n{fake_sig}\n\n{body_part}".replace("\r\n", "\n")
    res = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=signed_obj.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    new_oid = res.stdout.decode("utf-8").strip()
    _git(repo, "update-ref", "HEAD", new_oid)
    _git(repo, "config", "log.showSignature", "true")


def _create_tricky_paths_repo(repo: Path, now: datetime) -> None:
    """Build a synthetic repo via fast-import with braces and literal ' => ' in paths."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    t1 = int((now - timedelta(hours=4)).timestamp())
    t2 = int((now - timedelta(hours=2)).timestamp())

    def _inline(path: str, content: str) -> bytes:
        data = content.encode("utf-8")
        return (
            f'M 100644 inline "{path}"\n'
            f"data {len(data)}\n"
        ).encode("utf-8") + data + b"\n"

    chunks = [
        b"commit refs/heads/main\nmark :1\n",
        f"author Alice <alice@example.com> {t1} +0000\n".encode("utf-8"),
        f"committer Alice <alice@example.com> {t1} +0000\n".encode("utf-8"),
        b"data 4\ninit\n",
        _inline("{{cookiecutter.slug}}/old.py", "a=1\nb=2\nc=3\n"),
        _inline("x/{y}/w/z.txt", "hello\n"),
        _inline("a => b.txt", "arrow\n"),
        b"commit refs/heads/main\nmark :2\n",
        f"author Alice <alice@example.com> {t2} +0000\n".encode("utf-8"),
        f"committer Alice <alice@example.com> {t2} +0000\n".encode("utf-8"),
        b"data 6\nrename\nfrom :1\n",
        b'D "{{cookiecutter.slug}}/old.py"\n',
        _inline("{{cookiecutter.slug}}/new.py", "a=1\nb=2\nc=3\n"),
        _inline("x/{y}/w/z.txt", "hello\nworld\n"),
        b"done\n",
    ]
    subprocess.run(
        ["git", "-C", str(repo), "-c", "core.protectNTFS=false", "fast-import", "--quiet"],
        input=b"".join(chunks),
        capture_output=True,
        check=True,
    )


class SubprocessSpy:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._orig_popen = subprocess.Popen

    def __enter__(self) -> "SubprocessSpy":
        spy = self
        orig = self._orig_popen

        class SpyPopen(orig):
            def __init__(self, args, *p, **kw):
                if isinstance(args, (list, tuple)):
                    spy.calls.append([str(a) for a in args])
                else:
                    spy.calls.append([str(args)])
                super().__init__(args, *p, **kw)

        subprocess.Popen = SpyPopen
        return self

    def __exit__(self, *exc) -> None:
        subprocess.Popen = self._orig_popen


class TestGitTracker(unittest.TestCase):
    def test_edge_case_equivalence_and_subprocess_bound(self) -> None:
        now = datetime.now(timezone.utc)
        emails = ["alice+dev@example.com", "bob@example.com", "inactive@example.com"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repos = _create_edge_case_corpus(root, now)

            with SubprocessSpy() as spy:
                res_parallel = git_tracker.get_git_analytics(
                    emails, [str(root)], days=7, max_workers=4
                )
            self.assertIsNotNone(res_parallel)
            assert res_parallel is not None

            # Subprocess count MUST be exactly 1 git call per discovered repo (4 repos = 4 calls)
            git_calls = [c for c in spy.calls if os.path.basename(c[0]).lower().startswith("git")]
            self.assertEqual(len(git_calls), len(repos))
            self.assertEqual(res_parallel.incomplete_repos, [])

            # Sequential (max_workers=1) must match parallel identically
            res_seq = git_tracker.get_git_analytics(
                emails, [str(root)], days=7, max_workers=1
            )
            self.assertEqual(res_parallel.per_repo, res_seq.per_repo)
            self.assertEqual(res_parallel.daily_activity, res_seq.daily_activity)
            self.assertEqual(res_parallel.top_files, res_seq.top_files)
            self.assertEqual(res_parallel.longest_streak, res_seq.longest_streak)

            # Compare against legacy shortstat + name-only reference on the exact same window
            since_iso = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            until_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            discovered_order = git_tracker._discover_repos(emails, [str(root)])
            ref = _reference_collect_legacy(discovered_order, emails, since_iso, until_iso)

            got_per_repo = [
                (s.repo_name, s.email, s.commits, s.insertions, s.deletions, s.files_changed)
                for s in res_parallel.per_repo
            ]
            self.assertEqual(got_per_repo, ref["per_repo"])
            self.assertEqual(res_parallel.total_commits, ref["total_commits"])
            self.assertEqual(res_parallel.total_insertions, ref["total_insertions"])
            self.assertEqual(res_parallel.total_deletions, ref["total_deletions"])
            self.assertEqual(
                res_parallel.net_change, ref["total_insertions"] - ref["total_deletions"]
            )
            self.assertEqual(res_parallel.active_repo_count, ref["active_repo_count"])
            self.assertEqual(res_parallel.repos_scanned, len(repos))
            self.assertEqual(res_parallel.daily_activity, ref["daily_activity"])
            self.assertEqual(res_parallel.longest_streak, ref["longest_streak"])

            for cnt, path in res_parallel.top_files:
                self.assertEqual(cnt, ref["file_counts"][path])
            all_top_paths = [p for _, p in res_parallel.top_files]
            self.assertFalse(any("=>" in p for p in all_top_paths))
            self.assertIn("beta/café.txt", all_top_paths)

    def test_linked_worktree_not_double_counted_but_explicit_supported(self) -> None:
        now = datetime.now(timezone.utc)
        emails = ["alice@example.com"]
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            parent = fake_home / "code"
            main_repo = parent / "proj"
            main_repo.mkdir(parents=True)
            _git(main_repo, "init", "-b", "main")
            (main_repo / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            _git(main_repo, "add", ".")
            _commit(main_repo, "c1", "Alice", "alice@example.com", now - timedelta(hours=3))
            (main_repo / "b.py").write_text("z = 3\n", encoding="utf-8")
            _git(main_repo, "add", ".")
            _commit(main_repo, "c2", "Alice", "alice@example.com", now - timedelta(hours=2))

            wt = parent / "proj_wt"
            _git(main_repo, "worktree", "add", "-b", "wt-branch", str(wt))
            self.assertTrue((wt / ".git").is_file())

            # Parent directory scan must NOT double-count linked worktree
            res_parent = git_tracker.get_git_analytics(emails, [str(parent)], days=7)
            assert res_parent is not None
            self.assertEqual(res_parent.repos_scanned, 1)
            self.assertEqual(res_parent.total_commits, 2)
            self.assertEqual(res_parent.total_insertions, 3)

            # Auto-discovery under $HOME must NOT double-count linked worktree
            old_home = os.environ.get("HOME")
            old_up = os.environ.get("USERPROFILE")
            try:
                os.environ["HOME"] = str(fake_home)
                os.environ["USERPROFILE"] = str(fake_home)
                res_auto = git_tracker.get_git_analytics(emails, None, days=7)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_up is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_up
            assert res_auto is not None
            self.assertEqual(res_auto.repos_scanned, 1)
            self.assertEqual(res_auto.total_commits, 2)

            # Explicitly naming the worktree path MUST still scan it
            res_explicit_wt = git_tracker.get_git_analytics(emails, [str(wt)], days=7)
            assert res_explicit_wt is not None
            self.assertEqual(res_explicit_wt.repos_scanned, 1)
            self.assertEqual(res_explicit_wt.total_commits, 2)
            self.assertEqual(res_explicit_wt.total_insertions, 3)

    def test_mailmap_with_multiple_emails(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "mailmapped"
            r.mkdir()
            _git(r, "init", "-b", "main")
            (r / ".mailmap").write_text(
                "Mapped Dev <mapped@example.com> <raw@old.example>\n",
                encoding="utf-8",
            )
            (r / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(r, "raw author commit", "Raw Name", "raw@old.example", now - timedelta(hours=2))

            res = git_tracker.get_git_analytics(
                ["mapped@example.com", "other@example.com"], [str(r)], days=7
            )
            assert res is not None
            self.assertEqual(res.total_commits, 1)
            self.assertEqual(res.total_insertions, 4)  # .mailmap (1) + app.py (3)
            self.assertEqual(len(res.per_repo), 1)
            self.assertEqual(res.per_repo[0].email, "mapped@example.com")

    def test_signed_commit_with_show_signature_enabled(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "signed_repo"
            _create_signed_commit_repo(r, now)

            res = git_tracker.get_git_analytics(["alice@example.com"], [str(r)], days=7)
            assert res is not None
            self.assertEqual(res.incomplete_repos, [])
            self.assertEqual(res.total_commits, 1)
            self.assertEqual(res.total_insertions, 2)

    def test_literal_emails_bot_and_invalid_regex_beside_valid(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "literal_emails"
            r.mkdir()
            _git(r, "init", "-b", "main")
            _git(r, "config", "grep.patternType", "extended")

            (r / "bot.txt").write_text("bump\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(
                r,
                "bot bump",
                "dependabot[bot]",
                "dependabot[bot]@users.noreply.github.com",
                now - timedelta(hours=3),
            )

            (r / "dev.txt").write_text("a\nb\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(r, "dev change", "Alice", "alice+dev@example.com", now - timedelta(hours=2))

            emails = [
                "bad[",
                "dependabot[bot]@users.noreply.github.com",
                "alice+dev@example.com",
            ]
            res = git_tracker.get_git_analytics(emails, [str(r)], days=7)
            assert res is not None
            self.assertEqual(res.incomplete_repos, [])
            self.assertEqual(res.total_commits, 2)
            self.assertEqual(res.total_insertions, 3)
            by_email = {s.email: s.commits for s in res.per_repo}
            self.assertEqual(
                by_email,
                {
                    "dependabot[bot]@users.noreply.github.com": 1,
                    "alice+dev@example.com": 1,
                },
            )

    def test_utc_window_respected_under_non_utc_tz(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "tz_repo"
            r.mkdir()
            _git(r, "init", "-b", "main")

            # Outside 7-day UTC window by 1 hour
            (r / "old.txt").write_text("old\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(
                r,
                "too old",
                "Alice",
                "alice@example.com",
                now - timedelta(days=7, hours=1),
            )

            # Inside 7-day UTC window (1 hour ago)
            (r / "new.txt").write_text("new\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(
                r,
                "recent",
                "Alice",
                "alice@example.com",
                now - timedelta(hours=1),
            )

            old_tz = os.environ.get("TZ")
            try:
                os.environ["TZ"] = "JST-9"
                res = git_tracker.get_git_analytics(["alice@example.com"], [str(r)], days=7)
            finally:
                if old_tz is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = old_tz

            assert res is not None
            self.assertEqual(res.total_commits, 1)
            self.assertEqual(res.total_insertions, 1)
            self.assertEqual(res.top_files, [(1, "tz_repo/new.txt")])

    def test_overlapping_author_patterns_preserve_multi_match(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "overlap"
            r.mkdir()
            _git(r, "init", "-b", "main")
            (r / "a.py").write_text("1\n2\n", encoding="utf-8")
            _git(r, "add", ".")
            _commit(r, "first", "Alice", "alice@example.com", now - timedelta(hours=2))

            emails = ["alice", "alice@example.com"]
            res = git_tracker.get_git_analytics(emails, [str(r)], days=7)
            assert res is not None
            self.assertEqual(len(res.per_repo), 2)
            self.assertEqual(res.per_repo[0].email, "alice")
            self.assertEqual(res.per_repo[1].email, "alice@example.com")
            self.assertEqual(res.total_commits, 2)
            self.assertEqual(res.total_insertions, 4)

    def test_chunk_boundary_truncation_utf8_and_streaming_memory(self) -> None:
        # Realistic -z stream with binary, rename, empty commit, unicode
        raw_stream = b"".join([
            b"\x1e2026-12-30 10:00:00 +0000\x1fAlice\x1falice@example.com\x00",
            b"\n5\t2\tsrc/app.py\x00",
            b"-\t-\tassets/logo.png\x00",
            b"1\t0\t\x00src/old_name.py\x00src/new_name.py\x00",
            b"\x1e2026-12-31 11:00:00 +0000\x1fAlice\x1falice@example.com\x00",
            b"\x1e2026-12-31 12:00:00 +0000\x1fBob\x1fbob@example.com\x00",
            b"\n0\t0\t\x00dir/caf\xc3\xa9_old.txt\x00dir/caf\xc3\xa9_new.txt\x00",
            b"3\t1\tsrc/app.py\x00",
        ])
        emails = ["alice@example.com", "bob@example.com"]
        baseline = git_tracker._parse_numstat_stream(
            [raw_stream], "/tmp/demo", "demo", emails
        )

        self.assertEqual(baseline.stats_by_email[0].commits, 2)
        self.assertEqual(baseline.stats_by_email[0].insertions, 6)
        self.assertEqual(baseline.stats_by_email[0].deletions, 2)
        self.assertEqual(baseline.stats_by_email[0].files_changed, 3)
        self.assertEqual(baseline.stats_by_email[1].commits, 1)
        self.assertEqual(baseline.stats_by_email[1].insertions, 3)
        self.assertEqual(baseline.stats_by_email[1].deletions, 1)
        self.assertEqual(baseline.stats_by_email[1].files_changed, 2)
        self.assertEqual(baseline.file_counts["demo/src/app.py"], 2)
        self.assertEqual(baseline.file_counts["demo/src/new_name.py"], 1)
        self.assertEqual(baseline.file_counts["demo/assets/logo.png"], 1)
        self.assertEqual(baseline.file_counts["demo/dir/café_new.txt"], 1)

        # Adversarial tiny chunk sizes must yield identical results
        for chunk_size in (1, 3, 7, 13):
            chunks = [
                raw_stream[i : i + chunk_size]
                for i in range(0, len(raw_stream), chunk_size)
            ]
            got = git_tracker._parse_numstat_stream(chunks, "/tmp/demo", "demo", emails)
            self.assertEqual(got.stats_by_email, baseline.stats_by_email)
            self.assertEqual(got.day_counts, baseline.day_counts)
            self.assertEqual(got.commit_dates, baseline.commit_dates)
            self.assertEqual(got.file_counts, baseline.file_counts)

        # Unterminated trailing bytes (truncated stream) MUST be dropped
        truncated = raw_stream + b"900\t0\tsrc/lon"
        got_trunc = git_tracker._parse_numstat_stream([truncated], "/tmp/demo", "demo", emails)
        self.assertEqual(got_trunc.stats_by_email, baseline.stats_by_email)
        self.assertNotIn("demo/src/lon", got_trunc.file_counts)

        # Distinct invalid UTF-8 byte sequences that decode identically must accumulate, not overwrite
        invalid_utf8_stream = b"".join([
            b"\x1e2026-12-31 12:00:00 +0000\x1fAlice\x1falice@example.com\x00",
            b"\n1\t0\tbad_\xff.txt\x00",
            b"1\t0\tbad_\xfe.txt\x00",
        ])
        got_inv = git_tracker._parse_numstat_stream(
            [invalid_utf8_stream], "/tmp/inv", "inv", ["alice@example.com"]
        )
        self.assertEqual(got_inv.file_counts, {"inv/bad_\ufffd.txt": 2})

        # Streaming memory test: 20,000 commits x 10 files = 200,000 file touches
        def large_stream_gen():
            block = []
            for i in range(20_000):
                day = 25 + (i % 6)
                header = (
                    f"\x1e2026-12-{day:02d} 12:00:00 +0000\x1fAlice\x1falice@example.com\x00"
                ).encode("ascii")
                block.append(header)
                for f in range(10):
                    prefix = b"\n" if f == 0 else b""
                    fid = (i + f) % 50
                    block.append(prefix + f"2\t1\tsrc/file_{fid:02d}.py\x00".encode("ascii"))
                if len(block) >= 200:
                    yield b"".join(block)
                    block.clear()
            if block:
                yield b"".join(block)

        tracemalloc.start()
        agg = git_tracker._parse_numstat_stream(
            large_stream_gen(), "/tmp/big", "big", ["alice@example.com"]
        )
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(agg.stats_by_email[0].commits, 20_000)
        self.assertEqual(agg.stats_by_email[0].files_changed, 200_000)
        self.assertEqual(agg.stats_by_email[0].insertions, 400_000)
        self.assertEqual(agg.stats_by_email[0].deletions, 200_000)
        self.assertEqual(len(agg.file_counts), 50)
        self.assertLess(peak, 512 * 1024)

    def test_timeout_and_nonzero_exit_discard_partial_and_report_incomplete(self) -> None:
        # 1. Missing/non-repo path reports incomplete without crashing
        res = git_tracker._collect_repo_data(
            "/nonexistent/path/for/gitweeklytracker_test",
            ["alice@example.com"],
            "2026-12-24T00:00:00Z",
            "2026-12-31T23:59:59Z",
        )
        self.assertEqual(res.stats_by_email[0].commits, 0)
        self.assertIsNotNone(res.incomplete_reason)

        # 2. Timeout kills process tree promptly, discards partial output, and flags incomplete
        orig_popen = subprocess.Popen

        def slow_git_popen(cmd, *p, **kw):
            # Only intercept git log; let taskkill or other helpers run normally
            if isinstance(cmd, (list, tuple)) and cmd and os.path.basename(str(cmd[0])).lower().startswith("git"):
                script = (
                    "import subprocess, sys, time; "
                    "sys.stdout.buffer.write(b'\\x1e2026-12-31 12:00:00 +0000\\x1fAlice\\x1falice@example.com\\x00"
                    "\\n10\\t0\\ta.py\\x00900\\t0\\tsrc/lon'); "
                    "sys.stdout.buffer.flush(); "
                    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)']); "
                    "time.sleep(15)"
                )
                return orig_popen([sys.executable, "-c", script], *p, **kw)
            return orig_popen(cmd, *p, **kw)

        with tempfile.TemporaryDirectory() as td:
            r = Path(td) / "slow_repo"
            r.mkdir()
            _git(r, "init", "-b", "main")
            try:
                subprocess.Popen = slow_git_popen
                t0 = time.monotonic()
                analytics = git_tracker.get_git_analytics(
                    ["alice@example.com"], [str(r)], days=7, max_workers=1, timeout=1
                )
                elapsed = time.monotonic() - t0
            finally:
                subprocess.Popen = orig_popen

        assert analytics is not None
        self.assertLess(elapsed, 6.0)
        self.assertEqual(analytics.total_commits, 0)
        self.assertEqual(analytics.total_insertions, 0)
        self.assertEqual(len(analytics.incomplete_repos), 1)
        self.assertEqual(analytics.incomplete_repos[0][1], "timeout")

    def test_discovery_pruning_and_subprocess_count(self) -> None:
        now = datetime.now(timezone.utc)
        emails = ["alice@example.com", "bob@example.com", "third@example.com"]
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            for i in range(2):
                r = fake_home / "code" / f"mine_{i}"
                r.mkdir(parents=True)
                _git(r, "init", "-b", "main")
                (r / "f.txt").write_text("ok\n", encoding="utf-8")
                _git(r, "add", ".")
                _commit(r, "mine", "Alice", "alice@example.com", now - timedelta(days=1))

            for i in range(2):
                r = fake_home / "vendor" / f"other_{i}"
                r.mkdir(parents=True)
                _git(r, "init", "-b", "main")
                (r / "f.txt").write_text("no\n", encoding="utf-8")
                _git(r, "add", ".")
                _commit(r, "other", "Other", "other@example.com", now - timedelta(days=1))

            # Decoys inside excluded dirs and depth > 5
            (fake_home / "code" / "node_modules" / "pkg" / ".git").mkdir(parents=True)
            (fake_home / ".cache" / "cached_repo" / ".git").mkdir(parents=True)
            deep = fake_home / "a" / "b" / "c" / "d" / "e" / "too_deep"
            deep.mkdir(parents=True)
            _git(deep, "init", "-b", "main")
            (deep / "f.txt").write_text("deep\n", encoding="utf-8")
            _git(deep, "add", ".")
            _commit(deep, "deep", "Alice", "alice@example.com", now - timedelta(days=1))

            old_home = os.environ.get("HOME")
            old_up = os.environ.get("USERPROFILE")
            try:
                os.environ["HOME"] = str(fake_home)
                os.environ["USERPROFILE"] = str(fake_home)
                with SubprocessSpy() as spy:
                    discovered = git_tracker._discover_repos(emails, explicit_paths=None)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_up is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_up

            names = sorted(os.path.basename(p) for p in discovered)
            self.assertEqual(names, ["mine_0", "mine_1"])

            find_calls = [c for c in spy.calls if os.path.basename(c[0]).lower().startswith("find")]
            git_calls = [c for c in spy.calls if os.path.basename(c[0]).lower().startswith("git")]
            self.assertEqual(len(find_calls), 0)
            self.assertEqual(len(git_calls), 4)

    def test_streak_and_malformed_stream_resilience(self) -> None:
        self.assertIsNone(git_tracker.get_git_analytics([], None))
        self.assertEqual(git_tracker._compute_streak_from_dates(set()), 0)
        self.assertEqual(git_tracker._compute_streak_from_dates({date(2026, 12, 31)}), 1)
        self.assertEqual(
            git_tracker._compute_streak_from_dates(
                {date(2024, 2, 28), date(2024, 2, 29), date(2024, 3, 1)}
            ),
            3,
        )
        self.assertEqual(
            git_tracker._compute_streak_from_dates(
                {
                    date(2026, 12, 25),
                    date(2026, 12, 28),
                    date(2026, 12, 29),
                    date(2026, 12, 30),
                    date(2026, 12, 31),
                }
            ),
            4,
        )

        malformed = [
            b"\x1ebad-date\x1fAlice\x1falice@example.com\x00",
            b"\nnotanint\t2\tbad.py\x00",
            b"3\tnotanint\tbad2.py\x00",
            b"missing_tabs\x00",
            b"4\t1\tgood.py\x00",
        ]
        agg = git_tracker._parse_numstat_stream(
            malformed, "/tmp/m", "m", ["alice@example.com"]
        )
        self.assertEqual(agg.stats_by_email[0].commits, 1)
        self.assertEqual(agg.stats_by_email[0].insertions, 4)
        self.assertEqual(agg.stats_by_email[0].deletions, 1)
        self.assertEqual(agg.stats_by_email[0].files_changed, 1)
        self.assertEqual(agg.file_counts, {"m/good.py": 1})


def _find_bash() -> str | None:
    if os.name == "nt":
        for c in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if os.path.exists(c):
                return c
    return shutil.which("bash")


def _to_posix(p: Path) -> str:
    s = str(p).replace("\\", "/")
    if os.name == "nt" and len(s) >= 2 and s[1] == ":":
        s = "/" + s[0].lower() + s[2:]
    return s


class TestBashWeeklyReport(unittest.TestCase):
    def setUp(self) -> None:
        self.bash = _find_bash()
        if not self.bash:
            self.skipTest("bash executable not available")

    def _run_bash_report(
        self,
        cwd: Path,
        emails: list[str],
        repos_env: str | None = None,
        extra_env: dict[str, str] | None = None,
        shim_dir: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["GIT_REPORT_EMAILS"] = ",".join(emails)
        if repos_env is None:
            env.pop("GIT_REPORT_REPOS", None)
        else:
            env["GIT_REPORT_REPOS"] = repos_env
        if extra_env:
            env.update(extra_env)

        script = _to_posix(REPO_ROOT / "git-weekly-report.sh")
        if shim_dir is not None:
            cmd = [self.bash, "-c", f'export PATH="{_to_posix(shim_dir)}:$PATH"; bash "{script}"']
        else:
            cmd = [self.bash, script]

        return subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def test_incomplete_bash_report_is_marked_in_terminal_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "not-readable"
            (bad / ".git").mkdir(parents=True)
            result = self._run_bash_report(root, ["alice@example.com"], repos_env=_to_posix(bad))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Totals may be incomplete", result.stderr)
            report, = root.glob("weekly-report-*.md")
            self.assertIn("Incomplete report", report.read_text(encoding="utf-8"))

    def test_bash_parity_with_python_and_bounded_subprocesses(self) -> None:
        now = datetime.now(timezone.utc)
        emails = ["alice+dev@example.com", "bob@example.com", "inactive@example.com"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repos_dir = root / "repos"
            repos_dir.mkdir()
            repos = _create_edge_case_corpus(repos_dir, now)

            py_res = git_tracker.get_git_analytics(emails, [str(repos_dir)], days=7)
            assert py_res is not None

            shim_dir = root / "shims"
            shim_dir.mkdir()
            log_file = root / "calls.log"
            tools = ["git", "date", "awk", "sort", "uniq", "wc", "grep", "xargs", "basename"]
            res_tools = subprocess.run(
                [self.bash, "-c", "; ".join(f'echo "{t}=$(command -v {t})"' for t in tools)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            ).stdout
            for line in res_tools.splitlines():
                if "=" in line:
                    t, exe = line.split("=", 1)
                    if exe.strip():
                        p = shim_dir / t.strip()
                        p.write_text(
                            f'#!/usr/bin/env bash\necho "{t.strip()}" >> "$SHIM_LOG"\nexec "{exe.strip()}" "$@"\n',
                            encoding="utf-8",
                            newline="\n",
                        )
                        p.chmod(0o755)

            run_dir = root / "out"
            run_dir.mkdir()
            proc = self._run_bash_report(
                run_dir,
                emails,
                repos_env=_to_posix(repos_dir),
                extra_env={"SHIM_LOG": _to_posix(log_file)},
                shim_dir=shim_dir,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")

            md_files = list(run_dir.glob("weekly-report-*.md"))
            self.assertEqual(len(md_files), 1)
            md = md_files[0].read_text(encoding="utf-8")

            self.assertIn(f"| Total Commits | {py_res.total_commits} |", md)
            self.assertIn(f"| Total Insertions | +{py_res.total_insertions} |", md)
            self.assertIn(f"| Total Deletions | -{py_res.total_deletions} |", md)
            net_str = f"+{py_res.net_change}" if py_res.net_change >= 0 else str(py_res.net_change)
            self.assertIn(f"| Net Change | {net_str} |", md)
            self.assertIn(f"| Longest Streak | {py_res.longest_streak} day(s) |", md)
            self.assertIn(
                f"**Repositories scanned:** {py_res.repos_scanned} ({py_res.active_repo_count} with activity)",
                md,
            )
            for day_name, cnt in py_res.daily_activity.items():
                self.assertIn(f"| {day_name} | {cnt} |", md)
            self.assertNotIn("=>", md)
            self.assertIn("`beta/café.txt`", md)

            counts: dict[str, int] = {}
            for line in log_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    counts[line] = counts.get(line, 0) + 1

            self.assertLessEqual(counts.get("git", 0), len(repos) + 1)
            self.assertLessEqual(counts.get("date", 0), 4)
            self.assertEqual(counts.get("awk", 0), 1)
            self.assertEqual(counts.get("xargs", 0), 0)
            self.assertEqual(counts.get("basename", 0), 0)

    def test_bash_tricky_paths_mailmap_worktree_signed_literal_tz_and_missing_path(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Tricky paths: {{cookiecutter.slug}}/new.py, x/{y}/w/z.txt, and "a => b.txt"
            tricky = root / "tricky"
            _create_tricky_paths_repo(tricky, now)
            out1 = root / "out1"
            out1.mkdir()
            p1 = self._run_bash_report(out1, ["alice@example.com"], repos_env=_to_posix(tricky))
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            md1 = next(out1.glob("weekly-report-*.md")).read_text(encoding="utf-8")
            self.assertIn("`tricky/{{cookiecutter.slug}}/new.py`", md1)
            self.assertIn("`tricky/x/{y}/w/z.txt`", md1)
            self.assertIn("`tricky/a => b.txt`", md1)
            # Also verify Python agrees on tricky paths
            py_tricky = git_tracker.get_git_analytics(["alice@example.com"], [str(tricky)], days=7)
            assert py_tricky is not None
            py_paths = {p for _, p in py_tricky.top_files}
            self.assertIn("tricky/{{cookiecutter.slug}}/new.py", py_paths)
            self.assertIn("tricky/x/{y}/w/z.txt", py_paths)
            self.assertIn("tricky/a => b.txt", py_paths)

            # 2. Linked worktree under parent dir (no double count) + explicit worktree works
            parent_wt = root / "wt_parent"
            main_r = parent_wt / "main_r"
            main_r.mkdir(parents=True)
            _git(main_r, "init", "-b", "main")
            (main_r / "m.py").write_text("1\n2\n", encoding="utf-8")
            _git(main_r, "add", ".")
            _commit(main_r, "c1", "Alice", "alice@example.com", now - timedelta(hours=2))
            wt_r = parent_wt / "wt_r"
            _git(main_r, "worktree", "add", "-b", "wt", str(wt_r))

            out2 = root / "out2"
            out2.mkdir()
            p2 = self._run_bash_report(out2, ["alice@example.com"], repos_env=_to_posix(parent_wt))
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            self.assertIn("1 repo(s) scanned, 1 with activity", p2.stdout)
            self.assertIn("Total Commits:     1", p2.stdout)

            out2_exp = root / "out2_exp"
            out2_exp.mkdir()
            p2_exp = self._run_bash_report(out2_exp, ["alice@example.com"], repos_env=_to_posix(wt_r))
            self.assertEqual(p2_exp.returncode, 0, msg=p2_exp.stderr)
            self.assertIn("1 repo(s) scanned, 1 with activity", p2_exp.stdout)
            self.assertIn("Total Commits:     1", p2_exp.stdout)

            # 3. .mailmap with 2 emails + invalid regex beside valid + bot email + signed commit + missing last path
            mm = root / "mm"
            mm.mkdir()
            _git(mm, "init", "-b", "main")
            _git(mm, "config", "grep.patternType", "extended")
            (mm / ".mailmap").write_text(
                "Mapped <mapped@example.com> <raw@old.example>\n", encoding="utf-8"
            )
            (mm / "a.txt").write_text("hi\n", encoding="utf-8")
            _git(mm, "add", ".")
            _commit(mm, "raw", "Raw", "raw@old.example", now - timedelta(hours=2))
            (mm / "b.txt").write_text("bot\n", encoding="utf-8")
            _git(mm, "add", ".")
            _commit(
                mm,
                "bot",
                "dependabot[bot]",
                "dependabot[bot]@users.noreply.github.com",
                now - timedelta(hours=1),
            )

            signed_r = root / "signed"
            _create_signed_commit_repo(signed_r, now)

            out3 = root / "out3"
            out3.mkdir()
            missing = root / "does_not_exist"
            p3 = self._run_bash_report(
                out3,
                ["bad[", "mapped@example.com", "dependabot[bot]@users.noreply.github.com", "alice@example.com"],
                repos_env=f"{_to_posix(mm)},{_to_posix(signed_r)},{_to_posix(missing)}",
            )
            self.assertEqual(p3.returncode, 0, msg=p3.stderr)
            self.assertIn("Warning: skipping missing repository path", p3.stderr)
            self.assertIn("Total Commits:     3", p3.stdout)

            # 4. TZ=JST-9 UTC window accuracy
            tz_r = root / "tz_r"
            tz_r.mkdir()
            _git(tz_r, "init", "-b", "main")
            (tz_r / "old.txt").write_text("old\n", encoding="utf-8")
            _git(tz_r, "add", ".")
            _commit(tz_r, "old", "Alice", "alice@example.com", now - timedelta(days=7, hours=1))
            (tz_r / "new.txt").write_text("new\n", encoding="utf-8")
            _git(tz_r, "add", ".")
            _commit(tz_r, "new", "Alice", "alice@example.com", now - timedelta(hours=1))

            out4 = root / "out4"
            out4.mkdir()
            p4 = self._run_bash_report(
                out4,
                ["alice@example.com"],
                repos_env=_to_posix(tz_r),
                extra_env={"TZ": "JST-9"},
            )
            self.assertEqual(p4.returncode, 0, msg=p4.stderr)
            self.assertIn("Total Commits:     1", p4.stdout)

    def test_bash_auto_discovery_pruning_and_worktree_exclusion(self) -> None:
        now = datetime.now(timezone.utc)
        emails = ["alice@example.com", "bob@example.com", "third@example.com"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            for i in range(2):
                r = fake_home / "work" / f"mine_{i}"
                r.mkdir(parents=True)
                _git(r, "init", "-b", "main")
                (r / "f.py").write_text("x = 1\n", encoding="utf-8")
                _git(r, "add", ".")
                _commit(r, "work", "Alice", "alice@example.com", now - timedelta(hours=3))
            # Linked worktree under $HOME must NOT be double-counted
            _git(
                fake_home / "work" / "mine_0",
                "worktree",
                "add",
                "-b",
                "wt",
                str(fake_home / "work" / "mine_0_wt"),
            )
            for i in range(2):
                r = fake_home / "vendor" / f"other_{i}"
                r.mkdir(parents=True)
                _git(r, "init", "-b", "main")
                (r / "o.py").write_text("y = 1\n", encoding="utf-8")
                _git(r, "add", ".")
                _commit(r, "other", "Other", "other@example.com", now - timedelta(hours=3))
            (fake_home / "work" / "node_modules" / "pkg" / ".git").mkdir(parents=True)

            run_dir = root / "out"
            run_dir.mkdir()
            proc = self._run_bash_report(
                run_dir,
                emails,
                repos_env=None,
                extra_env={"HOME": _to_posix(fake_home)},
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
            self.assertIn("2 repo(s) scanned, 2 with activity", proc.stdout)
            self.assertIn("Total Commits:     2", proc.stdout)
            self.assertNotIn("mine_0_wt", proc.stdout)
            self.assertNotIn("node_modules", proc.stdout)
            self.assertNotIn("other_0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
