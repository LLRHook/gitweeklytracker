#!/usr/bin/env bash
set -euo pipefail
trap '' PIPE  # ignore SIGPIPE so piped output doesn't kill the script

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Load .env if it exists
if [[ -f "$SCRIPT_DIR/.env" ]]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/.env"
fi

# Validate GIT_REPORT_EMAILS
if [[ -z "${GIT_REPORT_EMAILS:-}" ]]; then
    echo "Error: GIT_REPORT_EMAILS is not set."
    echo ""
    echo "Usage:"
    echo "  GIT_REPORT_EMAILS=\"user@example.com\" bash $0"
    echo ""
    echo "Or create a .env file (see .env.example) with:"
    echo '  GIT_REPORT_EMAILS="user1@example.com,user2@example.com"'
    echo ""
    echo "Repos are auto-discovered from your machine. To limit the scan, set:"
    echo '  GIT_REPORT_REPOS="~/projects,~/work/api-server"'
    exit 1
fi

# Split comma-separated emails into array, trimming whitespace without spawning xargs
IFS=',' read -ra RAW_EMAILS <<< "$GIT_REPORT_EMAILS"
EMAILS=()
for e in "${RAW_EMAILS[@]}"; do
    trimmed="$e"
    trimmed="${trimmed#"${trimmed%%[![:space:]]*}"}"
    trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
    [[ -n "$trimmed" ]] && EMAILS+=("$trimmed")
done

if [[ ${#EMAILS[@]} -eq 0 ]]; then
    echo "Error: No valid emails found in GIT_REPORT_EMAILS."
    exit 1
fi

# Reusable --author flags so git filters all configured emails literally in one pass
AUTHOR_ARGS=(--fixed-strings --no-show-signature)
for email in "${EMAILS[@]}"; do
    AUTHOR_ARGS+=("--author=$email")
done

# ── Discover repositories ──────────────────────────────────
# Priority:
#   1. GIT_REPORT_REPOS env var (comma-separated paths / parent dirs)
#   2. Auto-discover all git repos on the machine, filtered to those
#      with commits from the configured emails in the past year

REPOS=()

add_repo_path() {
    local raw_dir="$1"
    local dir="${raw_dir/#\~/$HOME}"
    if ! dir="$(cd "$dir" 2>/dev/null && pwd)"; then
        echo "Warning: skipping missing repository path: $raw_dir" >&2
        return 0
    fi
    # Explicitly named path: allow standalone repos (.git dir) and named worktrees (.git file)
    if [[ -d "$dir/.git" || -f "$dir/.git" ]] || git -C "$dir" rev-parse --is-inside-work-tree &>/dev/null 2>&1; then
        REPOS+=("$dir")
    else
        # Parent directory scan: only match standalone repos (.git dir) so linked
        # worktrees sharing history with a sibling main checkout aren't double-counted.
        local child child_clean
        for child in "$dir"/*/; do
            [[ -d "$child" ]] || continue
            child_clean="${child%/}"
            if [[ -d "$child_clean/.git" ]]; then
                if [[ -L "$child_clean" ]]; then
                    REPOS+=("$(cd "$child_clean" && pwd)")
                else
                    REPOS+=("$child_clean")
                fi
            fi
        done
    fi
}

if [[ -n "${GIT_REPORT_REPOS:-}" ]]; then
    # Explicit repo list provided
    IFS=',' read -ra RAW_REPOS <<< "$GIT_REPORT_REPOS"
    for r in "${RAW_REPOS[@]}"; do
        trimmed="$r"
        trimmed="${trimmed#"${trimmed%%[![:space:]]*}"}"
        trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
        [[ -n "$trimmed" ]] && add_repo_path "$trimmed"
    done
else
    # Auto-discover: find all standalone git repos under $HOME, pruning excluded subtrees
    echo "Auto-discovering repositories under $HOME..."

    ALL_GIT_DIRS=()
    while IFS= read -r gitdir; do
        [[ -n "$gitdir" ]] && ALL_GIT_DIRS+=("${gitdir%/.git}")
    done < <(find "$HOME" -maxdepth 5 \
        \( -name node_modules -o -name .cache -o -name Library -o -name .Trash -o -name .cargo -o -name .rustup \) -prune \
        -o -name .git -type d -print -prune \
        2>/dev/null)

    echo "  Found ${#ALL_GIT_DIRS[@]} git repo(s), filtering by author emails..."

    for repo_dir in "${ALL_GIT_DIRS[@]+"${ALL_GIT_DIRS[@]}"}"; do
        # Single git check across all configured author emails
        hit="$(git -C "$repo_dir" log "${AUTHOR_ARGS[@]}" --since="1 year ago" \
            -n 1 --format=%H 2>/dev/null || true)"
        if [[ -n "$hit" ]]; then
            REPOS+=("$repo_dir")
        fi
    done
fi

if [[ ${#REPOS[@]} -eq 0 ]]; then
    echo "Error: No git repositories found with commits from the configured emails."
    echo "  Emails: ${EMAILS[*]}"
    echo ""
    echo "You can also set GIT_REPORT_REPOS to specify paths manually:"
    echo '  GIT_REPORT_REPOS="~/projects,~/work/api-server"'
    exit 1
fi

# Deduplicate repos
UNIQUE_REPOS=()
for r in "${REPOS[@]}"; do
    dupe=0
    for u in "${UNIQUE_REPOS[@]+"${UNIQUE_REPOS[@]}"}"; do
        [[ "$r" == "$u" ]] && dupe=1 && break
    done
    [[ $dupe -eq 0 ]] && UNIQUE_REPOS+=("$r")
done
REPOS=("${UNIQUE_REPOS[@]}")

echo "Scanning ${#REPOS[@]} repository(ies)..."
for r in "${REPOS[@]}"; do
    echo "  → $r"
done
echo ""

# Compute date range (UTC, explicit Z suffix) — handle macOS (BSD date) vs Linux/Git Bash (GNU date)
if START_PARTS="$(date -u -v-7d '+%Y-%m-%d %H:%M|%Y-%m-%dT%H:%M:%SZ' 2>/dev/null)"; then
    END_PARTS="$(date -u '+%Y-%m-%d %H:%M|%Y-%m-%dT%H:%M:%SZ|%Y-%m-%d')"
else
    END_PARTS="$(date -u '+%Y-%m-%d %H:%M|%Y-%m-%dT%H:%M:%SZ|%Y-%m-%d')"
    START_PARTS="$(date -u -d '7 days ago' '+%Y-%m-%d %H:%M|%Y-%m-%dT%H:%M:%SZ')"
fi

IFS='|' read -r END_DATE END_ISO TODAY <<< "$END_PARTS"
IFS='|' read -r START_DATE START_ISO <<< "$START_PARTS"

REPORT_FILE="weekly-report-${TODAY}.md"

# ── Single-pass streaming data collection ───────────────────
# Run ONE `git log --raw --numstat` per repository (filtering all emails
# literally in one pass) and stream directly into ONE POSIX awk aggregator.
# `--raw` provides exact unmangled destination paths (avoiding heuristic
# `{old => new}` parsing), while `--numstat` provides insertion/deletion counts.
# Stays Bash 3.2 and BSD/GNU awk compatible.

A_COMMITS=()
A_INSERTIONS=()
A_DELETIONS=()
A_FILES=()
A_REPO_STATS=()

for i in "${!EMAILS[@]}"; do
    A_COMMITS+=("0")
    A_INSERTIONS+=("0")
    A_DELETIONS+=("0")
    A_FILES+=("0")
    A_REPO_STATS+=("")
done

TOTAL_COMMITS=0
TOTAL_INSERTIONS=0
TOTAL_DELETIONS=0
ACTIVE_REPO_COUNT=0
LONGEST_STREAK=0

DAY_NAMES=(Mon Tue Wed Thu Fri Sat Sun)
DAY_COUNTS=(0 0 0 0 0 0 0)

TOP_FILE_COUNTS=()
TOP_FILE_PATHS=()

# Join configured emails with ASCII Unit Separator (0x1f) for ENVIRON passing
US=$'\037'
EMAILS_JOINED=""
for email in "${EMAILS[@]}"; do
    if [[ -n "$EMAILS_JOINED" ]]; then
        EMAILS_JOINED="${EMAILS_JOINED}${US}${email}"
    else
        EMAILS_JOINED="$email"
    fi
done

AWK_SCRIPT='
function ymd_to_days(ymd,    p, y, m, d, a) {
    split(ymd, p, "-")
    y = p[1] + 0
    m = p[2] + 0
    d = p[3] + 0
    a = int((14 - m) / 12)
    y = y + 4800 - a
    m = m + 12 * a - 3
    return d + int((153 * m + 2) / 5) + 365 * y + int(y / 4) - int(y / 100) + int(y / 400) - 32045
}

BEGIN {
    FS = "\t"
    OFS = "\t"
    n_emails = split(ENVIRON["GWT_EMAILS"], emails, "\037")
    for (i = 1; i <= n_emails; i++) {
        a_commits[i] = 0
        a_ins[i] = 0
        a_del[i] = 0
        a_files[i] = 0
    }
    for (d = 1; d <= 7; d++) {
        day_counts[d] = 0
    }
    repo_count = 0
    total_commits = 0
    total_ins = 0
    total_del = 0
    active_count = 0
}

$1 == "REPO" {
    repo_count++
    cur_repo = $2
    repo_names[repo_count] = cur_repo
    active_count = 0
    next
}

$1 == "READ_FAILED" {
    printf "INCOMPLETE\t%s\n", cur_repo
    next
}

$1 == "COMMIT" {
    split($2, dp, "|")
    cdate = dp[1]
    dow = dp[2] + 0
    author_ident = $3

    active_count = 0
    if (n_emails == 1) {
        active_count = 1
        matched[1] = 1
    } else {
        for (i = 1; i <= n_emails; i++) {
            if (index(author_ident, emails[i]) > 0) {
                active_count++
                matched[active_count] = i
            }
        }
    }

    if (active_count == 0) {
        next
    }

    if (cdate != "") {
        seen_dates[cdate] = 1
    }
    if (dow >= 1 && dow <= 7) {
        day_counts[dow] += active_count
    }
    active_repos[repo_count] = 1

    for (m = 1; m <= active_count; m++) {
        idx = matched[m]
        a_commits[idx]++
        r_commits[idx, repo_count]++
        total_commits++
    }
    next
}

# --raw line: ":<oldmode> <newmode> <oldsha> <newsha> <status>\t<path>[\t<newpath>]"
# The last tab-separated field is always the exact unmangled destination path.
NF >= 2 && active_count > 0 && $1 ~ /^:[0-7]+ / {
    fpath = $NF
    if (fpath != "") {
        key = cur_repo "/" fpath
        file_counts[key] += active_count
    }
    next
}

# --numstat line: "<ins>\t<del>\t<display_path>"
NF >= 3 && active_count > 0 && ($1 ~ /^[0-9]+$/ || $1 == "-") && ($2 ~ /^[0-9]+$/ || $2 == "-") {
    ins = ($1 == "-" ? 0 : $1 + 0)
    dels = ($2 == "-" ? 0 : $2 + 0)
    for (m = 1; m <= active_count; m++) {
        idx = matched[m]
        a_ins[idx] += ins
        a_del[idx] += dels
        a_files[idx] += 1
        r_ins[idx, repo_count] += ins
        r_del[idx, repo_count] += dels
        total_ins += ins
        total_del += dels
    }
}

END {
    active_repo_count = 0
    for (r in active_repos) {
        active_repo_count++
    }

    # Compute longest consecutive-day streak in pure POSIX awk
    n_dates = 0
    for (dt in seen_dates) {
        n_dates++
        day_nums[n_dates] = ymd_to_days(dt)
    }
    # Insertion sort on unique dates (typically <= 7..365 entries)
    for (i = 2; i <= n_dates; i++) {
        val = day_nums[i]
        j = i - 1
        while (j >= 1 && day_nums[j] > val) {
            day_nums[j + 1] = day_nums[j]
            j--
        }
        day_nums[j + 1] = val
    }
    longest_streak = 0
    if (n_dates > 0) {
        streak = 1
        longest_streak = 1
        for (i = 2; i <= n_dates; i++) {
            if (day_nums[i] - day_nums[i - 1] == 1) {
                streak++
                if (streak > longest_streak) {
                    longest_streak = streak
                }
            } else {
                streak = 1
            }
        }
    }

    printf "SUMMARY\t%d\t%d\t%d\t%d\t%d\n", total_commits, total_ins, total_del, active_repo_count, longest_streak
    printf "DAYS\t%d\t%d\t%d\t%d\t%d\t%d\t%d\n", day_counts[1], day_counts[2], day_counts[3], day_counts[4], day_counts[5], day_counts[6], day_counts[7]

    for (i = 1; i <= n_emails; i++) {
        printf "AUTHOR\t%d\t%d\t%d\t%d\t%d\n", i - 1, a_commits[i], a_ins[i], a_del[i], a_files[i]
        for (r = 1; r <= repo_count; r++) {
            if (r_commits[i, r] > 0) {
                printf "REPO_STAT\t%d\t%s\t%d\t%d\t%d\n", i - 1, repo_names[r], r_commits[i, r], r_ins[i, r] + 0, r_del[i, r] + 0
            }
        }
    }

    # Select top 10 changed files in O(10 * unique_files) without sorting externally
    for (k = 1; k <= 10; k++) {
        best_cnt = 0
        best_path = ""
        for (fp in file_counts) {
            if (used_top[fp]) {
                continue
            }
            c = file_counts[fp]
            if (c > best_cnt || (c == best_cnt && c > 0 && (best_path == "" || fp < best_path))) {
                best_cnt = c
                best_path = fp
            }
        }
        if (best_cnt == 0) {
            break
        }
        used_top[best_path] = 1
        printf "TOP_FILE\t%d\t%s\n", best_cnt, best_path
    }
}
'

INCOMPLETE_COUNT=0
HAVE_SUMMARY=0
while IFS=$'\t' read -r rec_type f1 f2 f3 f4 f5 f6 f7; do
    case "$rec_type" in
        INCOMPLETE)
            echo "Warning: git log did not finish for $f1. Totals may be incomplete." >&2
            INCOMPLETE_COUNT=$((INCOMPLETE_COUNT + 1))
            ;;
        SUMMARY)
            HAVE_SUMMARY=1
            TOTAL_COMMITS="$f1"
            TOTAL_INSERTIONS="$f2"
            TOTAL_DELETIONS="$f3"
            ACTIVE_REPO_COUNT="$f4"
            LONGEST_STREAK="$f5"
            ;;
        DAYS)
            DAY_COUNTS=("$f1" "$f2" "$f3" "$f4" "$f5" "$f6" "$f7")
            ;;
        AUTHOR)
            A_COMMITS[$f1]="$f2"
            A_INSERTIONS[$f1]="$f3"
            A_DELETIONS[$f1]="$f4"
            A_FILES[$f1]="$f5"
            ;;
        REPO_STAT)
            A_REPO_STATS[$f1]="${A_REPO_STATS[$f1]}${f2}|${f3}|${f4}|${f5}"$'\n'
            ;;
        TOP_FILE)
            TOP_FILE_COUNTS+=("$f1")
            TOP_FILE_PATHS+=("$f2")
            ;;
    esac
done < <(
    {
        for repo in "${REPOS[@]}"; do
            repo_clean="${repo%/}"
            repo_name="${repo_clean##*/}"
            printf 'REPO\t%s\n' "$repo_name"
            git -C "$repo" -c core.quotepath=false log "${AUTHOR_ARGS[@]}" \
                --since="$START_ISO" --until="$END_ISO" \
                --date="format:%Y-%m-%d|%u" \
                --format="COMMIT	%ad	%aN <%aE>" \
                --raw --numstat 2>/dev/null || printf '\nREAD_FAILED\n'
        done
    } | GWT_EMAILS="$EMAILS_JOINED" awk "$AWK_SCRIPT"
)

if [[ $HAVE_SUMMARY -ne 1 ]]; then
    echo "Report aggregation failed. No report was written." >&2
    exit 1
fi

NET_CHANGE=$((TOTAL_INSERTIONS - TOTAL_DELETIONS))

# ── Helper: bar chart ───────────────────────────────────────

bar_chart() {
    local count=$1
    local max=$2
    local width=20
    if [[ $max -eq 0 ]]; then
        echo ""
        return
    fi
    local filled=$(( (count * width) / max ))
    local bar=""
    local j
    for ((j = 0; j < filled; j++)); do
        bar="${bar}█"
    done
    echo "$bar"
}

MAX_DAY=0
for di in 0 1 2 3 4 5 6; do
    [[ ${DAY_COUNTS[$di]} -gt $MAX_DAY ]] && MAX_DAY=${DAY_COUNTS[$di]}
done

# ── Terminal output ─────────────────────────────────────────

print_terminal() {
    echo "═══════════════════════════════════════════"
    echo " Git Weekly Report"
    echo " ${START_DATE} UTC → ${END_DATE} UTC"
    echo " ${#REPOS[@]} repo(s) scanned, ${ACTIVE_REPO_COUNT} with activity"
    echo "═══════════════════════════════════════════"
    echo ""

    for i in "${!EMAILS[@]}"; do
        echo "Author: ${EMAILS[$i]}"
        echo "─────────────────────────────"
        printf "  %-18s %s\n" "Commits:" "${A_COMMITS[$i]}"
        printf "  %-18s +%s\n" "Insertions:" "${A_INSERTIONS[$i]}"
        printf "  %-18s -%s\n" "Deletions:" "${A_DELETIONS[$i]}"
        echo ""

        # Per-repo breakdown (only repos with commits)
        stats="${A_REPO_STATS[$i]}"
        if [[ -n "$stats" ]]; then
            printf "  %-25s %8s %10s %10s\n" "Repo" "Commits" "Ins" "Del"
            printf "  %-25s %8s %10s %10s\n" "─────────────────────────" "────────" "──────────" "──────────"
            while IFS= read -r row; do
                [[ -z "$row" ]] && continue
                IFS='|' read -r rname rc ri rd <<< "$row"
                printf "  %-25s %8s %+10d %10s\n" "$rname" "$rc" "$ri" "-${rd}"
            done <<< "$stats"
            echo ""
        fi
    done

    echo "── Summary ──────────────────"
    printf "  %-18s %s\n" "Total Commits:" "$TOTAL_COMMITS"
    printf "  %-18s +%s\n" "Total Insertions:" "$TOTAL_INSERTIONS"
    printf "  %-18s -%s\n" "Total Deletions:" "$TOTAL_DELETIONS"
    if [[ $NET_CHANGE -ge 0 ]]; then
        printf "  %-18s +%s\n" "Net Change:" "$NET_CHANGE"
    else
        printf "  %-18s %s\n" "Net Change:" "$NET_CHANGE"
    fi
    printf "  %-18s %s day(s)\n" "Longest Streak:" "$LONGEST_STREAK"
    echo ""

    if [[ ${#TOP_FILE_COUNTS[@]} -gt 0 ]]; then
        echo "── Top Changed Files ────────"
        local ti
        for ti in "${!TOP_FILE_COUNTS[@]}"; do
            printf "  %4s  %s\n" "${TOP_FILE_COUNTS[$ti]}" "${TOP_FILE_PATHS[$ti]}"
        done
        echo ""
    fi

    echo "── Daily Activity ───────────"
    for di in 0 1 2 3 4 5 6; do
        c=${DAY_COUNTS[$di]}
        b="$(bar_chart "$c" "$MAX_DAY")"
        printf "  %s: %-20s %s\n" "${DAY_NAMES[$di]}" "$b" "$c"
    done
    echo ""

    echo "Report saved to: ${REPORT_FILE}"
}

# ── Markdown output ─────────────────────────────────────────

generate_markdown() {
    {
        echo "# Git Weekly Report"
        echo ""
        echo "**Period:** ${START_DATE} UTC → ${END_DATE} UTC"
        echo ""
        echo "**Repositories scanned:** ${#REPOS[@]} (${ACTIVE_REPO_COUNT} with activity)"
        echo ""

        if [[ $INCOMPLETE_COUNT -gt 0 ]]; then
            echo "> Incomplete report. Git could not read $INCOMPLETE_COUNT repositories fully."
            echo ""
        fi

        # List repos
        echo "<details>"
        echo "<summary>Repository list</summary>"
        echo ""
        for r in "${REPOS[@]}"; do
            echo "- \`$r\`"
        done
        echo ""
        echo "</details>"
        echo ""

        # Per-author breakdown with per-repo tables
        for i in "${!EMAILS[@]}"; do
            echo "## ${EMAILS[$i]}"
            echo ""
            stats="${A_REPO_STATS[$i]}"
            if [[ -n "$stats" ]]; then
                echo "| Repo | Commits | Insertions | Deletions |"
                echo "|------|---------|------------|-----------|"
                while IFS= read -r row; do
                    [[ -z "$row" ]] && continue
                    IFS='|' read -r rname rc ri rd <<< "$row"
                    echo "| ${rname} | ${rc} | +${ri} | -${rd} |"
                done <<< "$stats"
                echo "| **Subtotal** | **${A_COMMITS[$i]}** | **+${A_INSERTIONS[$i]}** | **-${A_DELETIONS[$i]}** |"
            else
                echo "*No activity this week.*"
            fi
            echo ""
        done

        echo "## Summary"
        echo ""
        echo "| Metric | Value |"
        echo "|--------|-------|"
        echo "| Total Commits | ${TOTAL_COMMITS} |"
        echo "| Total Insertions | +${TOTAL_INSERTIONS} |"
        echo "| Total Deletions | -${TOTAL_DELETIONS} |"
        if [[ $NET_CHANGE -ge 0 ]]; then
            echo "| Net Change | +${NET_CHANGE} |"
        else
            echo "| Net Change | ${NET_CHANGE} |"
        fi
        echo "| Longest Streak | ${LONGEST_STREAK} day(s) |"
        echo ""

        if [[ ${#TOP_FILE_COUNTS[@]} -gt 0 ]]; then
            echo "## Top Changed Files"
            echo ""
            echo "| Changes | File |"
            echo "|---------|------|"
            local ti
            for ti in "${!TOP_FILE_COUNTS[@]}"; do
                echo "| ${TOP_FILE_COUNTS[$ti]} | \`${TOP_FILE_PATHS[$ti]}\` |"
            done
            echo ""
        fi

        echo "## Daily Activity"
        echo ""
        echo "| Day | Commits |"
        echo "|-----|---------|"
        for di in 0 1 2 3 4 5 6; do
            echo "| ${DAY_NAMES[$di]} | ${DAY_COUNTS[$di]} |"
        done
        echo ""

        echo "---"
        echo "*Generated on ${END_DATE} UTC*"
    } > "$REPORT_FILE"
}

# ── Main ────────────────────────────────────────────────────

print_terminal
generate_markdown
