# Git Weekly Report

Generate a weekly Git activity report grouped by author email. Use the Bash script for a Markdown report or the Python tracker for a terminal summary.

## Demo

[![Watch the Git Weekly Report demo](demo/pipeline/output/preview.png)](demo/pipeline/output/gitweeklytracker-demo.mp4)

Watch the demo video: [gitweeklytracker-demo.mp4](demo/pipeline/output/gitweeklytracker-demo.mp4)

## How it works

1. Set your git author email(s)
2. The script auto-discovers every git repo on your machine that has commits from those emails
3. Generates a report with per-email, per-repo insertions/deletions breakdown

Output goes to both the terminal and a `weekly-report-YYYY-MM-DD.md` markdown file.

## Quick start

```bash
cp .env.example .env
# Edit .env with your email(s)
bash git-weekly-report.sh
```

Or pass the email inline:

```bash
GIT_REPORT_EMAILS="you@example.com" bash git-weekly-report.sh
```

## Configuration

All config is via environment variables, optionally loaded from a `.env` file.

### `GIT_REPORT_EMAILS` (required)

Comma-separated Git author emails to include in the report. Values match literal substrings of the author identity after Git applies the repository’s mailmap. A commit matching multiple entries contributes to each, so avoid overlapping entries when comparing totals.

```
GIT_REPORT_EMAILS="user1@example.com,user2@example.com"
```

### `GIT_REPORT_REPOS` (optional)

Comma-separated paths to repos or parent directories. If unset, all repos under `$HOME` are auto-discovered and filtered to those with commits from the configured emails.

```
GIT_REPORT_REPOS="~/projects/my-app,~/work"
```

Each path can be a git repo directly, or a parent directory whose immediate children are scanned for repos.

A directory scan skips linked worktrees to avoid counting the same history twice. Pass a worktree path directly to report on it. Automatic discovery searches five levels below your home directory, prunes dependency and cache folders, and looks for author activity in the past year.

## Python tracker

With Python 3.11 or newer, install the requirements in a virtual environment, use the same environment settings, and run the tracker.

```sh
python -m pip install -r requirements.txt
python git_tracker.py
```

The tracker streams a single history traversal per selected repository for all authors. Its Python API, `get_git_analytics`, defaults to four concurrent repositories and a 30-second deadline per history traversal. Set `max_workers=1` to limit parallelism. If a command times out or fails, its partial totals are discarded and the repository is listed in `incomplete_repos`. The standalone Bash script streams sequentially and flags incomplete output in the terminal and Markdown.

Run `python -m unittest discover -s tests -v` for the synthetic Git regression suite. It uses temporary repositories and skips the Bash checks if Bash is unavailable.

### Export a calendar for a worklog review

For a saved period, use the inclusive start and exclusive end dates from its report. Set `GIT_REPORT_EMAILS` and `GIT_REPORT_REPOS` to filters and exact repository roots. This command writes a `gitweekly.daily` file that `timesheet-report --git` accepts.

```sh
python git_tracker.py --daily-json period.json --calendar 2026-03-02 2026-03-16 --zone America/New_York
```

This mode prints dates only. It uses the local time zone unless you choose UTC or an IANA zone. Windows users can install the requirements to get the IANA database. Match the worklog calendar, including daylight-saving changes.

- The count uses [Git author timestamps](https://git-scm.com/docs/pretty-formats) across the locally available history of each root's current HEAD. It skips file diffs, repository discovery, paths and subjects. It walks matching history even when the committer date falls outside the interval. That can take longer on very old histories with few file changes. No branches are fetched.
- A zero means no matching headers in those local histories. Shallow clones and other branches can omit work. Duplicate root paths are collapsed, but a commit in two separate clones counts twice. Filters are literal author-header substrings. Several matching filters within a root still produce one count.
- Successful scans fill every calendar day. On missing roots, malformed timestamps, timeouts or failed commands the file says `"complete":false`, retains only observed days from successful roots and the CLI exits 1. Invalid arguments exit 2. Use a new destination because a successful write, including a partial report, replaces the requested file.

### Optional daily Git totals

Set `GIT_REPORT_EMAILS` and `GIT_REPORT_REPOS` to your filters and exact repository roots. Run `python git_tracker.py --daily-json daily.json` or pass `daily_json="daily.json"` to `get_git_analytics(emails, repo_paths, ...)`. Export skips discovery and parent scans. It replaces the file and keeps the terminal report and per-email totals unchanged.

```json
{"format":"gitweekly.daily","version":1,"complete":true,"days":[{"date":"2026-03-02","commits":3}]}
```

The same Git pass counts each matching commit once per selected repository, even for overlapping filters. Dates use the author timestamp in the reporting machine’s local time zone. Only observed dates appear, in order. Missing dates are unknown. `complete: false` means some data was omitted. Use these counts for context only, never to assign hours or create time entries.

## Report contents

- **Per-email breakdown** with a table per author showing commits, insertions, and deletions for each repo (with subtotals)
- **Summary** of total commits, insertions, deletions, net change, and longest streak
- **Top 10 most-changed files** across all authors and repos
- **Daily activity** bar chart (terminal) / table (markdown)

## Requirements

- Bash 3.2+ (ships with macOS)
- Git
- Works on macOS and Linux (handles both `date` flavors)
