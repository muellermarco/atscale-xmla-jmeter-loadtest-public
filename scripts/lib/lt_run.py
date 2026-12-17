"""`loadtest prepare`, `run`, `smoke` and `report`.

Purpose
    prepare: convert the kept queries of the set (review.csv) and generate one
             plan per stage in LOADTEST_USERS (1u always).
    run:     run one prepared stage with the existing run script, which also
             fetches diagnostics, builds the report and archives the run;
             then print the goals verdict.
    report:  rebuild the report of an archived run.

Run
    Imported by scripts/loadtest.py.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import _paths
import lt_check
import lt_review
import lt_sets
import lt_stages
from lt_common import (ARCHIVE_DIR, IS_WINDOWS, REPO_ROOT, UserError, confirm, env, python_cmd, rel, run,
                       say)

CONFIRM_FROM_USERS = 50
EXIT_GOALS_MISSED = 3
EXIT_ALL_FAILED = 2


# ------------------------------------------------------------- prepare

def prepare(qs: _paths.QuerySet, users: str | None) -> None:
    try:
        stages = lt_stages.parse_users(users if users is not None else env("LOADTEST_USERS"))
        rows = lt_stages.stage_rows(stages, env("LOADTEST_RAMP_SEC_PER_USER") or None, env("LOADTEST_THINK_SEC") or None)
        decisions = lt_review.read_decisions(qs.extracted / lt_review.FILE_NAME)
    except ValueError as exc:
        raise UserError(str(exc)) from exc
    records = lt_sets.load_export(qs)
    kept, dropped = lt_review.apply(records, decisions)
    if not kept:
        raise UserError("review.csv marks every query keep=no: nothing to test.")
    say(f"Set {qs.name}: {len(kept)} queries to test, {dropped} left out by review.csv.")
    with tempfile.TemporaryDirectory(prefix="loadtest-") as tmp:
        kept_file = Path(tmp) / "export.json"
        kept_file.write_text(json.dumps(kept, indent=2), encoding="utf-8")
        run(python_cmd("2-convert/convert-queries.py", "from-json", str(kept_file), "--set", qs.name, "--replace"))
    qs.jmeter.mkdir(parents=True, exist_ok=True)
    next_csv = qs.jmeter / "stages.next.csv"
    lt_stages.write_stages_csv(next_csv, rows)
    try:
        run(python_cmd("3-generate/generate-jmx.py", "--set", qs.name, "--all-stages", "--stages-csv", str(next_csv)))
    except UserError:
        next_csv.unlink(missing_ok=True)
        raise
    next_csv.replace(qs.jmeter / "stages.csv")
    wanted = {r["plan_file"] for r in rows}
    for old in qs.jmeter.glob("loadtest-*.jmx"):
        if old.name not in wanted:
            old.unlink()  # a stage removed from LOADTEST_USERS must not stay runnable
    say(f"\nPrepared stages: {', '.join(s.name for s in stages)}")
    say("Next: loadtest smoke   (1 user, every query once), then loadtest run <stage>")


# ------------------------------------------------------------- run

def query_count(plan: Path) -> int:
    text = plan.read_text(encoding="utf-8", errors="replace")
    return text.count("<HTTPSamplerProxy ") + text.count("<JDBCSampler ")


def list_stages(qs: _paths.QuerySet) -> None:
    rows = lt_stages.prepared_stages(qs.jmeter)
    if not rows:
        raise UserError(f"Set {qs.name} has no prepared stages. Run: loadtest prepare")
    say(f"Prepared stages of set {qs.name}:")
    for r in rows:
        n = query_count(qs.jmeter / r["plan_file"])
        users = int(r["users_max"])
        say(f"  {lt_stages.stage_name_of(r):<6} {users:>5} users x {n} queries = {users * n:>7} queries   {r['purpose']}")
    say("Run one with: loadtest run <stage>, e.g. loadtest run 1u")


def find_stage(qs: _paths.QuerySet, name: str) -> dict:
    try:
        wanted = lt_stages.parse_stage_name(name)
    except ValueError as exc:
        raise UserError(str(exc)) from exc
    for r in lt_stages.prepared_stages(qs.jmeter):
        if r["stage"] == wanted.stage_id:
            return r
    entry = f"{wanted.users}{'b' if wanted.burst else ''}"
    raise UserError(f"{wanted.name} is not prepared for set {qs.name}. Add {entry} to LOADTEST_USERS in config/.env "
                    "and run: loadtest prepare")


def _run_env(timeout: int | None) -> dict[str, str]:
    extra: dict[str, str] = {}
    if timeout:
        extra["JMETER_ARGS"] = f"{env('JMETER_ARGS')} -JQueryTimeoutSec={timeout}".strip()
    path = os.environ.get("PATH", "")
    # The run scripts call `python`/`python3`: put this interpreter first, so a
    # bundled Python on Windows (not on PATH) works for them too.
    path = os.path.dirname(sys.executable) + os.pathsep + path
    if not IS_WINDOWS and not shutil.which("jmeter") and lt_check.jmeter_on_path():
        path = str(lt_check.JMETER_HOME / "bin") + os.pathsep + path
    extra["PATH"] = path
    return extra


def _run_script(plan: Path, mode: str) -> list[str] | str:
    if IS_WINDOWS:
        # One command string with outer quotes: cmd /s strips exactly those, so
        # paths with spaces keep their own quotes.
        bat = REPO_ROOT / "scripts" / "4-run" / "windows" / "run-test.bat"
        return f'cmd /s /c ""{bat}" "{rel(plan)}" {mode}"'
    return ["bash", str(REPO_ROOT / "scripts" / "4-run" / "mac" / "run-test.sh"), rel(plan), mode]


def _confirm_big(qs: _paths.QuerySet, row: dict, assume_yes: bool) -> None:
    users = int(row["users_max"])
    if users < CONFIRM_FROM_USERS:
        return
    total = users * query_count(qs.jmeter / row["plan_file"])
    host = env("ATSCALE_API_BASE") or "AtScale"
    if not confirm(f"This sends about {total:,} queries from {users} users to {host} and its warehouse. Continue?", assume_yes):
        raise UserError("Stopped before the run.")


def run_stage(qs: _paths.QuerySet, name: str, *, mode: str, timeout: int | None, skip_check: bool,
              assume_yes: bool, strict: bool, insecure: bool) -> int:
    row = find_stage(qs, name)
    goal_check = lt_check.check_goals()
    if goal_check.status == "FAIL":  # also with --skip-check: a bad goal would only show after the load
        raise UserError(f"{goal_check.detail}. {goal_check.fix}")
    if not skip_check:
        say("Preflight check (skip with --skip-check):")
        if not lt_check.print_results(lt_check.run_checks(qs, insecure)):
            raise UserError("The preflight check failed: no load was sent.")
    _confirm_big(qs, row, assume_yes)
    before = set(ARCHIVE_DIR.glob("*/run-info.json"))
    plan = qs.jmeter / row["plan_file"]
    run(_run_script(plan, mode), extra_env=_run_env(timeout))
    new = sorted(set(ARCHIVE_DIR.glob("*/run-info.json")) - before, key=lambda p: p.stat().st_mtime)
    if not new:
        raise UserError("The run finished, but no archived run was found in results-archive/.")
    return verdict(new[-1].parent, strict)


def verdict(run_dir: Path, strict: bool) -> int:
    info = json.loads((run_dir / "run-info.json").read_text(encoding="utf-8"))
    head = info.get("headline") or {}
    say(f"\nRun folder: {rel(run_dir)}")
    if head.get("samples") and head.get("errors") == head.get("samples"):
        say("Every query failed: this is a setup problem, not a load result. Run: loadtest check")
        return EXIT_ALL_FAILED
    goals = head.get("goals")
    if not goals:
        say("No goals set (LOADTEST_GOALS in config/.env), so there is no verdict.")
        return 0
    say(f"Goals ({goals.get('source')}): {'PASS' if goals.get('passed') else 'FAIL'}")
    for r in goals.get("rows") or []:
        say(f"  {'PASS' if r.get('met') else 'FAIL':<5} {r.get('goal'):<16} observed {r.get('observed')}")
    for name in ("executive-summary.html", "summary-report.html"):
        if (run_dir / name).exists():
            say(f"Report: {rel(run_dir / name)}")
    return EXIT_GOALS_MISSED if strict and not goals.get("passed") else 0


# ------------------------------------------------------------- report

def resolve_run_dir(value: str | None) -> Path:
    if value:
        path = Path(value)
        path = path if path.is_absolute() else (REPO_ROOT / path)
        if not (path / "results.jtl").is_file():
            raise UserError(f"{value}: no results.jtl in that folder")
        return path.resolve()
    runs = sorted(ARCHIVE_DIR.glob("*/run-info.json"), key=lambda p: p.stat().st_mtime)
    if not runs:
        raise UserError("No archived runs yet.")
    return runs[-1].parent


DEFAULT_STAGES_DIR = REPO_ROOT / "scripts" / "defaults"


def _recorded_stages_csv(recorded: str | None) -> Path:
    """The stages file a run recorded in run-info.json. Runs from before the
    move of config/stages/ name a path that is gone: use the file of the
    same name in scripts/defaults/ then."""
    if not recorded:
        return DEFAULT_STAGES_DIR / "stages-loadtest-allqueries.csv"
    path = REPO_ROOT / recorded
    return path if path.is_file() else DEFAULT_STAGES_DIR / Path(recorded).name


def report(value: str | None) -> None:
    run_dir = resolve_run_dir(value)
    info = json.loads((run_dir / "run-info.json").read_text(encoding="utf-8")) if (run_dir / "run-info.json").is_file() else {}
    archived = run_dir / "stages.csv"  # the stages as they were for this run
    stages_csv = archived if archived.is_file() else _recorded_stages_csv(info.get("stages_csv"))
    run(python_cmd("5-report/build-report.py", "--results-dir", str(run_dir), "--stages-csv", str(stages_csv)))
    if info:
        # Keep the verdict in run-info.json in step with the rebuilt report (goals may have changed).
        summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
        goals = (summary.get("meta") or {}).get("goals")
        head = info.setdefault("headline", {})
        head.pop("goals", None)
        if goals:
            head["goals"] = {"passed": goals.get("passed"), "source": goals.get("source"),
                             "rows": [{"goal": r.get("goal"), "observed": r.get("observed_text"), "met": r.get("met")}
                                      for r in goals.get("rows") or []]}
        (run_dir / "run-info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    say(f"Report rebuilt in {rel(run_dir)}")
