"""Git activity tracking - port of git-weekly-report.sh logic to Python."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Iterable


@dataclass
class RepoStats:
    repo_path: str
    repo_name: str
    email: str
    commits: int = 0
    insertions: int = 0
    deletions: int = 0
    files_changed: int = 0


@dataclass
class GitAnalytics:
    per_repo: list[RepoStats]
    daily_activity: dict[str, int]  # day name (Mon-Sun) -> count
    top_files: list[tuple[int, str]]  # (count, filepath)
    longest_streak: int
    total_commits: int
    total_insertions: int
    total_deletions: int
    net_change: int
    active_repo_count: int
    repos_scanned: int
    start_date: str
    end_date: str
    emails: list[str]
    incomplete_repos: list[tuple[str, str]] = field(default_factory=list)  # (repo_path, reason)


DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

_DISCOVERY_EXCLUDED_DIRS = frozenset({
    "node_modules",
    ".cache",
    "Library",
    ".Trash",
    ".cargo",
    ".rustup",
})

_STREAM_CHUNK_SIZE = 16384
_DEFAULT_MAX_WORKERS = 4
_DEFAULT_STREAM_TIMEOUT = 30
_MAX_STDERR_CAPTURE = 4096

# Streaming parser states for `git log --numstat -z`
_STATE_NORMAL = 0
_STATE_EXPECT_OLD_PATH = 1
_STATE_EXPECT_NEW_PATH = 2


def _run_git(repo_path: str, args: list[str], timeout: int = 10) -> str:
    """Run a git command in a given repo and return stdout."""
    try:
        result = subprocess.run(
            ["git", "-C", repo_path] + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return ""


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate proc and any child processes (e.g., Windows cmd\\git.exe wrapper)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            return
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _probe_known_subdirs(parent_path: str) -> list[str]:
    """When os.listdir fails (macOS TCC), try known subdirectory names.

    Uses Claude Code project data (~/.claude/projects/) to discover
    subdirectory names that might be git repos under the blocked path.
    """
    repos: list[str] = []
    claude_projects = os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(claude_projects):
        return repos

    # Encode the parent path the same way Claude encodes project dirs
    encoded_prefix = parent_path.replace("/", "-").replace(" ", "-")

    for dirname in os.listdir(claude_projects):
        # e.g. -Users-victorivanov-Documents-group-projects-knock
        decoded_prefix = "-" + encoded_prefix.lstrip("-")
        if not dirname.startswith(decoded_prefix):
            continue
        # Extract the subdirectory name after our prefix
        suffix = dirname[len(decoded_prefix):]
        if not suffix.startswith("-"):
            continue
        subdir_name = suffix[1:]  # strip leading dash
        if not subdir_name:
            continue
        candidate = os.path.join(parent_path, subdir_name)
        # Verify it's actually a git repo (direct access works even if listing doesn't)
        result = _run_git(candidate, ["rev-parse", "--is-inside-work-tree"])
        if result.strip() == "true":
            repos.append(os.path.abspath(candidate))

    return repos


def _find_git_repos(root_dir: str, max_depth: int = 5) -> list[str]:
    """Find git repositories under root_dir without spawning external `find`.

    Matches `find <root> -maxdepth 5 -name .git -type d`: only `.git`
    directories are matched (so linked worktrees sharing a main checkout's
    history are not double-counted), and excluded subtrees plus `.git`
    internals are pruned in-place.
    """
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        return []

    found: list[str] = []
    root_depth = root_dir.rstrip(os.sep).count(os.sep)
    max_parent_depth = max(0, max_depth - 1)

    for dirpath, dirnames, _filenames in os.walk(
        root_dir, topdown=True, onerror=lambda _err: None, followlinks=False
    ):
        depth = dirpath.rstrip(os.sep).count(os.sep) - root_depth

        if ".git" in dirnames:
            found.append(dirpath)

        if depth >= max_parent_depth:
            dirnames[:] = []
            continue

        dirnames[:] = [
            d for d in dirnames
            if d != ".git" and d not in _DISCOVERY_EXCLUDED_DIRS
        ]

    return found


def _repo_has_author_commits(
    repo_dir: str, emails: list[str], timeout: int = 10
) -> bool:
    """Check if repo has any commit in the past year from any configured email."""
    if not emails:
        return False
    args = ["log", "--fixed-strings", "--no-show-signature"]
    args.extend(f"--author={email}" for email in emails)
    args.extend(["--since=1 year ago", "-n", "1", "--format=%H"])
    return bool(_run_git(repo_dir, args, timeout=timeout).strip())


def _discover_repos(
    emails: list[str],
    explicit_paths: list[str] | None = None,
    progress_callback=None,
    max_workers: int = _DEFAULT_MAX_WORKERS,
) -> list[str]:
    """Discover git repositories, optionally filtered by author email."""
    repos: list[str] = []

    if explicit_paths:
        for path in explicit_paths:
            path = os.path.expanduser(path.strip())
            if not os.path.isdir(path):
                continue
            git_entry = os.path.join(path, ".git")
            # Explicit path: allow both normal repos (.git dir) and named worktrees (.git file)
            if os.path.isdir(git_entry) or os.path.isfile(git_entry):
                repos.append(os.path.abspath(path))
            else:
                # Scan immediate children for standalone repos (.git dirs only,
                # avoiding double-counting linked worktrees beside main checkouts)
                try:
                    for child in os.listdir(path):
                        child_path = os.path.join(path, child)
                        if os.path.isdir(os.path.join(child_path, ".git")):
                            repos.append(os.path.abspath(child_path))
                except PermissionError:
                    # macOS TCC may block directory listing but allow access
                    # to individual subdirs. Try known paths from Claude data.
                    repos.extend(_probe_known_subdirs(path))
    else:
        # Auto-discover under $HOME using cross-platform pruning os.walk
        home = os.path.expanduser("~")
        if progress_callback:
            progress_callback(0, 0, "Discovering git repos...")

        all_repos = _find_git_repos(home, max_depth=5)

        if progress_callback:
            progress_callback(0, len(all_repos), f"Filtering {len(all_repos)} repos by author...")

        # Filter to repos with commits from any configured email in 1 git call per repo
        worker_count = min(max(1, max_workers), len(all_repos)) if all_repos else 1
        if worker_count > 1:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [
                    (repo_dir, pool.submit(_repo_has_author_commits, repo_dir, emails))
                    for repo_dir in all_repos
                ]
                for idx, (repo_dir, fut) in enumerate(futures):
                    if progress_callback and idx % 20 == 0:
                        progress_callback(
                            idx, len(all_repos), f"Filtering repos... ({idx}/{len(all_repos)})"
                        )
                    if fut.result():
                        repos.append(repo_dir)
        else:
            for idx, repo_dir in enumerate(all_repos):
                if progress_callback and idx % 20 == 0:
                    progress_callback(
                        idx, len(all_repos), f"Filtering repos... ({idx}/{len(all_repos)})"
                    )
                if _repo_has_author_commits(repo_dir, emails):
                    repos.append(repo_dir)

    return _unique_repos(repos)


def _unique_repos(repos: list[str]) -> list[str]:
    seen = set()
    unique = []
    for r in repos:
        rp = os.path.realpath(r)
        if rp not in seen:
            seen.add(rp)
            unique.append(r)
    return unique


def _daily_repos(paths: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Accept only named roots, so an omitted input cannot silently look complete."""
    repos = []
    missing = []
    for path in paths:
        root = os.path.abspath(os.path.expanduser(path.strip()))
        entry = os.path.join(root, ".git")
        if path.strip() and (os.path.isdir(entry) or os.path.isfile(entry)):
            repos.append(root)
        else:
            missing.append((path, "expected an explicit repository root"))
    return _unique_repos(repos), missing


@dataclass
class _RepoAggregate:
    """Bounded streaming aggregate collected from one git log call per repo."""
    stats_by_email: list[RepoStats]
    day_counts: dict[str, int]
    commit_dates: set[date]
    file_counts: dict[str, int]
    incomplete_reason: str | None = None
    local_commits: Counter[date] = field(default_factory=Counter)
    daily_complete: bool = True


def _empty_repo_aggregate(
    repo_path: str,
    repo_name: str,
    emails: list[str],
    incomplete_reason: str | None = None,
) -> _RepoAggregate:
    return _RepoAggregate(
        stats_by_email=[
            RepoStats(repo_path=repo_path, repo_name=repo_name, email=email)
            for email in emails
        ],
        day_counts={d: 0 for d in DAY_NAMES},
        commit_dates=set(),
        file_counts={},
        incomplete_reason=incomplete_reason,
    )


def _parse_numstat_stream(
    chunks: Iterable[bytes],
    repo_path: str,
    repo_name: str,
    emails: list[str],
    collect_daily: bool = False,
) -> _RepoAggregate:
    """Parse a byte stream from `git log --format=%x1e%ai%x1f%aN%x1f%aE --numstat -z`.

    Streams NUL-delimited tokens directly into bounded per-repo aggregates so
    peak memory scales with O(unique files + unique dates) rather than total
    log bytes or commit count. Any unterminated trailing bytes (e.g. from a
    truncated stream) are ignored because `-z` records are always NUL-terminated.
    """
    stats_by_email = [
        RepoStats(repo_path=repo_path, repo_name=repo_name, email=email)
        for email in emails
    ]
    day_counts: dict[str, int] = {d: 0 for d in DAY_NAMES}
    commit_dates: set[date] = set()
    raw_file_counts: dict[bytes, int] = {}
    local_commits: Counter[date] = Counter()
    daily_complete = True

    if not emails:
        return _RepoAggregate(stats_by_email, day_counts, commit_dates, {})

    single_email = len(emails) == 1
    date_cache: dict[bytes, tuple[date, str] | None] = {}
    author_cache: dict[bytes, tuple[int, ...]] = {}

    state = _STATE_NORMAL
    expect_first_stat = False
    active_indices: tuple[int, ...] = ()
    active_count = 0
    pending_ins = 0
    pending_del = 0

    def _record_file(path_b: bytes, ins: int, dels: int) -> None:
        if active_count == 0 or not path_b:
            return
        for idx in active_indices:
            st = stats_by_email[idx]
            st.files_changed += 1
            st.insertions += ins
            st.deletions += dels
        raw_file_counts[path_b] = raw_file_counts.get(path_b, 0) + active_count

    def _process_token(token: bytes) -> None:
        nonlocal state, expect_first_stat, active_indices, active_count
        nonlocal pending_ins, pending_del, daily_complete

        if state == _STATE_EXPECT_OLD_PATH:
            state = _STATE_EXPECT_NEW_PATH
            return

        if state == _STATE_EXPECT_NEW_PATH:
            state = _STATE_NORMAL
            _record_file(token, pending_ins, pending_del)
            return

        # Normal state: either commit header (\x1e...) or numstat entry
        if expect_first_stat and token.startswith(b"\n"):
            token = token[1:]
            expect_first_stat = False

        if not token:
            return

        if token.startswith(b"\x1e"):
            expect_first_stat = True
            header = token[1:]
            parts = header.split(b"\x1f", 2)
            if len(parts) < 3:
                daily_complete = False
                active_indices = ()
                active_count = 0
                return

            date_raw, author_name_b, author_email_b = parts
            if single_email:
                matched: tuple[int, ...] = (0,)
            else:
                ident_key = author_name_b + b" <" + author_email_b + b">"
                cached = author_cache.get(ident_key)
                if cached is None:
                    ident_str = ident_key.decode("utf-8", errors="replace")
                    cached = tuple(
                        idx for idx, email in enumerate(emails) if email in ident_str
                    )
                    author_cache[ident_key] = cached
                matched = cached

            active_indices = matched
            active_count = len(matched)
            if active_count == 0:
                return

            # One header per commit, even when several identity filters match.
            # Keep the legacy author-zone weekday and streak calculations below.
            if collect_daily:
                try:
                    authored = datetime.fromisoformat(date_raw.decode("ascii"))
                    if authored.tzinfo is None:
                        raise ValueError("missing author offset")
                    local_commits[authored.astimezone().date()] += 1
                except (ValueError, OverflowError, OSError):
                    daily_complete = False

            for idx in matched:
                stats_by_email[idx].commits += 1

            date_key = date_raw[:10]
            parsed_date = date_cache.get(date_key)
            if date_key not in date_cache:
                try:
                    d = date.fromisoformat(date_key.decode("ascii"))
                    parsed_date = (d, DAY_NAMES[d.weekday()])
                except (ValueError, UnicodeDecodeError):
                    parsed_date = None
                date_cache[date_key] = parsed_date

            if parsed_date is not None:
                d_obj, dow = parsed_date
                day_counts[dow] += active_count
                commit_dates.add(d_obj)
            return

        expect_first_stat = False
        if active_count == 0:
            return

        tab1 = token.find(b"\t")
        if tab1 <= 0:
            return
        tab2 = token.find(b"\t", tab1 + 1)
        if tab2 <= tab1:
            return

        ins_b = token[:tab1]
        del_b = token[tab1 + 1:tab2]
        path_b = token[tab2 + 1:]

        if ins_b == b"-":
            ins = 0
        else:
            try:
                ins = int(ins_b)
            except ValueError:
                return

        if del_b == b"-":
            dels = 0
        else:
            try:
                dels = int(del_b)
            except ValueError:
                return

        if not path_b:
            # In `git log --numstat -z`, an empty path signals a rename/copy:
            # the next two NUL-terminated tokens are old_path and new_path.
            pending_ins = ins
            pending_del = dels
            state = _STATE_EXPECT_OLD_PATH
        else:
            _record_file(path_b, ins, dels)

    buf = b""
    for chunk in chunks:
        if not chunk:
            continue
        data = buf + chunk
        tokens = data.split(b"\x00")
        buf = tokens.pop()
        for tok in tokens:
            _process_token(tok)

    # Do NOT process trailing `buf`: every complete `-z` record ends with NUL,
    # so any non-empty tail came from a truncated or killed git stream.

    prefix = f"{repo_name}/"
    file_counts: dict[str, int] = {}
    for path_b, count in raw_file_counts.items():
        key = prefix + path_b.decode("utf-8", errors="replace")
        file_counts[key] = file_counts.get(key, 0) + count

    return _RepoAggregate(
        stats_by_email=stats_by_email,
        day_counts=day_counts,
        commit_dates=commit_dates,
        file_counts=file_counts,
        local_commits=local_commits,
        daily_complete=daily_complete and not buf and state == _STATE_NORMAL,
    )


@dataclass(frozen=True)
class Calendar:
    """Half-open author-date interval in a named zone or the machine's local zone."""

    start: date
    end: date
    zone: tzinfo | None = None

    def __post_init__(self) -> None:
        if self.start >= self.end:
            raise ValueError("calendar END must be later than START")


def _calendar_counts(chunks: Iterable[bytes], period: Calendar) -> Counter[date] | None:
    """Consume newline-delimited %at values without retaining the history."""
    counts: Counter[date] = Counter()
    pending = b""
    for chunk in chunks:
        rows = (pending + chunk).split(b"\n")
        pending = rows.pop()
        if len(pending) > 20:
            return None
        for raw in rows:
            if len(raw) > 20 or not raw.isdigit():
                return None
            try:
                instant = datetime.fromtimestamp(int(raw), timezone.utc)
                day = instant.astimezone(period.zone).date()
            except (OverflowError, OSError, ValueError):
                return None
            if period.start <= day < period.end:
                counts[day] += 1
    # tformat terminates the last record too. A partial record is a failed scan.
    return counts if not pending else None


def _collect_repo_data(
    repo_path: str,
    emails: list[str],
    since_iso: str,
    until_iso: str,
    timeout: int = _DEFAULT_STREAM_TIMEOUT,
    collect_daily: bool = False,
    *,
    calendar: Calendar | None = None,
) -> _RepoAggregate:
    """Single-pass streaming data collection for all configured emails in one repo.

    Discards partial output and flags `incomplete_reason` on timeout or non-zero
    git exit (other than an unborn HEAD with zero commits).
    """
    repo_name = os.path.basename(repo_path.rstrip("/\\"))
    cmd = ["git", "-C", repo_path]
    if collect_daily or calendar is not None:
        # A damaged .git directory must not fall back to a parent repository.
        cmd.extend(["--git-dir=.git", "--work-tree=."])
    cmd.extend(["log", "--fixed-strings", "--no-show-signature"])
    cmd.extend(f"--author={email}" for email in emails)
    if calendar is not None:
        # Committer timestamps can differ from author timestamps by years.
        # Read matching author instants from local HEAD, without diffs or names.
        cmd.extend(["--no-patch", "--no-notes", "--no-decorate", "--no-color", "--format=tformat:%at"])
    else:
        cmd.extend([
            f"--since={since_iso}",
            f"--until={until_iso}",
            "--format=%x1e%ai%x1f%aN%x1f%aE",
            "--numstat",
            "-z",
        ])

    popen_kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "bufsize": _STREAM_CHUNK_SIZE,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except FileNotFoundError:
        return _empty_repo_aggregate(repo_path, repo_name, emails, "git not found")
    except OSError as exc:
        return _empty_repo_aggregate(repo_path, repo_name, emails, f"os error: {exc}")

    timed_out = False
    read_failed = False
    bytes_read = 0
    stderr_chunks: list[bytes] = []
    stderr_captured = 0

    def _drain_stderr() -> None:
        nonlocal stderr_captured
        err = proc.stderr
        if err is None:
            return
        try:
            while True:
                data = err.read(4096)
                if not data:
                    break
                if stderr_captured < _MAX_STDERR_CAPTURE:
                    take = data[: _MAX_STDERR_CAPTURE - stderr_captured]
                    stderr_chunks.append(take)
                    stderr_captured += len(take)
        except OSError:
            pass
        finally:
            try:
                err.close()
            except OSError:
                pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_process_tree(proc)

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    def _chunks() -> Iterable[bytes]:
        nonlocal bytes_read, read_failed
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while True:
                chunk = stdout.read(_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                bytes_read += len(chunk)
                yield chunk
        except OSError:
            read_failed = True

    try:
        if calendar is None:
            agg = _parse_numstat_stream(_chunks(), repo_path, repo_name, emails, collect_daily)
        else:
            counts = _calendar_counts(_chunks(), calendar)
            agg = _empty_repo_aggregate(repo_path, repo_name, emails)
            if counts is None:
                agg.incomplete_reason = "invalid or incomplete author timestamps"
            else:
                agg.local_commits = counts
    finally:
        timer.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
        stderr_thread.join(timeout=2)

    if timed_out:
        return _empty_repo_aggregate(repo_path, repo_name, emails, "timeout")

    if read_failed:
        return _empty_repo_aggregate(repo_path, repo_name, emails, "git output read failed")

    if proc.returncode != 0:
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        # A brand-new repository with an unborn HEAD exits 128 with no commits;
        # treat that as an empty repo rather than an error.
        if bytes_read == 0 and "does not have any commits yet" in stderr_text:
            return _empty_repo_aggregate(repo_path, repo_name, emails)
        reason = f"git exited {proc.returncode}"
        if stderr_text:
            first_line = stderr_text.splitlines()[0].strip()
            reason = f"{reason}: {first_line}"
        return _empty_repo_aggregate(repo_path, repo_name, emails, reason)

    return agg


def _compute_streak_from_dates(all_dates: set[date]) -> int:
    """Compute longest consecutive-day commit streak from a set of dates."""
    if not all_dates:
        return 0
    sorted_dates = sorted(all_dates)
    max_streak = 1
    current_streak = 1
    for i in range(1, len(sorted_dates)):
        if (sorted_dates[i] - sorted_dates[i - 1]).days == 1:
            current_streak += 1
            max_streak = max(max_streak, current_streak)
        else:
            current_streak = 1
    return max_streak


def _write_daily_json(
    path: str | os.PathLike, totals: Counter[date], complete: bool,
    *, calendar: Calendar | None = None,
) -> None:
    """Publish atomically. Only fill zeroes for a fully scanned, explicit interval."""
    if complete and calendar is not None:
        days = (calendar.start + timedelta(days=i) for i in range((calendar.end - calendar.start).days))
    else:
        days = iter(sorted(totals))
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=os.path.dirname(os.path.abspath(path)), delete=False
    )
    try:
        with tmp:
            tmp.write('{"format":"gitweekly.daily","version":1,"complete":')
            tmp.write('true' if complete else 'false')
            tmp.write(',"days":[')
            for index, day in enumerate(days):
                if index:
                    tmp.write(",")
                tmp.write(json.dumps({"date": day.isoformat(), "commits": totals[day]},
                                     separators=(",", ":")))
            tmp.write("]}\n")
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def export_calendar(
    path: str | os.PathLike, emails: list[str], repo_paths: list[str] | None,
    period: Calendar, *, max_workers: int = _DEFAULT_MAX_WORKERS,
    timeout: int = _DEFAULT_STREAM_TIMEOUT,
) -> bool:
    """Export one count per matching author header per root. Return coverage."""
    if not emails or not all(e.strip() for e in emails):
        raise ValueError("calendar requires GIT_REPORT_EMAILS")
    if not repo_paths:
        raise ValueError("calendar requires explicit GIT_REPORT_REPOS")
    roots, missing = _daily_repos(repo_paths)
    complete = bool(roots) and not missing
    totals: Counter[date] = Counter()

    def collect(root: str) -> _RepoAggregate:
        return _collect_repo_data(root, emails, "", "", timeout, calendar=period)

    if roots:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(roots)))) as pool:
            for agg in pool.map(collect, roots):
                if agg.incomplete_reason is None:
                    totals.update(agg.local_commits)
                else:
                    complete = False
    _write_daily_json(path, totals, complete, calendar=period)
    return complete


def _calendar_args(bounds: list[str], zone_name: str | None) -> Calendar:
    try:
        start, end = (date.fromisoformat(raw) for raw in bounds)
        if [start.isoformat(), end.isoformat()] != bounds:
            raise ValueError
    except ValueError:
        raise ValueError("calendar dates must use YYYY-MM-DD") from None
    zone = None
    if zone_name is not None:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            zone = timezone.utc if zone_name == "UTC" else ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("calendar needs a known IANA time zone or UTC") from None
    return Calendar(start, end, zone)


def get_git_analytics(
    emails: list[str],
    repo_paths: list[str] | None = None,
    days: int = 7,
    progress_callback=None,
    max_workers: int = _DEFAULT_MAX_WORKERS,
    timeout: int = _DEFAULT_STREAM_TIMEOUT,
    *,
    daily_json: str | os.PathLike | None = None,
) -> GitAnalytics | None:
    """Compute git analytics, optionally exporting local daily totals in the same pass.

    daily_json requires explicit repository roots and author filters. The ordinary
    report still counts each matching identity and returns None without filters.
    """
    collect_daily = daily_json is not None
    if collect_daily and (not emails or not all(e.strip() for e in emails)):
        raise ValueError("daily export requires GIT_REPORT_EMAILS")
    if not emails:
        return None

    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    since_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    until_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    start_display = start.strftime("%Y-%m-%d %H:%M")
    end_display = now.strftime("%Y-%m-%d %H:%M")

    incomplete_repos: list[tuple[str, str]] = []
    if collect_daily:
        if not repo_paths:
            raise ValueError("daily export requires explicit GIT_REPORT_REPOS")
        repos, incomplete_repos = _daily_repos(repo_paths)
    else:
        repos = _discover_repos(
            emails, repo_paths, progress_callback, max_workers=max_workers
        )

    if repos and progress_callback:
        progress_callback(0, len(repos), "Scanning git repos...")

    def collect(repo: str) -> _RepoAggregate:
        return _collect_repo_data(repo, emails, since_iso, until_iso, timeout, collect_daily)

    worker_count = min(max(1, max_workers), len(repos))

    if worker_count > 1:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(collect, repo) for repo in repos]
            aggregates: list[_RepoAggregate] = []
            for idx, (repo, fut) in enumerate(zip(repos, futures)):
                if progress_callback:
                    progress_callback(
                        idx, len(repos), f"Scanning {os.path.basename(repo)}..."
                    )
                aggregates.append(fut.result())
    else:
        aggregates = []
        for idx, repo in enumerate(repos):
            if progress_callback:
                progress_callback(
                    idx, len(repos), f"Scanning {os.path.basename(repo)}..."
                )
            aggregates.append(collect(repo))

    all_stats: list[RepoStats] = []
    day_counts: dict[str, int] = {d: 0 for d in DAY_NAMES}
    file_counts: dict[str, int] = {}
    all_commit_dates: set[date] = set()
    local_commits: Counter[date] = Counter()
    daily_complete = True

    for repo, agg in zip(repos, aggregates):
        if agg.incomplete_reason is not None:
            incomplete_repos.append((repo, agg.incomplete_reason))
            continue
        if collect_daily:
            local_commits.update(agg.local_commits)
            daily_complete = daily_complete and agg.daily_complete
        for st in agg.stats_by_email:
            if st.commits > 0:
                all_stats.append(st)
        for day_name, cnt in agg.day_counts.items():
            day_counts[day_name] += cnt
        all_commit_dates.update(agg.commit_dates)
        for fpath, cnt in agg.file_counts.items():
            file_counts[fpath] = file_counts.get(fpath, 0) + cnt

    daily_activity = day_counts
    sorted_files = sorted(file_counts.items(), key=lambda x: x[1], reverse=True)
    top_files = [(count, path) for path, count in sorted_files[:10]]
    longest_streak = _compute_streak_from_dates(all_commit_dates)

    total_commits = sum(s.commits for s in all_stats)
    total_ins = sum(s.insertions for s in all_stats)
    total_del = sum(s.deletions for s in all_stats)
    active_repos = len({s.repo_path for s in all_stats})

    if daily_json is not None:
        _write_daily_json(daily_json, local_commits, daily_complete and not incomplete_repos)

    return GitAnalytics(
        per_repo=all_stats,
        daily_activity=daily_activity,
        top_files=top_files,
        longest_streak=longest_streak,
        total_commits=total_commits,
        total_insertions=total_ins,
        total_deletions=total_del,
        net_change=total_ins - total_del,
        active_repo_count=active_repos,
        repos_scanned=len(repos),
        start_date=start_display,
        end_date=end_display,
        emails=emails,
        incomplete_repos=incomplete_repos,
    )


def load_env_config(env_path: str | None = None) -> tuple[list[str], list[str] | None]:
    """Load GIT_REPORT_EMAILS and GIT_REPORT_REPOS from .env."""
    from dotenv import load_dotenv

    if env_path:
        load_dotenv(env_path)
    else:
        load_dotenv()

    emails_str = os.environ.get("GIT_REPORT_EMAILS", "")
    emails = [e.strip() for e in emails_str.split(",") if e.strip()]

    repos_str = os.environ.get("GIT_REPORT_REPOS", "")
    repo_paths = [r.strip() for r in repos_str.split(",") if r.strip()] if repos_str else None

    return emails, repo_paths


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Summarize the last week of Git activity.", allow_abbrev=False
    )
    parser.add_argument(
        "--daily-json", metavar="FILE",
        help="also export local daily commit totals for explicit GIT_REPORT_REPOS roots",
    )
    parser.add_argument(
        "--calendar", nargs=2, metavar=("START", "END"),
        help="export only author dates from START inclusive to END exclusive (YYYY-MM-DD)",
    )
    parser.add_argument("--zone", help="IANA time zone for --calendar (default: system local)")
    args = parser.parse_args(argv)
    if args.zone is not None and args.calendar is None:
        parser.error("--zone requires --calendar")
    if args.calendar is not None and args.daily_json is None:
        parser.error("--calendar requires --daily-json")
    emails, repo_paths = load_env_config()
    if args.calendar is not None:
        try:
            period = _calendar_args(args.calendar, args.zone)
            ok = export_calendar(args.daily_json, emails, repo_paths, period)
        except ValueError as exc:
            parser.error(str(exc))
        except OSError:
            parser.error("could not write calendar to the requested destination")
        if not ok:
            parser.exit(1, "Incomplete calendar written. At least one root could not be scanned.\n")
        print(f"Calendar saved for [{period.start}, {period.end}).")
        return
    if not emails and args.daily_json is None:
        print("No GIT_REPORT_EMAILS set in .env")
    else:
        print(f"Tracking emails: {emails}")
        try:
            data = get_git_analytics(emails, repo_paths, days=7, daily_json=args.daily_json)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if data:
            print(f"Repos scanned: {data.repos_scanned}, active: {data.active_repo_count}")
            print(f"Total commits: {data.total_commits}")
            print(f"Insertions: +{data.total_insertions}, Deletions: -{data.total_deletions}")
            print(f"Net: {data.net_change:+d}")
            print(f"Streak: {data.longest_streak} days")
            if data.incomplete_repos:
                print("\nIncomplete repos (excluded from totals):", file=sys.stderr)
                for rpath, reason in data.incomplete_repos:
                    print(f"  {rpath}: {reason}", file=sys.stderr)
            print("\nPer-repo:")
            for s in data.per_repo:
                print(f"  {s.repo_name} ({s.email}): {s.commits} commits, +{s.insertions}/-{s.deletions}")


if __name__ == "__main__":
    main()
