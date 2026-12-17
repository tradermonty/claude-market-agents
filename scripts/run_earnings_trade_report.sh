#!/bin/bash
# Earnings Trade Report - launchd / cron Script
# Schedule: weekday 06:00 PT (configured in plist)
# Flags:  --force   Skip success marker check and re-run
#
# IMPORTANT (2026-04-28): Heavy script setup (PATH export, brace-block log
# headers, mkdir, find cleanup, lock file, etc.) was found to break Claude
# CLI 2.1.117+ when claude is later spawned via subshell under launchd —
# claude returns "Execution error" + exit 0 within ~5-13s, or rejects valid
# CLI options (e.g. "unknown option '--debug-file'"). The minimal-version
# bypass test (run_earnings_trade_minimal.sh) confirmed claude works fine
# when the script is short. So this script is intentionally minimal.

umask 077
PROJECT_DIR=/Users/takueisaotome/PycharmProjects/claude-market-agents
SCRIPT_DIR="${PROJECT_DIR}/scripts"
LOG_DIR="${PROJECT_DIR}/logs"
TODAY=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/earnings_trade_${TODAY}.log"
SUCCESS_MARKER="${LOG_DIR}/.earnings_trade_${TODAY}.success"

EXPECTED_HTML="${PROJECT_DIR}/reports/earnings_trade_analysis_${TODAY}.html"
EXPECTED_JSON="${PROJECT_DIR}/reports/earnings_trade_candidates_${TODAY}.json"
EXPECTED_XPOST="${PROJECT_DIR}/reports/earnings_trade_X_message_${TODAY}.md"

source "${SCRIPT_DIR}/lib_retry.sh"
cd "$PROJECT_DIR" || exit 1

PUBLISH_PENDING="${SUCCESS_MARKER}.publish-pending"
if [ "${1:-}" = "--force" ]; then
    rm -f "$SUCCESS_MARKER" "$PUBLISH_PENDING" || exit 1
elif [ -f "$SUCCESS_MARKER" ] && [ ! -f "$PUBLISH_PENDING" ]; then
    exit 0
fi

generate_report() {


# 2026-08-06: raised 900 -> 1200, matching run_after_market_report.sh. Primary
# runs 06:00 PT and the retry job 07:10 PT, so 3 x 1200s + backoff (~61 min)
# still finishes before the retry starts.
TIMEOUT_SECS=1200
MAX_ATTEMPTS=3
BACKOFF_SECS=30
LAST_EXIT_CODE=1

for ATTEMPT in 1 2 3; do
    echo "[Attempt ${ATTEMPT}/${MAX_ATTEMPTS}] Starting at $(date)" >> "$LOG_FILE"

    ATTEMPT_START_TIME=$(date +%s)

    # Run the analysis inline. Delegating to the earnings-trade-analyst agent
    # stalls (2026-08-06: six consecutive attempts timed out, the sub-agent
    # still running at 780s/30 turns with no files written), the same failure
    # mode already fixed on the after-market job, so Agent is deliberately
    # absent from --allowedTools and the prompt forbids background waiting.
    # --allowedTools only grants permissions. Limit the actual built-ins too:
    # shell pipelines can expose credentials before any log filtering runs.
    # Drain both streams without saving raw text, even on CLI errors.
    (
        claude -p "Run today's earnings trade analysis for ${TODAY}. Never inspect credentials, configuration, environment or logs. If a provider fails, report only a short failure category without raw responses or URLs. Follow the instructions in prompts/earnings-trade.md. Do the work directly in this session: call the finviz/fmp/alpaca MCP tools yourself and write all output files yourself. Do NOT delegate to the earnings-trade-analyst agent or any sub-agent, do NOT spawn background tasks or monitors, and do NOT sleep or wait for notifications - previous runs stalled that way and produced nothing. Save all output files directly in the reports/ folder (NOT in date subfolders). Required output paths (write to these exact paths): ${EXPECTED_HTML}, ${EXPECTED_JSON}, ${EXPECTED_XPOST}. Follow docs/report-screening-contract.md: record screening metadata in the candidates JSON, and write unavailable warning artifacts with candidates null on unverifiable screens. Write all three files before you finish." \
            --no-session-persistence \
            --disable-slash-commands \
            --permission-mode dontAsk \
            --tools "Read,Write,Edit,WebSearch,WebFetch,TodoWrite,ToolSearch" \
            --disallowedTools "Bash Agent Read(//**/.mcp.json) Read(//**/.env*) Read(//**/.claude.json) Read(//**/.claude/**) Read(//**/logs/**) Edit(//**/.mcp.json) Edit(//**/.env*)" \
            --allowedTools "Read Edit(./reports/**) WebSearch WebFetch TodoWrite ToolSearch mcp__finviz__* mcp__fmp-server__* mcp__alpaca__*" \
            2>&1 | LC_ALL=C awk '/Execution error/ { failed=1 } END { if (failed) exit 125 }'
        status=("${PIPESTATUS[@]}")
        if [ "${status[0]}" -ne 0 ]; then exit "${status[0]}"; fi
        exit "${status[1]}"
    ) &
    CMD_PID=$!

    ( sleep "$TIMEOUT_SECS" 2>/dev/null; touch "${LOG_DIR}/.timeout_flag.$$"; _kill_descendants "$CMD_PID" TERM; sleep 5 2>/dev/null; _kill_descendants "$CMD_PID" KILL ) &
    WATCHDOG_PID=$!

    wait "$CMD_PID" 2>/dev/null
    EC=$?
    kill "$WATCHDOG_PID" 2>/dev/null
    wait "$WATCHDOG_PID" 2>/dev/null

    if [ -f "${LOG_DIR}/.timeout_flag.$$" ]; then
        rm -f "${LOG_DIR}/.timeout_flag.$$"
        EC=124
    fi

    # Also check on EC=124 (timeout): the claude process can hang *after*
    # writing all output files, so a killed-by-watchdog attempt that already
    # produced fresh required files should count as success (see
    # 2026-07-02 after-market-report incident for the same failure mode).
    if [ "$EC" -eq 0 ] || [ "$EC" -eq 124 ]; then
        FILES_OK=1
        for REQ in "$EXPECTED_HTML" "$EXPECTED_JSON" "$EXPECTED_XPOST"; do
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
            "$EXPECTED_JSON" --source earnings_trading_screener --date "$TODAY" >/dev/null 2>&1 || EC=127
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
        touch "$PUBLISH_PENDING" && touch "$SUCCESS_MARKER" || exit 1
        /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
            --report-html "$EXPECTED_HTML" \
            --subject "Market Agents - Earnings Trade Report - ${TODAY}" \
            >/dev/null 2>&1 || true
    fi
fi

if [ "$EXIT_STATUS" -eq 0 ]; then
    "${SCRIPT_DIR}/run_publish_reports.sh" >/dev/null 2>&1
    PUBLISH_STATUS=$?
    # Exit 3 = pushed to gh-pages, but GitHub Pages had not served the report yet
    # (typically a GitHub Pages/Actions incident). The report itself is fine, so
    # keep the success marker to avoid a costly regeneration and alert separately.
    if [ "$PUBLISH_STATUS" -eq 0 ] || [ "$PUBLISH_STATUS" -eq 3 ]; then
        rm -f "$PUBLISH_PENDING"
        if [ "$PUBLISH_STATUS" -eq 3 ]; then
            PUBLISH_LOG="${LOG_DIR}/publish_reports_${TODAY}.log"
            /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
                --alert-text "Earnings Trade report for ${TODAY} was pushed to gh-pages but is NOT live on GitHub Pages yet.
The report itself generated fine and is attached to the separate report email.
Check https://www.githubstatus.com/ and the repository Pages build log; the deploy
usually completes on its own once GitHub recovers.

Full log: ${LOG_FILE}
Publish log: ${PUBLISH_LOG:-${LOG_DIR}/publish_reports_${TODAY}.log}" \
                --subject "Market Agents - GitHub Pages ALERT - ${TODAY}" \
                >/dev/null 2>&1 || true
        fi
    else
        EXIT_STATUS=$PUBLISH_STATUS
    fi
fi

# On any failure (claude failed, publish failed), send a plain-text alert.
if [ "$EXIT_STATUS" -ne 0 ]; then
    /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/send_report.py" \
        --alert-text "Earnings Trade job failed on ${TODAY} (exit=${EXIT_STATUS}).

Full log: ${LOG_FILE}
Publish log: ${PUBLISH_LOG:-${LOG_DIR}/publish_reports_${TODAY}.log}" \
        --subject "Market Agents - Earnings Trade ALERT - ${TODAY}" \
        >/dev/null 2>&1 || true
fi

echo "Completed: $(date), exit=$EXIT_STATUS" >> "$LOG_FILE"

exit "$EXIT_STATUS"
