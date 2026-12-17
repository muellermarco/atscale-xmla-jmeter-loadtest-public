#!/usr/bin/env python3
"""Post-process a finished JMeter run: diagnose, report, archive -- in one go.

scripts/4-run/mac/run-test.sh and scripts/4-run/windows/run-test.bat call this automatically after JMeter exits, so a
run is a single command. It can also be re-run by hand on whatever is in
results/ (e.g. to rebuild the report with different SLA thresholds, or to
fetch diagnostics later once the API token is available).

What it does, in order:

1. Picks the stages file that matches the plan that ran, from the stage id
   JMeter baked into results.jtl's threadName (smoketest -> stages-smoketest.csv,
   anything else -> stages-loadtest-allqueries.csv). --stages-csv overrides.
2. Diagnose: runs fetch-query-diagnostics.py when ATSCALE_API_BASE and
   ATSCALE_API_TOKEN are set in config/.env (skipped otherwise, or with
   --skip-diagnostics). A failure here is reported but does not stop the
   report: the report then carries client timings only.
3. Report: runs build-report.py -> summary-report.{md,html},
   executive-summary.{html,json}, atscale-dashboard.html, summary.json.
4. Archive: copies everything in results/ to
   results-archive/<YYYYMMDD-HHMM>_[<set>_]<plan>[_<label>]/ (local time of the run
   start), writes run-info.json next to it with the headline numbers, and
   prints those numbers. results/ itself is left untouched, so the next run
   overwrites it as before while the archive keeps this one.
5. Zip: writes results-archive/results_[<set>_]<plan>_<YYYYMMDD-HHMMSS>.zip (local
   time of the run end) with the same content, ready to share. --no-zip
   skips it.

Exit code is non-zero when the report could not be built or the archive
could not be written; a skipped or failed diagnostics fetch alone is not an
error (it is stated in run-info.json and on the console).
"""
import argparse
import csv
import json
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env

REPO_ROOT = _env.REPO_ROOT
SCRIPTS = REPO_ROOT / "scripts" / "5-report"
RESULTS_DIR = REPO_ROOT / "results"
ARCHIVE_DIR = REPO_ROOT / "results-archive"
STAGES_LOADTEST = REPO_ROOT / "scripts" / "defaults" / "stages-loadtest-allqueries.csv"
STAGES_SMOKETEST = REPO_ROOT / "scripts" / "defaults" / "stages-smoketest.csv"

REPORT_OUTPUTS = ["summary-report.md", "summary-report.html", "summary.json", "atscale-dashboard.html",
                  "executive-summary.html", "executive-summary.json"]

REPORT_FILES = [
    "executive-summary.html",
    "summary-report.html",
    "summary-report.md",
    "atscale-dashboard.html",
    "jmeter-dashboard/index.html",
]


def log(msg: str) -> None:
    print(f"[process-results] {msg}", flush=True)


def stage_id_from_jtl(jtl: Path) -> str:
    """The stage id generate-jmx.py bakes into the thread-group name
    ('loadtest - NumberOfThreads users x ...' -> 'loadtest')."""
    with jtl.open(newline="") as f:
        for row in csv.DictReader(f):
            name = (row.get("threadName") or "").strip()
            if name:
                return name.split(" - ")[0].strip() if " - " in name else name.split(" ")[0]
    return ""


def pick_stages_csv(stage_id: str, plan_path: Path | None = None) -> Path:
    """The plan folder's own stages.csv (written by loadtest prepare) when it
    has a row for this stage, else the shipped defaults."""
    own = (REPO_ROOT / plan_path).parent / "stages.csv" if plan_path else None
    if own and own.is_file() and stage_id:
        with own.open(newline="") as f:
            if any((row.get("stage") or "").strip() == stage_id for row in csv.DictReader(f)):
                return own
    if stage_id.lower().startswith("smoketest"):
        return STAGES_SMOKETEST
    return STAGES_LOADTEST


HEARTBEAT_SEC = 15


def run_step(name: str, cmd: list[str]) -> bool:
    """Run one pipeline step, printing a heartbeat with the elapsed time every
    HEARTBEAT_SEC so a long step (e.g. the diagnostics API call) visibly
    still runs."""
    log(f"{name}: {' '.join(shlex.quote(c) for c in cmd)}")
    started = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=REPO_ROOT)
    while True:
        try:
            proc.wait(timeout=HEARTBEAT_SEC)
            break
        except subprocess.TimeoutExpired:
            log(f"{name}: still running ({time.monotonic() - started:.0f}s elapsed)")
    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        log(f"{name} failed (exit {proc.returncode}) after {elapsed:.0f}s.")
        return False
    log(f"{name}: done in {elapsed:.0f}s")
    return True


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def headline_numbers(results_dir: Path) -> dict:
    """Totals from the JMeter dashboard plus the executive summary verdict."""
    out: dict = {}
    total = read_json(results_dir / "jmeter-dashboard" / "statistics.json").get("Total") or {}
    if total:
        out.update(
            {
                "samples": total.get("sampleCount"),
                "errors": total.get("errorCount"),
                "error_pct": round(total.get("errorPct", 0.0), 2),
                "median_ms": round(total.get("medianResTime", 0.0)),
                "p90_ms": round(total.get("pct1ResTime", 0.0)),
                "p95_ms": round(total.get("pct2ResTime", 0.0)),
                "p99_ms": round(total.get("pct3ResTime", 0.0)),
                "max_ms": round(total.get("maxResTime", 0.0)),
                "throughput_qps": round(total.get("throughput", 0.0), 2),
            }
        )
    goals = (read_json(results_dir / "summary.json").get("meta") or {}).get("goals")
    if goals:
        out["goals"] = {"passed": goals.get("passed"), "source": goals.get("source"),
                        "rows": [{"goal": r.get("goal"), "observed": r.get("observed_text"), "met": r.get("met")}
                                 for r in goals.get("rows") or []]}
    summary = read_json(results_dir / "executive-summary.json").get("summary") or {}
    if summary:
        out["executive_summary"] = {
            "overall_pass": summary.get("overall_pass"),
            "success_rate": summary.get("success_rate"),
            "p95_all_ms": summary.get("p95_all"),
            "p99_all_ms": summary.get("p99_all"),
            "throughput_success_qps": summary.get("throughput_success"),
            "cache_hit_rate": summary.get("cache_hit_rate"),
            "monitoring_coverage": summary.get("monitoring_coverage"),
        }
    diag = results_dir / "query-diagnostics.jsonl"
    if diag.exists():
        with diag.open() as f:
            out["diagnostic_records"] = sum(1 for line in f if line.strip())
    return out


def run_targets(results_dir: Path) -> dict:
    """catalog/model of a one-target run, or the per-target rows of a
    multi-target run: both as build-report.py read them from the sample
    labels. config/.env only for a report that has neither."""
    meta = read_json(results_dir / "summary.json").get("meta") or {}
    target = meta.get("target")
    if target:
        return {"catalog": target.get("catalog", ""), "model": target.get("model", "")}
    targets = meta.get("targets")
    if targets:
        return {"targets": [{k: t.get(k) for k in ("catalog", "model", "samples", "errors", "p95", "cache_hit_rate")}
                            for t in targets]}
    return {"catalog": _env.os.environ.get("ATSCALE_SCHEMA", ""), "model": _env.os.environ.get("ATSCALE_TABLE", "")}


def run_name(plan_path: Path | None) -> str:
    """<set>_<plan> for a plan in queries/3-ready/jmeter/<set>/, else <plan>.
    Without the set, runs of the same plan from two sets get the same name."""
    if plan_path is None:
        return "run"
    parent = plan_path.parent.name
    if parent and parent != "jmeter" and plan_path.parent.parent.name == "jmeter":
        return f"{parent}_{plan_path.stem}"
    return plan_path.stem


def query_set_of(plan_path: Path | None) -> str | None:
    """The set of a plan in queries/3-ready/jmeter/<set>/, else None."""
    if plan_path is None:
        return None
    plan = Path(str(plan_path).replace("\\", "/"))
    return plan.parent.name if plan.parent.parent.name == "jmeter" and plan.parent.name else None


def archive_name(window: dict, plan_stem: str, label: str) -> str:
    start = window.get("start")
    try:
        when = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone()
    except (AttributeError, ValueError):
        when = datetime.now().astimezone()
    parts = [when.strftime("%Y%m%d-%H%M"), plan_stem]
    if label:
        parts.append("".join(c if c.isalnum() or c in "-_" else "-" for c in label.strip()).strip("-"))
    return "_".join(p for p in parts if p)


def zip_name(window: dict, plan_stem: str) -> str:
    """results_<plan>_<YYYYMMDD-HHMMSS>, local time of the run end."""
    end = window.get("end")
    try:
        when = datetime.fromisoformat(end.replace("Z", "+00:00")).astimezone()
    except (AttributeError, ValueError):
        when = datetime.now().astimezone()
    return f"results_{plan_stem}_{when.strftime('%Y%m%d-%H%M%S')}"


def write_zip(src: Path, dest_dir: Path, name: str) -> Path:
    """Zip the contents of src to dest_dir/<name>.zip (suffixed -2, -3, ... if taken)."""
    base = dest_dir / name
    n = 2
    while base.with_suffix(".zip").exists():
        base = dest_dir / f"{name}-{n}"
        n += 1
    return Path(shutil.make_archive(str(base), "zip", root_dir=src))


def unique_dir(base: Path) -> Path:
    if not base.exists():
        return base
    n = 2
    while (Path(f"{base}-{n}")).exists():
        n += 1
    return Path(f"{base}-{n}")


def redact_endpoint(url: str) -> str:
    """Host only: the XMLA URL carries the access token in its path."""
    if not url:
        return ""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else url


def rel(path: Path) -> Path:
    """Repo-relative for display when possible, else absolute."""
    path = path.resolve()
    return path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path


def fmt_ms(v) -> str:
    if v is None:
        return "n/a"
    return f"{v / 1000:.2f} s" if v < 10000 else f"{v / 1000:.0f} s"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--jmx", type=Path, default=None, help="The plan that was run; its file name names the archive folder (default: read from results/run-window.json if run-test wrote it there, else 'run')")
    parser.add_argument("--label", default="", help="Extra suffix for the archive folder name, e.g. 'cache-warm'")
    parser.add_argument("--stages-csv", type=Path, default=None, help="Override the stages file (default: chosen from the stage id in results.jtl)")
    parser.add_argument("--skip-diagnostics", action="store_true", help="Do not call the AtScale Query Monitor API even if config/.env has the credentials")
    parser.add_argument("--insecure", action="store_true", help="Passed through to fetch-query-diagnostics.py (self-signed certificate)")
    parser.add_argument("--report-args", default="", help="Extra arguments for build-report.py, one string, e.g. \"--sla-p95-ms 5000 --sla-min-qps 5\"")
    parser.add_argument("--archive-dir", type=Path, default=ARCHIVE_DIR, help=f"Where archived runs go (default: {ARCHIVE_DIR.relative_to(REPO_ROOT)}/)")
    parser.add_argument("--no-archive", action="store_true", help="Diagnose and report only; leave the run in results/ without copying it")
    parser.add_argument("--no-zip", action="store_true", help="Do not write results_<plan>_<end timestamp>.zip to the archive dir")
    args = parser.parse_args()

    _env.load_env()

    jtl = RESULTS_DIR / "results.jtl"
    if not jtl.exists():
        log(f"{jtl} not found -- nothing to process. Run scripts/4-run/mac/run-test.sh first.")
        return 1

    window = read_json(RESULTS_DIR / "run-window.json")
    plan_path = args.jmx or (Path(window["plan"]) if window.get("plan") else None)
    plan_stem = run_name(plan_path)

    stage_id = stage_id_from_jtl(jtl)
    stages_csv = args.stages_csv or pick_stages_csv(stage_id, plan_path)
    log(f"stage id '{stage_id or '?'}' -> stages file {stages_csv.relative_to(REPO_ROOT) if stages_csv.is_relative_to(REPO_ROOT) else stages_csv}")

    # 1. Diagnose (optional)
    diagnostics = "skipped"
    have_api = bool(_env.os.environ.get("ATSCALE_API_BASE")) and bool(_env.os.environ.get("ATSCALE_API_TOKEN"))
    if args.skip_diagnostics:
        log("diagnostics skipped (--skip-diagnostics).")
    elif not have_api:
        log("diagnostics skipped: ATSCALE_API_BASE / ATSCALE_API_TOKEN not set in config/.env. The report will carry client timings only.")
    else:
        cmd = [sys.executable, str(SCRIPTS / "fetch-query-diagnostics.py"), "--stages-csv", str(stages_csv)]
        if args.insecure:
            cmd.append("--insecure")
        diagnostics = "fetched" if run_step("diagnose", cmd) else "failed"
        if diagnostics == "failed":
            log("continuing without AtScale diagnostics; re-run 'python3 scripts/5-report/process-results.py' later to add them.")

    # 2. Report. Remove the outputs of an earlier report first: if this one
    # fails, the archive must not carry the earlier run's numbers and verdict.
    for name in REPORT_OUTPUTS:
        (RESULTS_DIR / name).unlink(missing_ok=True)
    cmd = [sys.executable, str(SCRIPTS / "build-report.py"), "--stages-csv", str(stages_csv)] + shlex.split(args.report_args)
    report_ok = run_step("report", cmd)

    numbers = headline_numbers(RESULTS_DIR)

    # 3. Archive
    dest = None
    if not args.no_archive:
        args.archive_dir.mkdir(parents=True, exist_ok=True)
        dest = unique_dir(args.archive_dir / archive_name(window, plan_stem, args.label))
        try:
            shutil.copytree(RESULTS_DIR, dest, ignore=shutil.ignore_patterns(".gitkeep", ".DS_Store"))
            # The stages as they were for this run: a later `loadtest prepare` rewrites the set's file.
            shutil.copy2(stages_csv, dest / "stages.csv")
        except OSError as exc:
            log(f"archive failed: {exc}")
            return 1
        info = {
            "archived_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "plan": str(plan_path) if plan_path else None,
            "query_set": query_set_of(plan_path),
            "label": args.label or None,
            "stage_id": stage_id,
            "stages_csv": str(stages_csv.relative_to(REPO_ROOT)) if stages_csv.is_relative_to(REPO_ROOT) else str(stages_csv),
            "run_window": {"start": window.get("start"), "end": window.get("end")},
            "xmla_host": redact_endpoint(window.get("xmla_endpoint", "")),
            **run_targets(RESULTS_DIR),
            "diagnostics": diagnostics,
            "report": "built" if report_ok else "failed",
            "headline": numbers,
            "files": sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file() and "jmeter-dashboard" not in p.parts) + ["jmeter-dashboard/ (JMeter HTML dashboard)"],
        }
        (dest / "run-info.json").write_text(json.dumps(info, indent=2))

    # 4. Zip (the archived copy incl. run-info.json, or results/ with --no-archive)
    zip_path = None
    if not args.no_zip:
        args.archive_dir.mkdir(parents=True, exist_ok=True)
        try:
            zip_path = write_zip(dest or RESULTS_DIR, args.archive_dir, zip_name(window, plan_stem))
        except OSError as exc:
            log(f"zip failed: {exc}")
            return 1

    # Console summary
    print()
    print("=" * 72)
    print(f"Run: {plan_stem}" + (f" [{args.label}]" if args.label else "") + f"   window {window.get('start', '?')} -> {window.get('end', '?')}")
    if numbers:
        print(f"Samples {numbers.get('samples')}   errors {numbers.get('errors')} ({numbers.get('error_pct')}%)   throughput {numbers.get('throughput_qps')} q/s")
        print(f"Median {fmt_ms(numbers.get('median_ms'))}   P95 {fmt_ms(numbers.get('p95_ms'))}   P99 {fmt_ms(numbers.get('p99_ms'))}   worst {fmt_ms(numbers.get('max_ms'))}")
        es = numbers.get("executive_summary") or {}
        if es:
            verdict = "PASS" if es.get("overall_pass") else "NOT MET"
            print(f"Executive summary {'goals' if numbers.get('goals') else 'SLA'} check: {verdict}   cache hit rate {es.get('cache_hit_rate')}   diagnostics coverage {es.get('monitoring_coverage')}")
    print(f"Diagnostics: {diagnostics}   Report: {'built' if report_ok else 'FAILED'}")
    if dest:
        print(f"Archived to: {rel(dest)}/")
        for name in REPORT_FILES:
            if (dest / name).exists():
                print(f"  {rel(dest) / name}")
    if zip_path:
        print(f"Zipped to:   {rel(zip_path)}")
    print("=" * 72)
    return 0 if report_ok else 1


if __name__ == "__main__":
    sys.exit(main())
