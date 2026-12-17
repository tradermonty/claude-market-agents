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
    BACKOFF_SECS=30

    generate_attempt() {
        # Run the analysis inline. Delegating to the earnings-trade-analyst agent
        # stalls (2026-08-06: six consecutive attempts timed out, the sub-agent
        # still running at 780s/30 turns with no files written), the same failure
        # mode already fixed on the after-market job, so Agent is deliberately
        # absent from --allowedTools and the prompt forbids background waiting.
        # --allowedTools only grants permissions. Limit the actual built-ins too:
        # shell pipelines can expose credentials before any log filtering runs.
        # Drain both streams without saving raw text, even on CLI errors.
        claude -p "Run today's earnings trade analysis for ${TODAY}. Never inspect credentials, configuration, environment or logs. If a provider fails, report only a short failure category without raw responses or URLs. Follow the instructions in prompts/earnings-trade.md. Do the work directly in this session: call the finviz/fmp/alpaca MCP tools yourself and write all output files yourself. Do NOT delegate to the earnings-trade-analyst agent or any sub-agent, do NOT spawn background tasks or monitors, and do NOT sleep or wait for notifications - previous runs stalled that way and produced nothing. Save all output files directly in the reports/ folder (NOT in date subfolders). Required output paths (write to these exact paths): ${EXPECTED_HTML}, ${EXPECTED_JSON}, ${EXPECTED_XPOST}. Follow docs/report-screening-contract.md: record screening metadata in the candidates JSON, and write unavailable warning artifacts with candidates null on unverifiable screens. Write all three files before you finish." \
            --no-session-persistence \
            --disable-slash-commands \
            --permission-mode dontAsk \
            --tools "Read,Write,Edit,WebSearch,WebFetch,TodoWrite,ToolSearch" \
            --disallowedTools "Bash Agent Read(//**/.mcp.json) Read(//**/.env*) Read(//**/.claude.json) Read(//**/.claude/**) Read(//**/logs/**) Edit(//**/.mcp.json) Edit(//**/.env*)" \
            --allowedTools "Read Edit(./reports/**) WebSearch WebFetch TodoWrite ToolSearch mcp__finviz__* mcp__fmp-server__* mcp__alpaca__*" \
            2>&1 | LC_ALL=C awk '/Execution error/ { failed=1 } END { if (failed) exit 125 }'
        status=("${PIPESTATUS[@]}")
        if [ "${status[0]}" -ne 0 ]; then return "${status[0]}"; fi
        return "${status[1]}"
    }

    validate_output() {
        /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/validate_report_screening.py" \
                "$EXPECTED_JSON" --source earnings_trading_screener --date "$TODAY" >/dev/null 2>&1
    }

    run_claude_with_retry --timeout "$TIMEOUT_SECS" --retries 2 --backoff "$BACKOFF_SECS" \
        --log-file "$LOG_FILE" --validate validate_output \
        --require-output-file "$EXPECTED_HTML" \
        --require-output-file "$EXPECTED_XPOST" \
        --require-output-file "$EXPECTED_JSON" \
        -- generate_attempt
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
