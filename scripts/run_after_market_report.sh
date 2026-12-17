#!/bin/bash
# After Market Report - launchd / cron Script
# Schedule: weekday 13:10 PT (configured in plist)
# Flags:  --force   Skip success marker check and re-run
#
# IMPORTANT (2026-04-28): minimal-style script. Heavy setup (PATH export,
# brace-block log headers, mkdir, find cleanup, lock file, etc.) was found
# to break Claude CLI 2.1.117+ when claude is later spawned via subshell
# under launchd. Mirror of run_earnings_trade_report.sh.

PROJECT_DIR=/Users/takueisaotome/PycharmProjects/claude-market-agents
SCRIPT_DIR="${PROJECT_DIR}/scripts"
LOG_DIR="${PROJECT_DIR}/logs"
TODAY=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/after_market_${TODAY}.log"
SUCCESS_MARKER="${LOG_DIR}/.after_market_${TODAY}.success"

EXPECTED_HTML="${PROJECT_DIR}/reports/${TODAY}-after-market-report.html"
EXPECTED_XPOST="${PROJECT_DIR}/reports/${TODAY}-after-market-x-post.md"

EXPECTED_SCREENING="${PROJECT_DIR}/reports/${TODAY}-after-market-screening.json"

source "${SCRIPT_DIR}/lib_retry.sh"
cd "$PROJECT_DIR" || exit 1

PUBLISH_PENDING="${SUCCESS_MARKER}.publish-pending"
if [ "${1:-}" = "--force" ]; then
    rm -f "$SUCCESS_MARKER" "$PUBLISH_PENDING" || exit 1
elif [ -f "$SUCCESS_MARKER" ] && [ ! -f "$PUBLISH_PENDING" ]; then
    exit 0
fi

generate_report() {


# 2026-11-27: earnings-calendar skill (claude-trading-skills) pre-fetch.
# The skill's FMP script makes one profile call per company and needs ~6.5 min,
# longer than a Bash tool call inside claude, so it runs here once, before the
# attempts. Window: Mon-Thu = tomorrow..Friday, Fri-Sun = next Mon..Fri.
# The prompt falls back to the Finviz screener when the JSON is missing/empty.
# FMP_API_KEY comes from the environment or the project .env (launchd passes
# only HOME/PATH); it is set for this one command, not exported.
EARNINGS_JSON="${LOG_DIR}/earnings_calendar_${TODAY}.json"
EARNINGS_SKILL_SCRIPT="${EARNINGS_SKILL_SCRIPT:-${HOME}/.claude/skills/earnings-calendar/scripts/fetch_earnings_fmp.py}"
if [ ! -s "$EARNINGS_JSON" ] && [ -f "$EARNINGS_SKILL_SCRIPT" ]; then
    FMP_KEY="${FMP_API_KEY:-$(sed -n 's/^\(export \)\{0,1\}FMP_API_KEY=//p' "${PROJECT_DIR}/.env" 2>/dev/null | head -1 | tr -d "\"'\r")}"
    DOW=$(date +%u)
    if [ "$DOW" -ge 5 ]; then EC_S=$((8 - DOW)); EC_E=$((EC_S + 4)); else EC_S=1; EC_E=$((5 - DOW)); fi
    EC_START=$(date -v+${EC_S}d +%Y-%m-%d)
    EC_END=$(date -v+${EC_E}d +%Y-%m-%d)
    if [ -n "$FMP_KEY" ]; then
        echo "[earnings-calendar] Fetching ${EC_START}..${EC_END} at $(date)" >> "$LOG_FILE"
        # Raw stderr holds the apikey in HTTPError URLs, so it goes to a temp
        # file outside logs/ and only reaches the log after masking.
        EC_ERR=$(mktemp "${TMPDIR:-/tmp}/earnings_calendar_err.XXXXXX")
        ( FMP_API_KEY="$FMP_KEY" /opt/homebrew/bin/python3.11 "$EARNINGS_SKILL_SCRIPT" "$EC_START" "$EC_END" \
            > "${EARNINGS_JSON}.tmp" 2> "$EC_ERR" ) &
        EC_PID=$!
        # 900s: ~0.33s per profile call (1146 profiles took 380s on 11/27)
        # covers ~2,700 companies, enough for peak earnings weeks.
        ( sleep "${EARNINGS_FETCH_TIMEOUT:-900}" 2>/dev/null; _kill_descendants "$EC_PID" TERM ) &
        EC_WATCHDOG=$!
        wait "$EC_PID" 2>/dev/null
        EC_EXIT=$?
        kill "$EC_WATCHDOG" 2>/dev/null
        wait "$EC_WATCHDOG" 2>/dev/null
        # requests' HTTPError text includes the URL with ?apikey=..., so mask
        # it before the stderr reaches the log (the log is tailed into alert mail).
        sed 's/apikey=[^ &"]*/apikey=***/g' "$EC_ERR" >> "$LOG_FILE" 2>/dev/null
        # Keep only a complete, non-empty result: the script exits 0 even when
        # some profile calls failed (a truncated calendar) or nothing was found.
        # A 200 response with an error body (e.g. FMP's rate-limit dict) is
        # skipped without a warning, so also require every requested profile.
        EC_WANT=$(sed -n 's/.*Fetching profiles for \([0-9]*\) companies.*/\1/p' "$EC_ERR" | head -1)
        EC_GOT=$(sed -n 's/.*Retrieved \([0-9]*\) company profiles.*/\1/p' "$EC_ERR" | head -1)
        if [ "$EC_EXIT" -eq 0 ] && [ -s "${EARNINGS_JSON}.tmp" ] \
                && ! grep -q "Failed to fetch profile" "$EC_ERR" \
                && [ -n "$EC_WANT" ] && [ "$EC_WANT" = "$EC_GOT" ] \
                && [ "$(tr -d ' \n\r' < "${EARNINGS_JSON}.tmp")" != "[]" ]; then
            mv "${EARNINGS_JSON}.tmp" "$EARNINGS_JSON"
        else
            rm -f "${EARNINGS_JSON}.tmp"
        fi
        rm -f "$EC_ERR"
        echo "[earnings-calendar] exit=${EC_EXIT} cached=$([ -s "$EARNINGS_JSON" ] && echo yes || echo no) at $(date)" >> "$LOG_FILE"
    else
        echo "[earnings-calendar] FMP_API_KEY not set - skipping (Finviz fallback)" >> "$LOG_FILE"
    fi
fi
if [ -s "$EARNINGS_JSON" ]; then
    EARNINGS_NOTE="The earnings-calendar skill output is at ${EARNINGS_JSON}."
else
    EARNINGS_NOTE="The earnings-calendar skill output is NOT available today; use the Finviz fallback."
fi

# 2026-07-30: raised 600 -> 1200. Six consecutive attempts across 7/29 and 7/30
# hit the 600s watchdog; the comparable earnings-trade job needs ~15 min of
# wall clock even when it succeeds. Primary runs 13:10 PT and the retry job
# 15:10 PT, so the earnings-calendar pre-fetch (<= 15 min) plus 3 x 1200s +
# backoff (~76 min) still finishes before the retry.
TIMEOUT_SECS=1200
MAX_ATTEMPTS=3
BACKOFF_SECS=30
LAST_EXIT_CODE=1

for ATTEMPT in 1 2 3; do
    echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] Starting at $(date)" >> "$LOG_FILE"

    LOG_OFFSET_BEFORE=0
    if [ -f "$LOG_FILE" ]; then
        LOG_OFFSET_BEFORE=$(wc -c < "$LOG_FILE" | tr -d ' ')
    fi
    ATTEMPT_START_TIME=$(date +%s)
    DEBUG_LOG="${LOG_DIR}/claude_debug_after_market_${TODAY}_attempt${ATTEMPT}.log"

    # Run the report inline. Delegating to the after-market-reporter agent has
    # repeatedly stalled (the sub-agent spawns monitors / waits for
    # notifications and never writes the files), so Agent is deliberately
    # absent from --allowedTools and the prompt forbids background waiting.
    ( claude -p "Generate today's after-market report. Follow the instructions in prompts/after-market-report.md. Do the work directly in this session: call the finviz/alpaca MCP tools yourself and write all output files yourself. Do NOT delegate to the after-market-reporter agent or any sub-agent, do NOT spawn background tasks or monitors, and do NOT sleep or wait for notifications - previous runs stalled that way and produced nothing. The HTML must be saved to ${EXPECTED_HTML} and the X post must be saved to ${EXPECTED_XPOST} (these exact paths). Also write the screening availability artifact to ${EXPECTED_SCREENING} as specified in docs/report-screening-contract.md. ${EARNINGS_NOTE} Write all three files even when screening is unavailable." \
        --allowedTools "Bash Read Write Edit Glob Grep Skill WebSearch WebFetch TodoWrite mcp__finviz__* mcp__fmp-server__* mcp__alpaca__*" \
        --debug \
        --debug-file "$DEBUG_LOG" \
        >> "$LOG_FILE" 2>&1 ) &
    CMD_PID=$!

    ( sleep "$TIMEOUT_SECS" 2>/dev/null; touch "${LOG_DIR}/.timeout_flag.am.$$"; _kill_descendants "$CMD_PID" TERM; sleep 5 2>/dev/null; _kill_descendants "$CMD_PID" KILL ) &
    WATCHDOG_PID=$!

    wait "$CMD_PID" 2>/dev/null
    EC=$?
    kill "$WATCHDOG_PID" 2>/dev/null
    wait "$WATCHDOG_PID" 2>/dev/null

    if [ -f "${LOG_DIR}/.timeout_flag.am.$$" ]; then
        rm -f "${LOG_DIR}/.timeout_flag.am.$$"
        EC=124
    fi

    if [ "$EC" -eq 0 ] && _log_has_false_success "$LOG_FILE" "$LOG_OFFSET_BEFORE"; then
        echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] DETECTED 'Execution error' in output despite exit 0" >> "$LOG_FILE"
        EC=125
    fi

    # Also check on EC=124 (timeout): the claude process can hang *after*
    # writing both output files (see 2026-07-02 incident where Attempt 2
    # finished the report ~9min into its 10min window, then never exited).
    # In that case the watchdog kills a process that already did its job,
    # so treat a timeout with fresh required files as success too.
    if [ "$EC" -eq 0 ] || [ "$EC" -eq 124 ]; then
        FILES_OK=1
        for REQ in "$EXPECTED_HTML" "$EXPECTED_XPOST" "$EXPECTED_SCREENING"; do
            if [ ! -f "$REQ" ]; then
                FILES_OK=0
                break
            fi
            MT=$(_file_mtime "$REQ")
            if [ "$MT" -lt "$ATTEMPT_START_TIME" ]; then
                FILES_OK=0
                break
            fi
        done

        if [ "$FILES_OK" -eq 1 ]; then
            if [ "$EC" -eq 124 ]; then
                echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] TIMEOUT but required output files exist and are fresh - treating as SUCCESS" >> "$LOG_FILE"
            fi
            EC=0
        elif [ "$EC" -eq 0 ]; then
            echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] Required output file missing or stale" >> "$LOG_FILE"
            EC=126
        fi
    fi

    # File freshness alone cannot distinguish provider failure from zero matches.
    if [ "$EC" -eq 0 ]; then
        /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/validate_report_screening.py" \
            "$EXPECTED_SCREENING" --source earnings_afterhours_screener --date "$TODAY" >> "$LOG_FILE" 2>&1 || EC=127
    fi

    LAST_EXIT_CODE=$EC

    if [ "$EC" -eq 0 ]; then
        echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] Succeeded at $(date)" >> "$LOG_FILE"
        break
    fi

    case "$EC" in
        124) echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] TIMEOUT after ${TIMEOUT_SECS}s at $(date)" >> "$LOG_FILE" ;;
        125) echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] FAILED (false-success) at $(date)" >> "$LOG_FILE" ;;
        127) echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] FAILED (screening unavailable or invalid) at $(date)" >> "$LOG_FILE" ;;
        126) echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] FAILED (output-file assertion) at $(date)" >> "$LOG_FILE" ;;
        *)   echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] FAILED with exit code ${EC} at $(date)" >> "$LOG_FILE" ;;
    esac

    if [ "$ATTEMPT" -lt "$MAX_ATTEMPTS" ]; then
        sleep "$BACKOFF_SECS"
    fi
done

return "$LAST_EXIT_CODE"
}

EXIT_STATUS=0
if [ ! -f "$SUCCESS_MARKER" ]; then
    generate_report
    EXIT_STATUS=$?
    if [ "$EXIT_STATUS" -eq 0 ]; then
    # Mobile ELI5 explainer, generated before publishing so it ships in the
    # same push. Best-effort: its exit status is logged but never fails the job.
    "${SCRIPT_DIR}/run_after_market_eli5.sh" "$TODAY"
    echo "ELI5 step exit=$? (see ${LOG_DIR}/after_market_eli5_${TODAY}.log)" >> "$LOG_FILE"

        touch "$PUBLISH_PENDING" && touch "$SUCCESS_MARKER" || exit 1
        /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
            --report-html "$EXPECTED_HTML" \
            --subject "Market Agents - After-Market Report - ${TODAY}" \
            >> "$LOG_FILE" 2>&1 || true
    fi
fi

if [ "$EXIT_STATUS" -eq 0 ]; then
    "${SCRIPT_DIR}/run_publish_reports.sh" >> "$LOG_FILE" 2>&1
    PUBLISH_STATUS=$?
    # Exit 3 = pushed to gh-pages, but GitHub Pages had not served the report yet
    # (typically a GitHub Pages/Actions incident). The report itself is fine, so
    # keep the success marker to avoid a costly regeneration and alert separately.
    if [ "$PUBLISH_STATUS" -eq 0 ] || [ "$PUBLISH_STATUS" -eq 3 ]; then
        rm -f "$PUBLISH_PENDING"
        if [ "$PUBLISH_STATUS" -eq 3 ]; then
            PUBLISH_LOG="${LOG_DIR}/publish_reports_${TODAY}.log"
            PAGES_LOG=$(tail -15 "$PUBLISH_LOG" 2>/dev/null || echo "(log unavailable)")
            /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
                --alert-text "After-Market report for ${TODAY} was pushed to gh-pages but is NOT live on GitHub Pages yet.
The report itself generated fine and is attached to the separate report email.
Check https://www.githubstatus.com/ and the repository Pages build log; the deploy
usually completes on its own once GitHub recovers.

${PAGES_LOG}

Full log: ${LOG_FILE}
Publish log: ${PUBLISH_LOG:-${LOG_DIR}/publish_reports_${TODAY}.log}" \
                --subject "Market Agents - GitHub Pages ALERT - ${TODAY}" \
                >> "$LOG_FILE" 2>&1 || true
        fi
    else
        EXIT_STATUS=$PUBLISH_STATUS
    fi
fi

# On any failure (claude failed, publish failed), send a plain-text alert.
if [ "$EXIT_STATUS" -ne 0 ]; then
    RECENT_LOG=$(tail -25 "$LOG_FILE" 2>/dev/null || echo "(log unavailable)")
    /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
        --alert-text "After-Market job failed on ${TODAY} (exit=${EXIT_STATUS}). Recent log tail:

${RECENT_LOG}

Full log: ${LOG_FILE}
Publish log: ${PUBLISH_LOG:-${LOG_DIR}/publish_reports_${TODAY}.log}" \
        --subject "Market Agents - After-Market ALERT - ${TODAY}" \
        >> "$LOG_FILE" 2>&1 || true
fi

echo "Completed: $(date), exit=$EXIT_STATUS" >> "$LOG_FILE"

exit "$EXIT_STATUS"
