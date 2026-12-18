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
            fetch_calendar() {
                FMP_API_KEY="$FMP_KEY" /opt/homebrew/bin/python3.11 "$EARNINGS_SKILL_SCRIPT" "$EC_START" "$EC_END" \
                    > "${EARNINGS_JSON}.tmp" 2> "$EC_ERR"
            }
            _run_with_timeout "${EARNINGS_FETCH_TIMEOUT:-900}" /dev/null fetch_calendar
            EC_EXIT=$?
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
    BACKOFF_SECS=30

    generate_attempt() {
        local DEBUG_LOG="${LOG_DIR}/claude_debug_after_market_${TODAY}_attempt${attempt}.log"
        # Run the report inline. Delegating to the after-market-reporter agent has
        # repeatedly stalled (the sub-agent spawns monitors / waits for
        # notifications and never writes the files), so Agent is deliberately
        # absent from --allowedTools and the prompt forbids background waiting.
        claude -p "Generate today's after-market report. Follow the instructions in prompts/after-market-report.md. Do the work directly in this session: call the finviz/alpaca MCP tools yourself and write all output files yourself. Do NOT delegate to the after-market-reporter agent or any sub-agent, do NOT spawn background tasks or monitors, and do NOT sleep or wait for notifications - previous runs stalled that way and produced nothing. The HTML must be saved to ${EXPECTED_HTML} and the X post must be saved to ${EXPECTED_XPOST} (these exact paths). Also write the screening availability artifact to ${EXPECTED_SCREENING} as specified in docs/report-screening-contract.md. ${EARNINGS_NOTE} Write all three files even when screening is unavailable." \
            --allowedTools "Bash Read Write Edit Glob Grep Skill WebSearch WebFetch TodoWrite mcp__finviz__* mcp__fmp-server__* mcp__alpaca__*" \
            --debug \
            --debug-file "$DEBUG_LOG"
    }

    validate_output() {
        /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/validate_report_screening.py" \
                "$EXPECTED_SCREENING" --source earnings_afterhours_screener --date "$TODAY" >> "$LOG_FILE" 2>&1
    }

    run_claude_with_retry --timeout "$TIMEOUT_SECS" --retries 2 --backoff "$BACKOFF_SECS" \
        --log-file "$LOG_FILE" --validate validate_output \
        --require-output-file "$EXPECTED_HTML" \
        --require-output-file "$EXPECTED_XPOST" \
        --require-output-file "$EXPECTED_SCREENING" \
        -- generate_attempt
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
