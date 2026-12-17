"""Guards for scheduled earnings and after-market reports.
No network: claude, the FMP skill script, publishing and email are all
stubbed."""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TODAY = "2026-11-16"


def make_sandbox(tmp_path: Path, report: str) -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "reports").mkdir()
    shutil.copy(ROOT / "scripts/lib_retry.sh", scripts)
    (scripts / "run_publish_reports.sh").write_text("#!/bin/sh\nexit 0\n")
    (scripts / "run_publish_reports.sh").chmod(0o755)
    (scripts / "send_report.py").write_text("")
    runner = (ROOT / f"scripts/run_{report}_report.sh").read_text()
    runner = runner.replace(
        "PROJECT_DIR=/Users/takueisaotome/PycharmProjects/claude-market-agents",
        f"PROJECT_DIR={tmp_path}",
    )
    runner = runner.replace("BACKOFF_SECS=30", "BACKOFF_SECS=0")
    runner = re.sub(r"TIMEOUT_SECS=\d+", "TIMEOUT_SECS=2", runner)
    runner = runner.replace("/opt/homebrew/bin/python3.11", sys.executable)
    (scripts / "runner.sh").write_text(runner)
    # claude stub: records that it ran, writes nothing (every attempt fails).
    (scripts / "claude").write_text(f"#!/bin/sh\ntouch '{tmp_path / 'claude_ran'}'\nexit 1\n")
    (scripts / "claude").chmod(0o755)
    (scripts / "date").write_text(
        f'#!/bin/sh\ncase "$1" in +%Y-%m-%d) echo {TODAY};; *) /bin/date "$@";; esac\n'
    )
    (scripts / "date").chmod(0o755)
    return scripts


def run(tmp_path: Path, scripts: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(scripts / "runner.sh"), *args],
        env={
            **os.environ,
            "PATH": f"{scripts}:{os.environ['PATH']}",
            "EARNINGS_SKILL_SCRIPT": str(tmp_path / "no-skill.py"),
            **env,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        timeout=60,
    )


def fake_skill(
    tmp_path: Path, stderr: str, stdout: str = '[{"symbol": "AAPL"}]', sleep: int = 0
) -> Path:
    path = tmp_path / "fake_skill.py"
    path.write_text(
        "import sys, time\n"
        f"time.sleep({sleep})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.stdout.write({stdout!r})\n"
    )
    return path


def prefetch(tmp_path: Path, skill: Path, **env: str) -> str:
    scripts = make_sandbox(tmp_path, "after_market")
    run(
        tmp_path,
        scripts,
        "--force",
        EARNINGS_SKILL_SCRIPT=str(skill),
        FMP_API_KEY="SECRETKEY123",
        **env,
    )
    return (tmp_path / "logs" / f"after_market_{TODAY}.log").read_text()


def cached(tmp_path: Path) -> bool:
    return (tmp_path / "logs" / f"earnings_calendar_{TODAY}.json").is_file()


def test_complete_calendar_is_cached(tmp_path):
    skill = fake_skill(
        tmp_path, "Fetching profiles for 5 companies...\nRetrieved 5 company profiles\n"
    )
    log = prefetch(tmp_path, skill)
    assert cached(tmp_path)
    assert "cached=yes" in log


def test_calendar_with_missing_profiles_is_not_cached(tmp_path):
    # FMP can answer 200 with an error dict, which the skill skips silently.
    skill = fake_skill(
        tmp_path, "Fetching profiles for 5 companies...\nRetrieved 3 company profiles\n"
    )
    log = prefetch(tmp_path, skill)
    assert not cached(tmp_path)
    assert "cached=no" in log


def test_prefetch_timeout_is_configurable(tmp_path):
    # Counts match, so only the watchdog can explain a non-cached result.
    skill = fake_skill(
        tmp_path,
        "Fetching profiles for 5 companies...\nRetrieved 5 company profiles\n",
        sleep=30,
    )
    start = time.monotonic()
    log = prefetch(tmp_path, skill, EARNINGS_FETCH_TIMEOUT="1")
    assert time.monotonic() - start < 20
    assert not cached(tmp_path)
    assert "cached=no" in log


def test_calendar_without_profile_counts_is_not_cached(tmp_path):
    # If the skill ever rewords its progress lines, fail closed.
    skill = fake_skill(tmp_path, "done\n")
    log = prefetch(tmp_path, skill)
    assert not cached(tmp_path)
    assert "cached=no" in log


def test_stderr_temp_file_is_removed(tmp_path):
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    skill = fake_skill(
        tmp_path, "Fetching profiles for 5 companies...\nRetrieved 5 company profiles\n"
    )
    prefetch(tmp_path, skill, TMPDIR=str(tmpdir))
    assert cached(tmp_path)
    assert list(tmpdir.iterdir()) == []


def test_apikey_never_written_unmasked_to_logs(tmp_path):
    # While the fetch is still running (when a launchd stop or reboot could
    # interrupt it), no file under logs/ may hold the raw key.
    probe = tmp_path / "probe_found_key"
    skill = tmp_path / "fake_skill.py"
    skill.write_text(
        "import sys, time, pathlib\n"
        "sys.stderr.write('Error: 429 for url https://x/api?symbol=A&apikey=SECRETKEY123 (Caused by x)\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(0.5)\n"
        f"logs = pathlib.Path({str(tmp_path / 'logs')!r})\n"
        "hits = [str(p) for p in logs.rglob('*') if p.is_file() and 'SECRETKEY123' in p.read_text(errors='ignore')]\n"
        f"pathlib.Path({str(probe)!r}).write_text('\\n'.join(hits))\n"
        "sys.stdout.write('[]')\n"
    )
    log = prefetch(tmp_path, skill)
    assert probe.read_text() == ""
    assert "apikey=***" in log
    for path in (tmp_path / "logs").rglob("*"):
        if path.is_file():
            assert "SECRETKEY123" not in path.read_text(errors="ignore"), path


def earnings_sandbox(tmp_path: Path) -> Path:
    scripts = make_sandbox(tmp_path, "earnings_trade")
    (scripts / "claude").write_text(
        f"""#!/bin/sh
printf '%s\\n' "$@" >> flags
echo "synthetic-secret on stdout"
echo "synthetic-secret on stderr" >&2
case "$MODE" in
    error) exit 42 ;;
    false_success) echo "Execution error: synthetic-secret"; exit 0 ;;
esac
touch reports/earnings_trade_analysis_{TODAY}.html
touch reports/earnings_trade_candidates_{TODAY}.json
touch reports/earnings_trade_X_message_{TODAY}.md
"""
    )
    (scripts / "validate_report_screening.py").write_text(
        "import os, sys\nprint('synthetic-secret')\nsys.exit(os.environ['MODE']=='unavailable')\n"
    )
    (scripts / "send_report.py").write_text(
        "import sys, pathlib\npathlib.Path('mail').write_text(str(sys.argv))\n"
        "print('synthetic-secret')\n"
    )
    return scripts


def test_earnings_no_raw_logs_or_alerts(tmp_path):
    scripts = earnings_sandbox(tmp_path)
    log = tmp_path / "logs" / f"earnings_trade_{TODAY}.log"
    log.write_text("previous-sensitive-output\n")
    for mode, expected in [("error", 42), ("false_success", 125), ("unavailable", 127)]:
        result = run(tmp_path, scripts, MODE=mode)
        assert result.returncode == expected
        mail = (tmp_path / "mail").read_text()
        assert f"exit={expected}" in mail
        assert "previous-sensitive-output" not in mail
        assert "synthetic-secret" not in mail
        assert "synthetic-secret" not in log.read_text()
    assert log.read_text().count("Starting at") == 9
    flags = (tmp_path / "flags").read_text().splitlines()
    assert "--no-session-persistence" in flags
    assert not any(flag.startswith("--debug") for flag in flags)
    assert flags[flags.index("--permission-mode") + 1] == "dontAsk"
    tools = flags[flags.index("--tools") + 1].split(",")
    assert {"Read", "Write", "Edit"} <= set(tools)
    assert not {"Bash", "Grep", "Glob", "Agent", "default"}.intersection(tools)
    denied = flags[flags.index("--disallowedTools") + 1].split()
    assert {"Bash", "Read(//**/.mcp.json)", "Read(//**/.env*)"} <= set(denied)


def test_earnings_pages_alert_omits_publish_log(tmp_path):
    scripts = earnings_sandbox(tmp_path)
    (scripts / "run_publish_reports.sh").write_text("#!/bin/sh\necho synthetic-secret\nexit 3\n")
    (tmp_path / "logs" / f"publish_reports_{TODAY}.log").write_text("synthetic-secret")
    assert run(tmp_path, scripts, MODE="success").returncode == 0
    assert (tmp_path / "logs" / f".earnings_trade_{TODAY}.success").exists()
    mail = (tmp_path / "mail").read_text()
    assert "GitHub Pages ALERT" in mail
    assert "synthetic-secret" not in mail
    assert "synthetic-secret" not in (tmp_path / "logs" / f"earnings_trade_{TODAY}.log").read_text()


def test_failed_publish_retries_without_generation_or_second_report_email(tmp_path):
    scripts = earnings_sandbox(tmp_path)
    (scripts / "send_report.py").write_text(
        "import sys\nwith open('mail','a') as f: print(sys.argv,file=f)\n"
    )
    (scripts / "run_publish_reports.sh").write_text("#!/bin/sh\necho attempt >> pushes\nexit 1\n")
    assert run(tmp_path, scripts, MODE="success").returncode == 1
    args = (tmp_path / "flags").read_text()
    assert (tmp_path / "logs" / f".earnings_trade_{TODAY}.success").exists()
    (scripts / "run_publish_reports.sh").write_text("#!/bin/sh\necho attempt >> pushes\n")
    for _ in range(2):
        assert run(tmp_path, scripts, MODE="error").returncode == 0
    assert (tmp_path / "flags").read_text() == args
    assert (tmp_path / "pushes").read_text().count("attempt") == 2
    assert (tmp_path / "mail").read_text().count("--report-html") == 1


def test_executor_failure_still_writes_trailer_and_warning(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\nif [ "$1" = "-c" ]; then echo fixture; exit 0; fi\necho CRITICAL\nexit 17\n'
    )
    python.chmod(0o755)
    signals = tmp_path / "live/signals"
    signals.mkdir(parents=True)
    (signals / f"trade_signals_{TODAY}_fixture.json").touch()
    for phase in ("place", "poll"):
        runner = Path(shutil.copy(ROOT / f"scripts/run_executor_{phase}.sh", scripts))
        result = subprocess.run(
            ["bash", str(runner)],
            capture_output=True,
            text=True,
            env={"HOME": str(tmp_path), "TODAY": TODAY, "PATH": os.environ["PATH"]},
            timeout=10,
        )
        assert result.returncode == 17
        assert "Critical issues" in result.stderr
        log = next((tmp_path / "logs").glob(f"executor_{phase}_*.log"))
        assert "Exit Status: 17" in log.read_text()
