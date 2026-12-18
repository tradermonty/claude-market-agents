#!/bin/bash
# lib_retry.sh - Shared timeout/retry library for launchd report jobs
#
# Usage:
#   source "$(dirname "${BASH_SOURCE[0]}")/lib_retry.sh"
#
#   run_claude_with_retry --timeout 900 --retries 2 --backoff 30 \
#       --log-file "$LOG_FILE" \
#       --require-output-file "reports/today.html" \
#       --require-output-file "reports/today.json" \
#       -- claude -p "..." --allowedTools "Bash Read Write ..."
#
# Run each job in its own Bash process group, without a setsid wrapper.
# A descendant can ignore TERM and outlive its parent. Keep the group ID
# through the entire grace period and never kill the watchdog mid-cleanup.
_run_with_timeout() (
    local timeout_secs="$1" log_file="$2" flag cmd watchdog rc
    shift 2
    flag=$(mktemp -d "${TMPDIR:-/tmp}/report-timeout.XXXXXX") || return 1
    set -m
    ( set +m; "$@" ) >> "$log_file" 2>&1 &
    cmd=$!
    (
        set +m
        sleep "$timeout_secs" || exit 1
        touch "$flag/expired"
        kill -TERM -- "-$cmd" 2>/dev/null
        sleep 5
        kill -KILL -- "-$cmd" 2>/dev/null
    ) </dev/null >/dev/null 2>&1 &
    watchdog=$!
    set +m
    wait "$cmd" 2>/dev/null
    rc=$?
    if [ -f "$flag/expired" ]; then
        wait "$watchdog" 2>/dev/null
        rm -f "$flag/expired"
        rc=124
    else
        kill -TERM -- "-$watchdog" 2>/dev/null
        wait "$watchdog" 2>/dev/null
    fi
    rmdir "$flag"
    return "$rc"
)

_file_mtime() {
    local path="$1"
    # GNU stat (Linux) accepts -c %Y but interprets -f as filesystem-info
    # mode and prints a multi-line summary while still exiting 0. So we must
    # detect the platform up front rather than rely on a fallback chain.
    if [ "$(uname)" = "Darwin" ]; then
        stat -f %m "$path" 2>/dev/null || echo 0
    else
        stat -c %Y "$path" 2>/dev/null || echo 0
    fi
}

# ---------------------------------------------------------------------------
# _log_has_false_success <log_file> <start_offset>
#
# Return 0 (true) iff the bytes written to <log_file> since <start_offset>
# contain a Claude CLI "Execution error" banner — the signature of a silent
# crash that nevertheless exits 0 (CLI 2.1.117 regression, 2026-04-22).
# ---------------------------------------------------------------------------
_log_has_false_success() {
    local log_file="$1"
    local start_offset="$2"
    [ -f "$log_file" ] || return 1
    [ "$log_file" = "/dev/null" ] && return 1
    tail -c +$((start_offset + 1)) "$log_file" 2>/dev/null \
        | grep -q "Execution error"
}

# ---------------------------------------------------------------------------
# run_claude_with_retry [options] -- <command...>
#
# Options:
#   --timeout <secs>           Per-attempt timeout (default: 900 = 15 min)
#   --retries <n>              Extra attempts after first failure (default: 2)
#   --backoff <secs>           Sleep between retries (default: 30)
#   --log-file <path>          Log file for status messages
#   --require-output-file <p>  (optional, repeatable) Assert <p> exists with
#                              mtime >= attempt start time. May be specified
#                              multiple times to require several artefacts; a
#                              run that exits 0 without producing every fresh
#                              <p> is treated as a failure (triggers retry).
#                              Useful for catching CLI crashes that exit 0
#                              but produce no artefact.
#
# Does NOT create a success marker; the caller is responsible for that.
#
# Returns:
#   0   - command succeeded
#   124 - all attempts timed out (last failure was timeout)
#   125 - all attempts produced a false-success ("Execution error" on exit 0)
#   127 - output validator rejected the last attempt
#   126 - all attempts failed the --require-output-file assertion
#   *   - last attempt's exit code (propagated for caller diagnostics)
# ---------------------------------------------------------------------------
run_claude_with_retry() {
    local validator="" attempt
    local timeout=900
    local retries=2
    local backoff=30
    local log_file="/dev/null"
    local -a require_output_files=()

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --validate) validator="$2"; shift 2 ;;
            --timeout)             timeout="$2";                       shift 2 ;;
            --retries)             retries="$2";                       shift 2 ;;
            --backoff)             backoff="$2";                       shift 2 ;;
            --log-file)            log_file="$2";                      shift 2 ;;
            --require-output-file) require_output_files+=("$2");       shift 2 ;;
            --)                    shift; break ;;
            *)                     break ;;
        esac
    done

    local max_attempts=$((retries + 1))
    local last_exit_code=1

    for ((attempt = 1; attempt <= max_attempts; attempt++)); do
        echo "" >> "$log_file"
        echo "[Attempt ${attempt}/${max_attempts}] Starting at $(date)" >> "$log_file"

        # Snapshot log size & wall-clock time BEFORE the attempt so we can
        # tell later whether (a) "Execution error" was printed in *this*
        # attempt, and (b) the required output file was written during it.
        local log_offset_before=0
        if [ -f "$log_file" ] && [ "$log_file" != "/dev/null" ]; then
            log_offset_before=$(wc -c < "$log_file" | tr -d ' ')
        fi
        local attempt_start_time
        attempt_start_time=$(date +%s)

        _run_with_timeout "$timeout" "$log_file" "$@"
        last_exit_code=$?

        # False-success detection (CLI crashed but exited 0)
        if [ "$last_exit_code" -eq 0 ] \
           && _log_has_false_success "$log_file" "$log_offset_before"; then
            echo "[Attempt ${attempt}/${max_attempts}] DETECTED 'Execution error' in output despite exit 0 - treating as failure" >> "$log_file"
            last_exit_code=125
        fi

        # Required output-file assertion (every file must exist and be fresh)
        if { [ "$last_exit_code" -eq 0 ] || [ "$last_exit_code" -eq 124 ]; } && [ "${#require_output_files[@]}" -gt 0 ]; then
            local original_status=$last_exit_code
            last_exit_code=0
            local require_path
            for require_path in "${require_output_files[@]}"; do
                if [ ! -f "$require_path" ]; then
                    echo "[Attempt ${attempt}/${max_attempts}] Required output file not found: ${require_path}" >> "$log_file"
                    last_exit_code=126
                    break
                fi
                local file_mtime
                file_mtime=$(_file_mtime "$require_path")
                if [ "$file_mtime" -lt "$attempt_start_time" ]; then
                    echo "[Attempt ${attempt}/${max_attempts}] Required output file stale (mtime=${file_mtime} < attempt_start=${attempt_start_time}): ${require_path}" >> "$log_file"
                    last_exit_code=126
                    break
                fi
            done
            if [ "$original_status" -eq 124 ] && [ "$last_exit_code" -ne 0 ]; then
                last_exit_code=124
            fi
        fi

        if [ "$last_exit_code" -eq 0 ] && [ -n "$validator" ]; then
            "$validator" || last_exit_code=127
        fi
        if [ "$last_exit_code" -eq 0 ]; then
            echo "[Attempt ${attempt}/${max_attempts}] Succeeded at $(date)" >> "$log_file"
            return 0
        fi

        case "$last_exit_code" in
            124) echo "[Attempt ${attempt}/${max_attempts}] TIMEOUT after ${timeout}s at $(date)" >> "$log_file" ;;
            125) echo "[Attempt ${attempt}/${max_attempts}] FAILED (false-success: Execution error on exit 0) at $(date)" >> "$log_file" ;;
            126) echo "[Attempt ${attempt}/${max_attempts}] FAILED (output-file assertion) at $(date)" >> "$log_file" ;;
            *)   echo "[Attempt ${attempt}/${max_attempts}] FAILED with exit code ${last_exit_code} at $(date)" >> "$log_file" ;;
        esac

        if [ "$attempt" -lt "$max_attempts" ]; then
            echo "[Retry] Waiting ${backoff}s before next attempt..." >> "$log_file"
            sleep "$backoff"
        fi
    done

    echo "[FAILED] All ${max_attempts} attempts exhausted at $(date)" >> "$log_file"
    return "$last_exit_code"
}

# ---------------------------------------------------------------------------
# acquire_lock <lock_dir>
#
# mkdir-based exclusive lock. Detects and reclaims stale locks from dead PIDs.
# Returns 0 on success, 1 if another live instance holds the lock.
# ---------------------------------------------------------------------------
acquire_lock() {
    local lock_dir="$1"

    if mkdir "$lock_dir" 2>/dev/null; then
        echo $$ > "${lock_dir}/pid"
        return 0
    fi

    # Lock exists - check if the holder is still alive
    local holder_pid
    holder_pid=$(cat "${lock_dir}/pid" 2>/dev/null)
    if [ -z "$holder_pid" ] || ! kill -0 "$holder_pid" 2>/dev/null; then
        # pid file missing/empty/corrupt, or holder is dead -> reclaim
        rm -rf "$lock_dir"
        if mkdir "$lock_dir" 2>/dev/null; then
            echo $$ > "${lock_dir}/pid"
            return 0
        fi
    fi

    return 1
}

# ---------------------------------------------------------------------------
# release_lock <lock_dir>
# ---------------------------------------------------------------------------
release_lock() {
    local lock_dir="$1"
    rm -rf "$lock_dir"
}

# ---------------------------------------------------------------------------
# cleanup_old_artifacts <dir> <days>
#
# Removes success markers and stale lock dirs older than <days>.
# ---------------------------------------------------------------------------
cleanup_old_artifacts() {
    local dir="$1"
    local days="$2"
    find "$dir" -maxdepth 1 -name ".*.success" -mtime +"$days" -delete 2>/dev/null
    find "$dir" -maxdepth 1 -name ".*.lock" -type d -mtime +"$days" -exec rm -rf {} + 2>/dev/null
}
