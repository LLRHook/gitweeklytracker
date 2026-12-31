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

## Report contents

- **Per-email breakdown** with a table per author showing commits, insertions, and deletions for each repo (with subtotals)
- **Summary** of total commits, insertions, deletions, net change, and longest streak
- **Top 10 most-changed files** across all authors and repos
- **Daily activity** bar chart (terminal) / table (markdown)

## Requirements

- Bash 3.2+ (ships with macOS)
- Git
- Works on macOS and Linux (handles both `date` flavors)
