#!/bin/bash
# After-Market ELI5 - mobile explainer derived from today's after-market report.
# Called by run_after_market_report.sh after the main report succeeds and
# before publishing, so both files go out in the same gh-pages push.
# Can also be run by hand:  scripts/run_after_market_eli5.sh [YYYY-MM-DD]
#
# Non-critical by design: the caller ignores this script's exit status, so a
# failed explainer never blocks publishing or emailing the main report.
# Kept in the same minimal style as run_after_market_report.sh (see the
# 2026-04-28 note there about heavy setup breaking claude under launchd).

PROJECT_DIR=/Users/takueisaotome/PycharmProjects/claude-market-agents
SCRIPT_DIR="${PROJECT_DIR}/scripts"
LOG_DIR="${PROJECT_DIR}/logs"
DATE="${1:-$(date +%Y-%m-%d)}"
LOG_FILE="${LOG_DIR}/after_market_eli5_${DATE}.log"

SOURCE_HTML="${PROJECT_DIR}/reports/${DATE}-after-market-report.html"
SOURCE_XPOST="${PROJECT_DIR}/reports/${DATE}-after-market-x-post.md"
EXPECTED_ELI5="${PROJECT_DIR}/reports/${DATE}-after-market-eli5.html"

source "${SCRIPT_DIR}/lib_retry.sh"

cd "$PROJECT_DIR" || exit 1

if [ ! -f "$SOURCE_HTML" ]; then
    echo "[ELI5] Source report missing: ${SOURCE_HTML} - skipping" >> "$LOG_FILE"
    exit 2
fi

# Rewriting an existing report is much lighter than the main job (no MCP
# calls), so a shorter watchdog keeps the publish step from being delayed long.
# Remove any earlier explainer for this date (e.g. a --force re-run) so a
# failed attempt can never publish numbers from a previous run.
rm -f "$EXPECTED_ELI5"

TIMEOUT_SECS=480
BACKOFF_SECS=20

generate_attempt() {
    # --tools limits the built-in tools that exist at all (--allowedTools only
    # pre-approves, and settings.local.json already allows Bash/WebSearch), and
    # --strict-mcp-config with no --mcp-config starts no MCP servers. Together
    # they make "no new data" a hard limit instead of a prompt request.
    claude -p "Create today's mobile ELI5 explainer. Follow the instructions in prompts/after-market-eli5.md with {DATE} = ${DATE}. Read ${SOURCE_HTML} and ${SOURCE_XPOST}, then write the explainer to ${EXPECTED_ELI5} (this exact path). Use the eli5 skill's approach. Work directly in this session: no sub-agents, no background tasks, no waiting." \
        --tools "Read,Write,Edit,Glob,Skill" \
        --allowedTools "Read Write Edit Glob Skill" \
        --strict-mcp-config
}

validate_output() {
    /opt/homebrew/bin/python3.11 "${SCRIPT_DIR}/validate_eli5.py" \
        "$EXPECTED_ELI5" "$SOURCE_HTML" "$SOURCE_XPOST" >> "$LOG_FILE" 2>&1 || {
        rm -f "$EXPECTED_ELI5"
        return 1
    }
}

run_claude_with_retry --timeout "$TIMEOUT_SECS" --retries 1 --backoff "$BACKOFF_SECS" \
    --log-file "$LOG_FILE" --validate validate_output \
    --require-output-file "$EXPECTED_ELI5" \
    -- generate_attempt
