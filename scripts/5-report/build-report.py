#!/usr/bin/env python3
"""Join results.jtl (client-observed) with query-diagnostics.jsonl (AtScale's
own phase breakdown) and render results/summary-report.html + .md.

Correlation is by exact query id when available: generate-jmx.py's Regex
Extractor captures AtScale's `as:queryId` SOAP header into the
`atscale_query_id` JMeter variable, and run-test.sh's
`-Jsample_variables=atscale_query_id` puts it in results.jtl as an extra
column -- confirmed live (2026-09-18) to be exactly the `queryId` GET
/v1/query returns for that query. If that column is missing or empty (an
older run, or a .jmx generated before this fix), this falls back to
timestamp-bucketing each diagnostic record into the stage window it falls in
(matching thread-group name to stages.csv id) -- a coarser join used only as
a fallback.

SQL samples (JDBC, PostgreSQL wire protocol) carry no AtScale query id: the
protocol returns none. They count in latency, throughput and success rate,
but not in the monitoring coverage SLA, which is measured on XMLA samples only.
In a plan that mixes XMLA and SQL, the phase breakdown covers the XMLA queries.
"""
import argparse
import csv
import html
import json
import math
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env
import goals as _goals

REPO_ROOT = _env.REPO_ROOT
RESULTS_DIR = REPO_ROOT / "results"
STAGES_CSV = REPO_ROOT / "scripts" / "defaults" / "stages-loadtest-allqueries.csv"
JTL_PATH = RESULTS_DIR / "results.jtl"
DIAG_PATH = RESULTS_DIR / "query-diagnostics.jsonl"
RUN_WINDOW_PATH = RESULTS_DIR / "run-window.json"
EXTRACTED_ROOT = REPO_ROOT / "queries" / "1-extracted"


def set_results_dir(path: Path) -> None:
    """Read and write the run files in another folder, e.g. an archived run."""
    global RESULTS_DIR, JTL_PATH, DIAG_PATH, RUN_WINDOW_PATH
    RESULTS_DIR = path
    JTL_PATH = path / "results.jtl"
    DIAG_PATH = path / "query-diagnostics.jsonl"
    RUN_WINDOW_PATH = path / "run-window.json"

EVENT_NAMES = ["Inbound Query", "Planning", "Outbound", "Result Processing"]
# generate-jmx.py sampler labels start "Q07 MDX <id> - ...": the language is the second word.
LABEL_LANGUAGE = re.compile(r"^Q\d+ (MDX|DAX|SQL)\b")
# Inline labels carry "... - Catalog: <c> - Model: <m> - Threads: ..", the
# CSV-driven plans of a multi-target set "XMLA Execute - Catalog: <c> - Model: <m>".
LABEL_TARGET = re.compile(r" - Catalog: (.*?) - Model: (.*?)(?: - Threads: .*)?$")


def label_target(label: str) -> tuple[str, str] | None:
    """(catalog, model) a sample ran against, from its label; None if absent
    or if JMeter left a variable unresolved (e.g. ${CatalogName})."""
    m = LABEL_TARGET.search(label or "")
    if not m or "${" in m.group(1) + m.group(2):
        return None
    return (m.group(1), m.group(2))


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(pct / 100 * (len(s) - 1))))
    return s[k]


def load_stages(stages_csv: Path = STAGES_CSV) -> list[dict]:
    with stages_csv.open() as f:
        return sorted(csv.DictReader(f), key=lambda s: int(s["order"]))


def load_jtl_samples() -> list[dict]:
    if not JTL_PATH.exists():
        raise SystemExit(f"{JTL_PATH} not found -- run scripts/4-run/mac/run-test.sh first.")
    with JTL_PATH.open() as f:
        reader = csv.DictReader(f)
        samples = []
        for row in reader:
            thread_name = row.get("threadName", "")
            stage = thread_name.split(" - ")[0].strip() if " - " in thread_name else thread_name.strip()
            query_id = (row.get("atscale_query_id") or "").strip()
            if query_id == "NOTFOUND":
                query_id = ""
            lang = LABEL_LANGUAGE.match(row.get("label", ""))
            samples.append(
                {
                    "stage": stage,
                    "language": lang.group(1) if lang else "",
                    "target": label_target(row.get("label", "")),
                    "label": row.get("label", ""),
                    "elapsed": float(row.get("elapsed", 0) or 0),
                    "success": row.get("success", "").lower() == "true",
                    "query_id": query_id,
                    "response_code": (row.get("responseCode") or "").strip(),
                    "response_message": (row.get("responseMessage") or "").strip(),
                    "all_threads": int(row.get("allThreads", 0) or 0),
                    "timestamp_ms": float(row.get("timeStamp", 0) or 0),
                    # thread-group name (JMeter appends " <group>-<thread>");
                    # generate-jmx.py bakes the pacing ("think 3-8s" / "no
                    # think time") into it, so the report can state what ran.
                    "thread_group": re.sub(r"\s+\d+-\d+$", "", thread_name).strip(),
                }
            )
    return samples


def pacing_from_samples(samples: list[dict]) -> str:
    names = {s["thread_group"] for s in samples if s.get("thread_group")}
    labels = set()
    for name in names:
        m = re.search(r"think (\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)s", name)
        mc = re.search(r"think (\d+(?:\.\d+)?)s", name)
        if m:
            labels.add(f"{m.group(1)}-{m.group(2)}s uniform-random think time before each query")
        elif mc:
            labels.add(f"constant {mc.group(1)}s pause before each query (TPC-DS-benchmark style: nearly every thread stays in flight)")
        elif "no think time" in name:
            labels.add("no think time (every user permanently in flight)")
    if not labels:
        # Plans generated before the think-time option existed carried no
        # timer at all and no label -- that IS back-to-back.
        return "no think time (every user permanently in flight; plan predates the --think-time option)"
    return "; ".join(sorted(labels))


def peak_in_flight(samples: list[dict]) -> int:
    """Max number of requests simultaneously open, from each sample's own
    start/end -- the queue depth the server actually saw. Unlike JMeter's
    allThreads, which counts threads alive (with think time most of them
    are pausing at any instant, not waiting on a response)."""
    events = []
    for s in samples:
        if s["timestamp_ms"]:
            events.append((s["timestamp_ms"], 1))
            events.append((s["timestamp_ms"] + s["elapsed"], -1))
    events.sort()
    peak = cur = 0
    for _, delta in events:
        cur += delta
        peak = max(peak, cur)
    return peak


def join_diagnostics(samples: list[dict], diagnostics: list[dict]) -> tuple[dict, str]:
    """Map each stage id to its matched diagnostic records, plus the join mode used.

    Prefers an exact queryId join (atscale_query_id column in results.jtl,
    matched against query-diagnostics.jsonl's queryId). Falls back to the
    diagnostic record's own timestamp-bucketed "stage" field if no sample
    carries a usable query id (e.g. an older run/.jmx predating the Regex
    Extractor).
    """
    by_id = {d["queryId"]: d for d in diagnostics if d.get("queryId")}
    id_samples = [s for s in samples if s["query_id"]]

    stage_diag: dict[str, list[dict]] = {}
    if id_samples:
        for s in id_samples:
            d = by_id.get(s["query_id"])
            if d is not None:
                stage_diag.setdefault(s["stage"], []).append(d)
        return stage_diag, "queryId"

    for d in diagnostics:
        stage = d.get("stage")
        if stage:
            stage_diag.setdefault(stage, []).append(d)
    return stage_diag, "timestamp-bucket"


def load_diagnostics() -> list[dict]:
    if not DIAG_PATH.exists():
        return []
    records = []
    with DIAG_PATH.open() as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def cache_hit(rec: dict) -> bool:
    return "CACHE" in (rec.get("optimization") or [])


def env_target() -> tuple[str, str]:
    """catalog/model from config/.env, for plans whose labels carry no target.
    ATSCALE_TABLE may be `model`, `catalog/model` or a list (then no model)."""
    catalog = _env.os.environ.get("ATSCALE_SCHEMA", "").strip()
    table = _env.os.environ.get("ATSCALE_TABLE", "").strip()
    if "," in table:
        return catalog, ""
    if "/" in table:
        cat, _, model = table.partition("/")
        return cat.strip(), model.strip()
    return catalog, table


def run_target(samples: list[dict]) -> dict:
    """The catalog and model a one-target run ran against: from the sample
    labels, which JMeter resolved at run time, else from config/.env."""
    targets = {s["target"] for s in samples if s.get("target")}
    if len(targets) == 1:
        catalog, model = next(iter(targets))
        return {"catalog": catalog, "model": model, "source": "results.jtl labels"}
    catalog, model = env_target()
    return {"catalog": catalog, "model": model, "source": "config/.env"}


def target_text(target: dict) -> str:
    parts = [p for p in (target.get("catalog"), target.get("model")) if p]
    return " / ".join(parts) or "n/a"


def build_target_rows(samples: list[dict], diagnostics: list[dict]) -> list[dict]:
    """One row per (catalog, model) the samples ran against: samples, error
    rate, P50/P95, throughput share and cache-hit rate. [] for a run with
    fewer than two targets, so one-target reports stay as they were.
    Throughput uses the whole run's span, so the rows add up to the total."""
    targets = sorted({s["target"] for s in samples if s.get("target")})
    if len(targets) < 2:
        return []
    timed = [s for s in samples if s["timestamp_ms"]]
    span_s = ((max(s["timestamp_ms"] + s["elapsed"] for s in timed) - min(s["timestamp_ms"] for s in timed)) / 1000.0) if timed else 0.0
    by_id = {d["queryId"]: d for d in diagnostics if d.get("queryId")}
    rows = []
    for catalog, model in targets:
        group = [s for s in samples if s.get("target") == (catalog, model)]
        ok = [s for s in group if s["success"]]
        elapsed = [s["elapsed"] for s in group]
        matched = [by_id[s["query_id"]] for s in group if s["query_id"] in by_id]
        rows.append({
            "catalog": catalog,
            "model": model,
            "samples": len(group),
            "errors": len(group) - len(ok),
            "error_rate": (len(group) - len(ok)) / len(group) if group else None,
            "p50": percentile(elapsed, 50) if elapsed else None,
            "p95": percentile(elapsed, 95) if elapsed else None,
            "throughput_success": (len(ok) / span_s) if span_s > 0 else 0.0,
            "matched": len(matched),
            "cache_hit_rate": (sum(1 for d in matched if cache_hit(d)) / len(matched)) if matched else None,
        })
    unlabeled = sum(1 for s in samples if not s.get("target"))
    if unlabeled:
        rows.append({"catalog": "(no target in label)", "model": "", "samples": unlabeled, "errors": None,
                     "error_rate": None, "p50": None, "p95": None, "throughput_success": None, "matched": 0,
                     "cache_hit_rate": None})
    return rows


def event_durations(rec: dict, name: str) -> list[float]:
    # fetch-query-diagnostics.py writes "duration": null when the engine
    # recorded no timing for a phase (e.g. a query rejected at catalog lookup
    # never plans or dispatches). .get()'s default doesn't cover an explicit
    # null, so filter it here or statistics.mean() blows up on the None.
    return [e["duration"] for e in (rec.get("events") or []) if e.get("name") == name and e.get("duration") is not None]


def _window_minutes(window: dict | None) -> float | None:
    """Real run duration from run-window.json's start/end, if both are there."""
    if not window or not window.get("start") or not window.get("end"):
        return None
    try:
        start = datetime.fromisoformat(window["start"].replace("Z", "+00:00")).astimezone(timezone.utc)
        end = datetime.fromisoformat(window["end"].replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
    minutes = (end - start).total_seconds() / 60.0
    return minutes if minutes > 0 else None


def build_stage_rows(stages: list[dict], samples: list[dict], diagnostics: list[dict], cache_dominant_threshold: float, slo_cache_ms: int, slo_passthrough_ms: int, window: dict | None = None) -> tuple[list[dict], str]:
    stage_diag_map, join_mode = join_diagnostics(samples, diagnostics)
    rows = []
    for stage in stages:
        stage_id = stage["stage"]
        stage_samples = [s for s in samples if s["stage"] == stage_id]
        stage_diag = stage_diag_map.get(stage_id, [])

        elapsed = [s["elapsed"] for s in stage_samples]
        error_rate = (1 - sum(s["success"] for s in stage_samples) / len(stage_samples)) if stage_samples else None

        # Throughput over the time the run actually took. The loopcount /
        # all-queries plans have no fixed hold (hold_sec 0 -- they end when
        # every thread has finished its queries), so the stages-csv duration
        # is only a fallback for runs without a run-window.json. Measured
        # from the samples themselves when this stage has any, since one run
        # is one stage on these plans.
        if stage_samples and all(s["timestamp_ms"] for s in stage_samples):
            first = min(s["timestamp_ms"] for s in stage_samples)
            last = max(s["timestamp_ms"] + s["elapsed"] for s in stage_samples)
            hold_min = (last - first) / 60000.0
        else:
            hold_min = _window_minutes(window) or ((int(stage["ramp_up_sec"]) + int(stage["hold_sec"])) / 60.0)
        achieved_qpm = (len(stage_samples) / hold_min) if hold_min else 0.0

        cache_hits = sum(1 for d in stage_diag if cache_hit(d)) if stage_diag else 0
        cache_hit_rate = (cache_hits / len(stage_diag)) if stage_diag else None
        cache_dominant = (cache_hit_rate or 0) >= cache_dominant_threshold
        slo_ms = slo_cache_ms if cache_dominant else slo_passthrough_ms

        p95_client = percentile(elapsed, 95) if elapsed else None
        passed = (p95_client is not None and p95_client < slo_ms and (error_rate or 0) == 0)

        atscale_durations = [d.get("duration", 0) for d in stage_diag if d.get("duration") is not None]
        warehouse_wait_vals = [d.get("warehouse_wait_ms") for d in stage_diag if d.get("warehouse_wait_ms") is not None]

        phases = {}
        for name in EVENT_NAMES:
            vals = []
            for d in stage_diag:
                vals.extend(event_durations(d, name))
            phases[name] = {
                "avg": statistics.mean(vals) if vals else None,
                "p95": percentile(vals, 95) if vals else None,
            }

        rows.append(
            {
                "stage": stage_id,
                "purpose": stage["purpose"],
                "users_max": int(stage["users_max"]),
                "target_qpm_min": int(stage["target_qpm_min"]),
                "target_qpm_max": int(stage["target_qpm_max"]),
                "achieved_qpm": achieved_qpm,
                "sample_count": len(stage_samples),
                "p50": percentile(elapsed, 50) if elapsed else None,
                "p95": p95_client,
                "p99": percentile(elapsed, 99) if elapsed else None,
                "error_rate": error_rate,
                "slo_ms": slo_ms,
                "cache_dominant": cache_dominant,
                "passed": passed,
                "cache_hit_rate": cache_hit_rate,
                "phases": phases,
                "atscale_total_avg": statistics.mean(atscale_durations) if atscale_durations else None,
                "atscale_total_p95": percentile(atscale_durations, 95) if atscale_durations else None,
                "warehouse_wait_avg": statistics.mean(warehouse_wait_vals) if warehouse_wait_vals else None,
                "warehouse_wait_p95": percentile(warehouse_wait_vals, 95) if warehouse_wait_vals else None,
                "diag_count": len(stage_diag),
            }
        )
    return rows, join_mode


def fmt_ms(v) -> str:
    return "n/a" if v is None else f"{v:,.0f} ms"


def fmt_pct(v) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def growth_analysis(rows: list[dict]) -> str:
    ramp_rows = [r for r in rows if r["stage"] not in ("warmup", "soak") and r["phases"]["Planning"]["avg"] is not None]
    if len(ramp_rows) < 2:
        return "Not enough stage data with AtScale diagnostics to compare phase growth across concurrency."
    first, last = ramp_rows[0], ramp_rows[-1]
    growth = {}
    for name in EVENT_NAMES:
        a, b = first["phases"][name]["avg"], last["phases"][name]["avg"]
        if a is not None and b is not None:
            growth[name] = b - a
    if not growth:
        return "Not enough per-phase data to compare growth across concurrency."
    fastest = max(growth, key=growth.get)
    verdict = (
        "Outbound growing fastest points at the warehouse as the concurrency constraint."
        if fastest == "Outbound"
        else "Planning growing fastest points at the AtScale engine tier itself as the constraint."
        if fastest == "Planning"
        else f"{fastest} grew the most, which doesn't map to the usual warehouse-vs-engine split -- inspect events[] directly."
    )
    lines = [f"- {name}: {first['phases'][name]['avg']:.0f} ms -> {last['phases'][name]['avg']:.0f} ms ({growth.get(name, 0):+.0f} ms)" for name in EVENT_NAMES if first["phases"][name]["avg"] is not None and last["phases"][name]["avg"] is not None]
    return f"From {first['stage']} to {last['stage']}:\n" + "\n".join(lines) + f"\n\n**{verdict}**"


def overall_verdict(rows: list[dict]) -> str:
    # Every stage the schedule actually ran (has samples), regardless of its
    # name -- this used to only recognize the default schedule's own
    # "stageN"/"warmup" ids and silently ignored everything else (including
    # "soak", and any ad hoc stage like a one-off loopcount run), so a
    # failing stage with a different name reported "held the ceiling" while
    # its own row said FAIL right above.
    ran_rows = [r for r in rows if r["sample_count"] > 0]
    failing = [r for r in ran_rows if not r["passed"]]
    if not ran_rows:
        return "No stage had any samples -- nothing to verdict on."
    if not failing:
        return f"Held through all {len(ran_rows)} stage(s) run: every one met its latency SLO with zero errors."
    first_fail = failing[0]
    return (
        f"Broke at **{first_fail['stage']}** ({first_fail['users_max']} concurrent users): "
        f"client P95 {fmt_ms(first_fail['p95'])} vs SLO {first_fail['slo_ms']} ms, "
        f"error rate {fmt_pct(first_fail['error_rate'])}."
    )


def render_goals_markdown(goals: dict | None) -> list[str]:
    """The goals verdict, first thing in the report. Without goals: how to set them."""
    if goals and goals.get("error"):
        return [f"## Goals: not checked\n", f"LOADTEST_GOALS could not be read: {goals['error']}. "
                "Correct it in config/.env and run `loadtest report` to check the goals of this run.\n"]
    if not goals or not goals.get("rows"):
        return ["*No result goals set. Set LOADTEST_GOALS in config/.env, e.g. `LOADTEST_GOALS=p95<=5s, errors<=1%`, "
                "to get a PASS or FAIL verdict here.*\n"]
    lines = [f"## Goals: {'PASS' if goals['passed'] else 'FAIL'}\n",
             f"Stage {goals['stage']}, all samples. Source: {goals['source']}.\n",
             "| Goal | Observed | Status | Queries meeting the goal on their own |",
             "|---|---|---|---|"]
    for r in goals["rows"]:
        pq = r.get("per_query")
        share = f"{pq['meeting']} of {pq['queries']}" if pq else "n/a"
        lines.append(f"| {r['goal']} | {r['observed_text']} | {'PASS' if r['met'] else 'FAIL'} | {share} |")
    slow = [(r["goal"], q) for r in goals["rows"] for q in ((r.get("per_query") or {}).get("slowest") or [])]
    if slow:
        lines.append("\nSlowest queries that miss a latency goal:\n")
        lines.extend(f"- {goal}: {q['query']} at {q['value_ms'] / 1000:.2f}s" for goal, q in slow)
    for t in goals.get("by_target") or []:
        if t is goals["by_target"][0]:
            lines.append("\n| Catalog | Model | Verdict | Goals |\n|---|---|---|---|")
        detail = ", ".join(f"{r['goal']}: {r['observed_text']}" for r in t["rows"])
        lines.append(f"| {t['catalog']} | {t['model']} | {'PASS' if t['passed'] else 'FAIL'} | {detail} |")
    lines.append("")
    return lines


def render_markdown(rows: list[dict], meta: dict, join_mode: str) -> str:
    lines = []
    lines.append("# AtScale XMLA Concurrency Test Report\n")
    lines.extend(render_goals_markdown(meta.get("goals")))
    lines.append("## Overview\n")
    lines.append(f"- **AtScale endpoint:** {meta['xmla_endpoint']}")
    if meta.get("sql_endpoint"):
        lines.append(f"- **AtScale SQL endpoint:** {meta['sql_endpoint']}")
    lines.append(f"- **API base:** {meta['api_base']}")
    if meta.get("targets"):
        lines.append(f"- **Targets:** {len([t for t in meta['targets'] if t['model']])} catalog/model pairs (see Per-target breakdown)")
    else:
        lines.append(f"- **Catalog / model:** {meta.get('model', 'n/a')}")
    lines.append(f"- **Run window:** {meta['start']} -> {meta['end']}")
    if meta.get("query_set"):
        window = meta.get("export_window") or {}
        lines.append(f"- **Query set:** {meta['query_set']}" + (f" (queries exported from {window.get('start', '?')} to {window.get('end', '?')})" if window else ""))
    join_note = (
        "exact `queryId` join (results.jtl's atscale_query_id column)"
        if join_mode == "queryId"
        else "timestamp-bucketed by stage window (fallback -- no atscale_query_id column found in results.jtl)"
    )
    lines.append(f"- **Client/server correlation:** {join_note}")
    lines.append("")
    lines.append("| Stage | Users | Throughput (achieved / target QPM) | P50 | P95 | P99 | Error rate | SLO | Pass/Fail |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        lines.append(
            f"| {r['stage']} | {r['users_max']} | {r['achieved_qpm']:.1f} / {r['target_qpm_min']}-{r['target_qpm_max']} "
            f"| {fmt_ms(r['p50'])} | {fmt_ms(r['p95'])} | {fmt_ms(r['p99'])} | {fmt_pct(r['error_rate'])} "
            f"| {r['slo_ms']} ms ({'cache' if r['cache_dominant'] else 'pass-through'}) "
            f"| {'PASS' if r['passed'] else 'FAIL'} |"
        )
    lines.append("")
    lines.append(f"**Verdict:** {overall_verdict(rows)}\n")

    if meta.get("targets"):
        lines.append("## Per-target breakdown\n")
        lines.append("| Catalog | Model | Samples | Error rate | P50 | P95 | Successful throughput | Cache hit rate |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for t in meta["targets"]:
            qps = "n/a" if t["throughput_success"] is None else f"{t['throughput_success']:.2f} q/s"
            lines.append(
                f"| {t['catalog']} | {t['model']} | {t['samples']} | {fmt_pct(t['error_rate'])} "
                f"| {fmt_ms(t['p50'])} | {fmt_ms(t['p95'])} | {qps} | {fmt_pct(t['cache_hit_rate'])} |"
            )
        lines.append("\n*Throughput is each target's successful queries over the whole run's span, so the rows add up to the total. "
                     "Cache hit rate counts only samples matched to AtScale diagnostics.*\n")

    lines.append("## Duration breakdown\n")
    lines.append("| Stage | Inbound (avg/P95) | Planning (avg/P95) | Outbound (avg/P95) | Result Proc (avg/P95) | Total avg/P95 (AtScale) | Warehouse/cache wait (avg/P95) | Cache hit rate |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in rows:
        p = r["phases"]
        lines.append(
            f"| {r['stage']} "
            f"| {fmt_ms(p['Inbound Query']['avg'])} / {fmt_ms(p['Inbound Query']['p95'])} "
            f"| {fmt_ms(p['Planning']['avg'])} / {fmt_ms(p['Planning']['p95'])} "
            f"| {fmt_ms(p['Outbound']['avg'])} / {fmt_ms(p['Outbound']['p95'])} "
            f"| {fmt_ms(p['Result Processing']['avg'])} / {fmt_ms(p['Result Processing']['p95'])} "
            f"| {fmt_ms(r['atscale_total_avg'])} / {fmt_ms(r['atscale_total_p95'])} "
            f"| {fmt_ms(r['warehouse_wait_avg'])} / {fmt_ms(r['warehouse_wait_p95'])} "
            f"| {fmt_pct(r['cache_hit_rate'])} |"
        )
    lines.append("")
    lines.append("### Client vs. AtScale-reported latency gap (network/gateway overhead)\n")
    lines.append("| Stage | Client P95 (JMeter) | AtScale P95 (duration) | Gap |")
    lines.append("|---|---|---|---|")
    for r in rows:
        if r["p95"] is not None and r["atscale_total_p95"] is not None:
            gap = r["p95"] - r["atscale_total_p95"]
            lines.append(f"| {r['stage']} | {fmt_ms(r['p95'])} | {fmt_ms(r['atscale_total_p95'])} | {gap:+,.0f} ms |")
        else:
            lines.append(f"| {r['stage']} | {fmt_ms(r['p95'])} | {fmt_ms(r['atscale_total_p95'])} | n/a |")
    lines.append("\n*The gap is time spent outside AtScale entirely: network, load balancer/gateway, and JMeter's own overhead. It is not attributable to the engine or the warehouse.*\n")

    lines.append("### Which phase grows fastest under concurrency\n")
    lines.append(growth_analysis(rows) + "\n")

    lines.append(
        "*\"Warehouse/cache wait\" (from the Query Monitor Data endpoint's "
        "`subqueriesFirstWaitDuration`) is AtScale's own measurement of queueing "
        "time before a subquery started executing -- a real contention signal, "
        "including for cache hits under concurrency (a cache hit still queues if "
        "the cache layer itself is contended). It's a per-query wait time as "
        "AtScale observed it, not the warehouse's own internal queue depth or "
        "autoscaling state -- the warehouse's native console/metrics are still "
        "worth checking manually alongside this report for that.*\n"
    )
    return "\n".join(lines)


def render_html(markdown_body: str, meta: dict) -> str:
    # Minimal, dependency-free: reuse the markdown tables as preformatted-ish HTML
    # by converting the handful of constructs this report actually emits.
    import re

    html_lines = ["<!doctype html>", "<html><head><meta charset='utf-8'>",
                  "<title>AtScale XMLA Concurrency Test Report</title>",
                  "<style>body{font-family:-apple-system,Segoe UI,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;line-height:1.5}"
                  "table{border-collapse:collapse;width:100%;margin:1rem 0}"
                  "th,td{border:1px solid #ccc;padding:6px 10px;text-align:left;font-size:0.9rem}"
                  "th{background:#f4f4f4}code{background:#f0f0f0;padding:1px 4px;border-radius:3px}</style>",
                  "</head><body>"]

    in_table = False
    table_row_idx = 0
    for line in markdown_body.splitlines():
        is_table_row = line.startswith("|")
        if is_table_row and not in_table:
            html_lines.append("<table>")
            in_table = True
            table_row_idx = 0
        elif not is_table_row and in_table:
            html_lines.append("</table>")
            in_table = False

        if is_table_row:
            cells = [c.strip() for c in line.strip("|").split("|")]
            if set("".join(cells)) <= set("-: "):
                continue  # markdown table separator row (the |---|---| line)
            tag = "th" if table_row_idx == 0 else "td"
            html_lines.append("<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in cells) + "</tr>")
            table_row_idx += 1
        elif line.startswith("# "):
            html_lines.append(f"<h1>{line[2:]}</h1>")
        elif line.startswith("## "):
            html_lines.append(f"<h2>{line[3:]}</h2>")
        elif line.startswith("### "):
            html_lines.append(f"<h3>{line[4:]}</h3>")
        elif line.startswith("- "):
            html_lines.append(f"<p>&bull; {line[2:]}</p>")
        elif line.strip():
            html_lines.append(f"<p>{line}</p>")

    if in_table:
        html_lines.append("</table>")

    html_lines.append("</body></html>")
    return "\n".join(html_lines)


# --- AtScale-only dashboard (results/atscale-dashboard.html) --------------
# Every number on this page comes from query-diagnostics.jsonl (AtScale's
# own query log) -- no results.jtl/JMeter client timing anywhere on it. That
# split exists on purpose: results/summary-report.html already calls out the
# client-vs-AtScale gap explicitly, and this page is the "just the server
# side, as a real chart" view of the same underlying phase data.
#
# Colors follow a fixed categorical order (never cycled) so phase identity
# stays consistent across every chart on the page: Inbound Query = slot 1,
# Planning = slot 2, Outbound = slot 3, Result Processing = slot 4.
PHASE_ORDER = ["Inbound Query", "Planning", "Outbound", "Result Processing"]
PHASE_CSS_CLASS = {
    "Inbound Query": "phase-1",
    "Planning": "phase-2",
    "Outbound": "phase-3",
    "Result Processing": "phase-4",
}

DASHBOARD_STYLE = """
:root {
  color-scheme: light;
  --surface-1:      #fcfcfb;
  --page-plane:     #f9f9f7;
  --text-primary:   #0b0b0b;
  --text-secondary: #52514e;
  --text-muted:     #898781;
  --gridline:       #e1e0d9;
  --baseline:       #c3c2b7;
  --border:         rgba(11,11,11,0.10);
  --phase-1: #2a78d6; --phase-2: #eb6834; --phase-3: #1baf7a; --phase-4: #eda100;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --surface-1:      #1a1a19;
    --page-plane:     #0d0d0d;
    --text-primary:   #ffffff;
    --text-secondary: #c3c2b7;
    --text-muted:     #898781;
    --gridline:       #2c2c2a;
    --baseline:       #383835;
    --border:         rgba(255,255,255,0.10);
    --phase-1: #3987e5; --phase-2: #d95926; --phase-3: #199e70; --phase-4: #c98500;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page-plane); font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: var(--text-primary); }
.viz-root { max-width: 900px; margin: 0 auto; padding: 2rem 1rem 4rem; }
h1 { font-size: 1.4rem; margin: 0 0 0.25rem; }
.meta { color: var(--text-secondary); font-size: 0.85rem; margin-bottom: 1.75rem; line-height: 1.5; }
.meta code { background: var(--gridline); padding: 1px 5px; border-radius: 3px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 2rem; }
.tile { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.tile .value { font-size: 1.6rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.tile .label { font-size: 0.75rem; color: var(--text-secondary); margin-top: 2px; }
section { margin-bottom: 2.5rem; }
h2 { font-size: 1.05rem; margin: 0 0 0.25rem; }
.subtitle { color: var(--text-secondary); font-size: 0.82rem; margin-bottom: 0.75rem; }
.chart-card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 16px 8px 8px; }
svg text { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
.axis-label { fill: var(--text-muted); font-size: 11px; }
.grid-line { stroke: var(--gridline); stroke-width: 1; }
.baseline { stroke: var(--baseline); stroke-width: 1; }
.bar-total-label { fill: var(--text-primary); font-size: 11px; font-weight: 600; text-anchor: middle; }
.no-data-label { fill: var(--text-muted); font-size: 11px; text-anchor: middle; font-style: italic; }
.phase-1 { fill: var(--phase-1); stroke: var(--phase-1); background: var(--phase-1); }
.phase-2 { fill: var(--phase-2); stroke: var(--phase-2); background: var(--phase-2); }
.phase-3 { fill: var(--phase-3); stroke: var(--phase-3); background: var(--phase-3); }
.phase-4 { fill: var(--phase-4); stroke: var(--phase-4); background: var(--phase-4); }
.trend-line { fill: none; stroke-width: 2; }
.trend-marker { stroke: var(--surface-1); stroke-width: 1.5; }
.trend-label { font-size: 11px; font-weight: 600; fill: var(--text-secondary); }
.legend { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 10px; font-size: 0.8rem; color: var(--text-secondary); }
.legend-item { display: flex; align-items: center; gap: 6px; }
.legend-swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }
details { margin-top: 10px; }
summary { cursor: pointer; font-size: 0.8rem; color: var(--text-secondary); }
table.data-table { border-collapse: collapse; width: 100%; margin-top: 8px; font-size: 0.82rem; }
table.data-table th, table.data-table td { border: 1px solid var(--gridline); padding: 5px 8px; text-align: right; font-variant-numeric: tabular-nums; }
table.data-table th:first-child, table.data-table td:first-child { text-align: left; font-variant-numeric: normal; }
table.data-table th { background: var(--page-plane); color: var(--text-secondary); font-weight: 600; }
"""


def _legend_html() -> str:
    items = "".join(
        f'<span class="legend-item"><span class="legend-swatch {PHASE_CSS_CLASS[p]}"></span>{p}</span>'
        for p in PHASE_ORDER
    )
    return f'<div class="legend">{items}</div>'


def _stacked_bar_chart(rows: list[dict]) -> str:
    W, H = 820, 380
    margin_left, margin_right, margin_top, margin_bottom = 56, 16, 30, 40
    plot_w = W - margin_left - margin_right
    plot_h = H - margin_top - margin_bottom
    baseline_y = margin_top + plot_h

    n = len(rows)
    bar_gap = 20
    bar_w = min(70, (plot_w - bar_gap * (n - 1)) / n if n > 1 else plot_w)
    total_bars_w = n * bar_w + (n - 1) * bar_gap
    start_x = margin_left + (plot_w - total_bars_w) / 2

    totals = [sum((r["phases"][p]["avg"] or 0) for p in PHASE_ORDER) for r in rows if r["diag_count"] > 0]
    max_total = max(totals) * 1.2 if totals else 1.0

    def y_for(v: float) -> float:
        return baseline_y - (v / max_total) * plot_h

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Average duration per phase, by stage">']

    # gridlines + y-axis labels (4 bands)
    for i in range(5):
        val = max_total * i / 4
        y = y_for(val)
        svg.append(f'<line x1="{margin_left}" y1="{y:.1f}" x2="{W - margin_right}" y2="{y:.1f}" class="grid-line"/>')
        svg.append(f'<text x="{margin_left - 8}" y="{y:.1f}" class="axis-label" text-anchor="end" dominant-baseline="middle">{val:,.0f}</text>')
    svg.append(f'<line x1="{margin_left}" y1="{baseline_y:.1f}" x2="{W - margin_right}" y2="{baseline_y:.1f}" class="baseline"/>')

    for i, r in enumerate(rows):
        bx = start_x + i * (bar_w + bar_gap)
        cx = bx + bar_w / 2
        svg.append(f'<text x="{cx:.1f}" y="{baseline_y + 18:.1f}" class="axis-label" text-anchor="middle">{r["stage"]}</text>')

        if r["diag_count"] == 0:
            ph = 40
            svg.append(
                f'<rect x="{bx:.1f}" y="{baseline_y - ph:.1f}" width="{bar_w:.1f}" height="{ph}" '
                f'fill="none" stroke="var(--baseline)" stroke-width="1" stroke-dasharray="3,3" rx="3"/>'
            )
            svg.append(f'<text x="{cx:.1f}" y="{baseline_y - ph / 2:.1f}" class="no-data-label" dominant-baseline="middle">no data</text>')
            continue

        cumulative = 0.0
        for phase in PHASE_ORDER:
            val = r["phases"][phase]["avg"] or 0
            if val <= 0:
                continue
            seg_h = (val / max_total) * plot_h
            y_top = baseline_y - cumulative - seg_h
            gap = 1 if seg_h > 4 else 0
            svg.append(
                f'<rect x="{bx:.1f}" y="{y_top + gap:.1f}" width="{bar_w:.1f}" height="{max(seg_h - 2 * gap, 0.5):.1f}" '
                f'class="{PHASE_CSS_CLASS[phase]}" rx="1"><title>{phase} -- {r["stage"]}: {val:,.0f} ms avg</title></rect>'
            )
            cumulative += seg_h

        total = sum((r["phases"][p]["avg"] or 0) for p in PHASE_ORDER)
        svg.append(f'<text x="{cx:.1f}" y="{baseline_y - cumulative - 8:.1f}" class="bar-total-label">{total:,.0f} ms</text>')

    svg.append(f'<text x="{margin_left - 44}" y="{margin_top - 10}" class="axis-label">ms (avg)</text>')
    svg.append("</svg>")
    return "".join(svg)


def _phase_trend_chart(rows: list[dict]) -> str | None:
    plotted = [r for r in rows if r["diag_count"] > 0]
    if len(plotted) < 2:
        return None

    W, H = 820, 380
    margin_left, margin_right, margin_top, margin_bottom = 56, 130, 24, 40
    plot_w = W - margin_left - margin_right
    plot_h = H - margin_top - margin_bottom

    all_vals = [r["phases"][p]["avg"] for r in plotted for p in PHASE_ORDER if (r["phases"][p]["avg"] or 0) > 0]
    floor = 1.0
    log_max = max((math.log10(max(v, floor)) for v in all_vals), default=1.0) + 0.15

    def x_for(i: int) -> float:
        return margin_left + (i / (len(plotted) - 1)) * plot_w if len(plotted) > 1 else margin_left

    def y_for(v: float) -> float:
        lv = math.log10(max(v, floor))
        return margin_top + plot_h - (lv / log_max) * plot_h if log_max else margin_top + plot_h

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Average phase duration trend across stages (log scale)">']

    # log-scale gridlines at nice powers of ten within range
    tick = 1
    while True:
        if tick > 10 ** log_max * 2:
            break
        y = y_for(tick)
        if margin_top - 5 <= y <= margin_top + plot_h + 5:
            svg.append(f'<line x1="{margin_left}" y1="{y:.1f}" x2="{W - margin_right}" y2="{y:.1f}" class="grid-line"/>')
            label = f"{tick:,} ms" if tick < 1000 else f"{tick // 1000:,}k ms"
            svg.append(f'<text x="{margin_left - 8}" y="{y:.1f}" class="axis-label" text-anchor="end" dominant-baseline="middle">{label}</text>')
        tick *= 10
    svg.append(f'<line x1="{margin_left}" y1="{margin_top + plot_h:.1f}" x2="{W - margin_right}" y2="{margin_top + plot_h:.1f}" class="baseline"/>')

    for i, r in enumerate(plotted):
        svg.append(f'<text x="{x_for(i):.1f}" y="{margin_top + plot_h + 18:.1f}" class="axis-label" text-anchor="middle">{r["stage"]}</text>')

    label_ys = []
    for phase in PHASE_ORDER:
        pts = [(x_for(i), y_for(r["phases"][phase]["avg"] or 0)) for i, r in enumerate(plotted)]
        path = " ".join(f'{"M" if i == 0 else "L"}{x:.1f},{y:.1f}' for i, (x, y) in enumerate(pts))
        cls = PHASE_CSS_CLASS[phase]
        svg.append(f'<path d="{path}" class="trend-line {cls}"/>')
        for i, (x, y) in enumerate(pts):
            val = plotted[i]["phases"][phase]["avg"] or 0
            svg.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" class="trend-marker {cls}"><title>{phase} -- {plotted[i]["stage"]}: {val:,.0f} ms avg</title></circle>')
        label_ys.append([pts[-1][1], phase, pts[-1][0]])

    # simple collision avoidance for end-of-line direct labels: nudge apart if within 14px
    label_ys.sort(key=lambda e: e[0])
    for i in range(1, len(label_ys)):
        if label_ys[i][0] - label_ys[i - 1][0] < 14:
            label_ys[i][0] = label_ys[i - 1][0] + 14
    for y, phase, x in label_ys:
        cls = PHASE_CSS_CLASS[phase]
        svg.append(f'<text x="{x + 10:.1f}" y="{y:.1f}" class="trend-label" dominant-baseline="middle">{phase}</text>')

    svg.append("</svg>")
    return "".join(svg)


def _data_table_html(rows: list[dict]) -> str:
    head = (
        "<tr><th>Stage</th>" + "".join(f"<th>{p} avg / P95</th>" for p in PHASE_ORDER)
        + "<th>Total avg / P95</th><th>Warehouse/cache wait avg / P95</th><th>Cache hit rate</th></tr>"
    )
    body_rows = []
    for r in rows:
        cells = "".join(f"<td>{fmt_ms(r['phases'][p]['avg'])} / {fmt_ms(r['phases'][p]['p95'])}</td>" for p in PHASE_ORDER)
        body_rows.append(
            f"<tr><td>{r['stage']}</td>{cells}"
            f"<td>{fmt_ms(r['atscale_total_avg'])} / {fmt_ms(r['atscale_total_p95'])}</td>"
            f"<td>{fmt_ms(r['warehouse_wait_avg'])} / {fmt_ms(r['warehouse_wait_p95'])}</td>"
            f"<td>{fmt_pct(r['cache_hit_rate'])}</td></tr>"
        )
    return f'<table class="data-table">{head}{"".join(body_rows)}</table>'


def render_dashboard_html(rows: list[dict], meta: dict, diagnostics: list[dict]) -> str:
    total_queries = len(diagnostics)
    errors = sum(1 for d in diagnostics if d.get("status") == "failed")
    error_rate = (errors / total_queries) if total_queries else None
    cache_hits = sum(1 for d in diagnostics if cache_hit(d))
    cache_rate = (cache_hits / total_queries) if total_queries else None
    all_totals = [d.get("duration", 0) for d in diagnostics if d.get("duration") is not None]
    p95_total = percentile(all_totals, 95) if all_totals else None
    all_waits = [d.get("warehouse_wait_ms") for d in diagnostics if d.get("warehouse_wait_ms") is not None]
    p95_wait = percentile(all_waits, 95) if all_waits else None

    tiles = [
        ("Queries analyzed", f"{total_queries:,}"),
        ("Error rate", fmt_pct(error_rate)),
        ("Cache hit rate", fmt_pct(cache_rate)),
        ("P95 total duration", fmt_ms(p95_total)),
        ("P95 warehouse/cache wait", fmt_ms(p95_wait)),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="value">{v}</div><div class="label">{l}</div></div>' for l, v in tiles)

    bar_chart = _stacked_bar_chart(rows)
    trend_chart = _phase_trend_chart(rows)
    trend_section = (
        f'<section><h2>Phase duration trend across stages</h2>'
        f'<div class="subtitle">Average duration per phase as concurrency ramps, log scale (orders of magnitude apart otherwise). '
        f'Outbound growing while Planning stays flat points at the warehouse; Planning growing instead points at the AtScale engine tier.</div>'
        f'<div class="chart-card">{trend_chart}{_legend_html()}'
        f'<details><summary>Table view</summary>{_data_table_html(rows)}</details></div></section>'
        if trend_chart
        else ""
    )

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>AtScale Query Diagnostics Dashboard</title>
<style>{DASHBOARD_STYLE}</style></head>
<body><div class="viz-root">
<h1>AtScale Query Diagnostics Dashboard</h1>
<div class="meta">
Sourced entirely from AtScale's own query log (<code>GET /v1/query</code>) -- no JMeter client timing anywhere on this page.
See <code>summary-report.html</code> for the client-vs-AtScale latency gap.<br>
Catalog / model: {html.escape(meta.get('model', 'n/a'))} &middot; Run window: {meta.get('start', 'n/a')} &rarr; {meta.get('end', 'n/a')}
</div>
<div class="tiles">{tiles_html}</div>
<section>
<h2>Duration per phase, by stage</h2>
<div class="subtitle">Average duration (ms) for each of Inbound Query / Planning / Outbound / Result Processing, stacked to the average total per stage.</div>
<div class="chart-card">{bar_chart}{_legend_html()}
<details><summary>Table view</summary>{_data_table_html(rows)}</details>
</div>
</section>
{trend_section}
</div></body></html>
"""


# --- Executive summary (results/executive-summary.html) ------------------
# Styled to match a reference report format the team already reviews
# (banner PASS/FAIL, tiles, SLA table, percentile curve, model coverage,
# failures, interpretation notes). Unlike that reference tool, this harness
# is a plain JMeter ThreadGroup hitting XMLA directly -- there's no client
# circuit breaker, no bounded producer/dispatch queue, and no separate
# journal/HMAC-signed audit trail, so the "Interpretation and audit" section
# below describes THIS pipeline's actual mechanics rather than copying that
# tool's wording. All numbers come from results.jtl (client) and
# query-diagnostics.jsonl (AtScale), same as the rest of this script.
EXEC_SUMMARY_STYLE = """
:root {
  color-scheme: light;
  --surface-1: #fcfcfb; --page-plane: #f9f9f7; --text-primary: #0b0b0b;
  --text-secondary: #52514e; --text-muted: #898781; --gridline: #e1e0d9;
  --baseline: #c3c2b7; --border: rgba(11,11,11,0.10);
  --pass-bg: #e5f3ea; --pass-text: #1a7a41; --fail-bg: #fbe9e9; --fail-text: #b3261e;
  --info-bg: #fdf3d9; --info-text: #8a6400; --accent: #1d3f6e;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --surface-1: #1a1a19; --page-plane: #0d0d0d; --text-primary: #ffffff;
    --text-secondary: #c3c2b7; --text-muted: #898781; --gridline: #2c2c2a;
    --baseline: #383835; --border: rgba(255,255,255,0.10);
    --pass-bg: #16321f; --pass-text: #6fcf91; --fail-bg: #3a1414; --fail-text: #f28b82;
    --info-bg: #3a2f0d; --info-text: #f0c419; --accent: #7fa8de;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page-plane); font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: var(--text-primary); }
.viz-root { max-width: 900px; margin: 0 auto; padding: 2rem 1rem 4rem; }
h1 { font-size: 1.6rem; margin: 0 0 0.5rem; color: var(--accent); }
h2 { font-size: 1.1rem; margin: 2rem 0 0.5rem; }
.meta { color: var(--text-secondary); font-size: 0.88rem; margin-bottom: 1rem; line-height: 1.5; }
.banner { border: 2px solid var(--text-primary); border-radius: 6px; padding: 14px 20px; font-size: 1.3rem; font-weight: 700; margin: 1rem 0 1.25rem; }
.banner.PASS { border-color: var(--pass-text); color: var(--pass-text); }
.banner.FAIL { border-color: var(--fail-text); color: var(--fail-text); }
.caveat { color: var(--text-secondary); font-size: 0.85rem; margin-bottom: 1.5rem; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin-bottom: 1.5rem; }
.tile { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
.tile .label { font-size: 0.78rem; color: var(--text-secondary); }
.tile .value { font-size: 1.5rem; font-weight: 700; font-variant-numeric: tabular-nums; margin: 2px 0; }
.tile .sub { font-size: 0.76rem; color: var(--text-muted); }
p.stat-line { color: var(--text-secondary); font-size: 0.88rem; }
table.sla { border-collapse: collapse; width: 100%; margin: 0.75rem 0 1.5rem; font-size: 0.88rem; }
table.sla th, table.sla td { border: 1px solid var(--gridline); padding: 8px 10px; text-align: left; }
table.sla th { background: var(--surface-1); color: var(--text-secondary); }
table.sla td.status { font-weight: 700; }
table.sla tr.MET td.status { background: var(--pass-bg); color: var(--pass-text); }
table.sla tr.NOTMET td.status { background: var(--fail-bg); color: var(--fail-text); }
table.sla tr.INFO td.status { background: var(--info-bg); color: var(--info-text); }
table.model { border-collapse: collapse; width: 100%; margin: 0.5rem 0 1rem; font-size: 0.88rem; }
table.model th, table.model td { border: 1px solid var(--gridline); padding: 6px 10px; text-align: left; }
table.model th { background: var(--surface-1); color: var(--text-secondary); }
.chart-card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 10px; padding: 16px 8px 8px; }
svg text { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
.axis-label { fill: var(--text-muted); font-size: 11px; }
.grid-line { stroke: var(--gridline); stroke-width: 1; }
.baseline { stroke: var(--baseline); stroke-width: 1; }
.curve { fill: none; stroke: var(--accent); stroke-width: 2; }
ul.failures, ul.audit { font-size: 0.88rem; color: var(--text-secondary); padding-left: 1.2rem; }
ul.audit li { margin-bottom: 0.5rem; }
"""


def _sla_status_class(status: str) -> str:
    return {"MET": "MET", "NOT MET": "NOTMET"}.get(status, "INFO")


def _percentile_curve_svg(elapsed: list[float]) -> str:
    if not elapsed:
        return "<p>No samples to plot.</p>"
    s = sorted(elapsed)
    n = len(s)
    W, H = 820, 320
    margin_left, margin_right, margin_top, margin_bottom = 70, 16, 30, 40
    plot_w = W - margin_left - margin_right
    plot_h = H - margin_top - margin_bottom
    top = max(s) * 1.05 if max(s) > 0 else 1.0

    def x_for(i: int) -> float:
        return margin_left + (i / (n - 1)) * plot_w if n > 1 else margin_left

    def y_for(v: float) -> float:
        return margin_top + plot_h - (v / top) * plot_h

    svg = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Response time percentile curve">']
    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        val = top * frac
        y = y_for(val)
        svg.append(f'<line x1="{margin_left}" y1="{y:.1f}" x2="{W - margin_right}" y2="{y:.1f}" class="grid-line"/>')
        svg.append(f'<text x="{margin_left - 8}" y="{y:.1f}" class="axis-label" text-anchor="end" dominant-baseline="middle">{val:,.0f} ms</text>')
    svg.append(f'<line x1="{margin_left}" y1="{margin_top + plot_h:.1f}" x2="{W - margin_right}" y2="{margin_top + plot_h:.1f}" class="baseline"/>')
    for frac in (0, 0.5, 1.0):
        svg.append(f'<text x="{margin_left + frac * plot_w:.1f}" y="{margin_top + plot_h + 18:.1f}" class="axis-label" text-anchor="middle">{frac * 100:.0f}</text>')
    svg.append(f'<text x="{margin_left + plot_w / 2:.1f}" y="{H - 6}" class="axis-label" text-anchor="middle">Percentile</text>')

    points = [(x_for(i), y_for(v)) for i, v in enumerate(s)]
    path = " ".join(f'{"M" if i == 0 else "L"}{x:.1f},{y:.1f}' for i, (x, y) in enumerate(points))
    svg.append(f'<path d="{path}" class="curve"/>')
    svg.append(f'<text x="{margin_left}" y="{margin_top - 10}" class="axis-label">{top:,.2f} ms (top of scale)</text>')
    svg.append("</svg>")
    return "".join(svg)


def build_executive_summary(samples: list[dict], diagnostics: list[dict], meta: dict, *, sla_success_rate: float, sla_p95_ms: float, sla_p99_ms: float, sla_min_qps: float, sla_min_coverage: float) -> dict:
    total = len(samples)
    successes = [s for s in samples if s["success"]]
    n_success = len(successes)
    success_rate = (n_success / total) if total else 0.0
    elapsed_all = [s["elapsed"] for s in samples]
    elapsed_success = [s["elapsed"] for s in successes]
    p95_all = percentile(elapsed_all, 95)
    p99_all = percentile(elapsed_all, 99)
    p95_success = percentile(elapsed_success, 95) if elapsed_success else None

    if samples:
        # first request sent -> last response received (not last request
        # sent), so throughput is over the time requests were actually
        # completing, including the think-time gaps in between.
        first_start = min(s["timestamp_ms"] for s in samples)
        last_end = max(s["timestamp_ms"] + s["elapsed"] for s in samples)
        span_s = (last_end - first_start) / 1000.0
    else:
        span_s = 0.0
    throughput_all = (total / span_s) if span_s > 0 else 0.0
    throughput_success = (n_success / span_s) if span_s > 0 else 0.0

    peak_threads = max((s["all_threads"] for s in samples), default=0)
    peak_concurrency = peak_in_flight(samples)
    # Little's law: mean requests in flight = total busy time / wall time
    mean_in_flight = (sum(elapsed_all) / 1000.0 / span_s) if span_s > 0 else 0.0

    by_id = {d["queryId"]: d for d in diagnostics if d.get("queryId")}
    matched = [by_id[s["query_id"]] for s in samples if s["query_id"] and s["query_id"] in by_id]
    # Only XMLA samples can carry a query id; SQL samples are left out of the coverage.
    n_sql = sum(1 for s in samples if s.get("language") == "SQL")
    n_xmla = total - n_sql
    monitoring_coverage = (len(matched) / n_xmla) if n_xmla else None
    cache_hits = sum(1 for d in matched if cache_hit(d))
    cache_hit_rate = (cache_hits / len(matched)) if matched else None

    failures: dict[str, int] = {}
    for s in samples:
        if not s["success"]:
            if s.get("language") == "SQL":
                key = f"SQL: {(s['response_message'] or 'UNKNOWN')[:120]}"
            else:
                key = f"HTTP_{s['response_code']}" if s["response_code"] else (s["response_message"] or "UNKNOWN")
            failures[key] = failures.get(key, 0) + 1

    sla_rows = [
        ("Sample size", f"{total}", f">= 1", "MET" if total >= 1 else "NOT MET"),
        ("Success rate", f"{success_rate * 100:.2f}%", f">= {sla_success_rate * 100:.2f}%", "MET" if success_rate >= sla_success_rate else "NOT MET"),
        ("P95 latency (all outcomes)", fmt_ms(p95_all), f"<= {sla_p95_ms:,.0f} ms", "MET" if p95_all is not None and p95_all <= sla_p95_ms else "NOT MET"),
        ("P99 latency (all outcomes)", fmt_ms(p99_all), f"<= {sla_p99_ms:,.0f} ms", "MET" if p99_all is not None and p99_all <= sla_p99_ms else "NOT MET"),
        ("Successful throughput", f"{throughput_success:.2f} q/s", f">= {sla_min_qps:.2f} q/s", "MET" if throughput_success >= sla_min_qps else "NOT MET"),
        ("Peak requests in flight", f"{peak_concurrency}", "informational", "INFO"),
        ("Mean requests in flight", f"{mean_in_flight:.1f}", "informational", "INFO"),
        ("Peak active threads (allThreads)", f"{peak_threads}", "informational", "INFO"),
        ("Monitoring coverage (XMLA samples)", fmt_pct(monitoring_coverage), f">= {sla_min_coverage * 100:.2f}%",
         "INFO" if monitoring_coverage is None else ("MET" if monitoring_coverage >= sla_min_coverage else "NOT MET")),
        ("SQL samples (no AtScale query id, not in coverage)", f"{n_sql}", "informational", "INFO"),
        ("Cache-hit ratio (known only)", fmt_pct(cache_hit_rate), "informational", "INFO"),
    ]
    overall_pass = all(status == "MET" for _, _, _, status in sla_rows if status not in ("INFO",))
    goals = meta.get("goals")
    if goals and (goals.get("rows") or goals.get("error")):
        # The customer's own goals decide the verdict; the informational rows stay.
        goal_rows = [(f"Goal {r['metric']}", r["observed_text"], r["goal"], "MET" if r["met"] else "NOT MET") for r in goals["rows"]]
        if goals.get("error"):
            goal_rows = [("Result goals", "not checked", html.escape(goals["error"]), "NOT MET")]
        sla_rows = goal_rows + [row for row in sla_rows if row[3] == "INFO"]
        overall_pass = goals["passed"]

    return {
        "total": total,
        "n_success": n_success,
        "success_rate": success_rate,
        "p95_all": p95_all,
        "p99_all": p99_all,
        "p95_success": p95_success,
        "throughput_all": throughput_all,
        "throughput_success": throughput_success,
        "peak_concurrency": peak_concurrency,
        "mean_in_flight": mean_in_flight,
        "peak_threads": peak_threads,
        "monitoring_coverage": monitoring_coverage,
        "cache_hit_rate": cache_hit_rate,
        "cache_hits": cache_hits,
        "matched_count": len(matched),
        "sql_count": n_sql,
        "xmla_count": n_xmla,
        "failures": failures,
        "sla_rows": sla_rows,
        "overall_pass": overall_pass,
        "elapsed_all": elapsed_all,
        "span_s": span_s,
    }


def _success_pct(target: dict) -> str:
    rate = target.get("error_rate")
    return "n/a" if rate is None else f"{(1 - rate) * 100:.2f}%"


def _set_line_html(meta: dict) -> str:
    if not meta.get("query_set"):
        return ""
    window = meta.get("export_window") or {}
    span = f" (exported {html.escape(str(window.get('start', '?')))} &rarr; {html.escape(str(window.get('end', '?')))})" if window else ""
    return f"<br>Query set: <code>{html.escape(meta['query_set'])}</code>{span}"


def render_executive_summary_html(summary: dict, meta: dict) -> str:
    banner_status = "PASS" if summary["overall_pass"] else "FAIL"
    tiles = [
        ("Success rate", f"{summary['success_rate'] * 100:.2f}%", f"{summary['n_success']} / {summary['total']}"),
        ("P95 / P99 (all outcomes)", fmt_ms(summary["p95_all"]), f"P99 {fmt_ms(summary['p99_all'])}"),
        ("Successful throughput", f"{summary['throughput_success']:.2f} q/s", f"All completions {summary['throughput_all']:.2f} q/s"),
        ("Requests in flight", f"{summary['peak_concurrency']} peak", f"{summary['mean_in_flight']:.1f} mean, {summary['peak_threads']} threads active at peak"),
    ]
    tiles_html = "".join(
        f'<div class="tile"><div class="label">{label}</div><div class="value">{value}</div><div class="sub">{sub}</div></div>'
        for label, value, sub in tiles
    )

    sla_rows_html = "".join(
        f'<tr class="{_sla_status_class(status)}"><td>{metric}</td><td>{observed}</td><td>{requirement}</td><td class="status">{status}</td></tr>'
        for metric, observed, requirement, status in summary["sla_rows"]
    )

    failures_html = (
        "<ul class='failures'>" + "".join(f"<li>{k}: {v}</li>" for k, v in sorted(summary["failures"].items(), key=lambda kv: -kv[1])) + "</ul>"
        if summary["failures"] else "<p>No failures.</p>"
    )

    model = html.escape(meta.get("model", "n/a"))
    if meta.get("targets"):
        target_rows_html = "".join(
            f"<tr><td>{html.escape(t['catalog'])}</td><td>{html.escape(t['model'])}</td><td>{t['samples']}</td>"
            f"<td>{_success_pct(t)}</td><td>{fmt_ms(t['p95'])}</td><td>{fmt_pct(t['cache_hit_rate'])}</td></tr>"
            for t in meta["targets"]
        )
        model_table = ("<table class='model'><tr><th>Catalog</th><th>Model</th><th>Executions</th><th>Success</th><th>P95</th><th>Cache hit rate</th></tr>"
                       f"{target_rows_html}</table>")
    else:
        model_table = (
            "<table class='model'><tr><th>Catalog / model</th><th>Executions</th><th>Success</th><th>P95</th></tr>"
            f"<tr><td>{model}</td><td>{summary['total']}</td><td>{summary['success_rate'] * 100:.2f}%</td><td>{fmt_ms(summary['p95_all'])}</td></tr></table>"
        )

    curve = _percentile_curve_svg(summary["elapsed_all"])

    audit_notes = f"""
<ul class="audit">
<li>Protocol: MDX/DAX statements sent as XMLA SOAP <code>Execute</code> requests against the AtScale endpoint configured in <code>config/.env</code>. There is no separate SQL/REST path in this harness -- every number here is from the XMLA client call itself.</li>
<li>Concurrency model: a plain JMeter <code>ThreadGroup</code> -- each thread is one independent virtual user running its assigned queries sequentially (waiting for each response before sending the next), pausing a think time before each query. Pacing for this run, read back from the plan's thread-group name in results.jtl: <strong>{meta.get('pacing', 'n/a')}</strong>. There is no client-side circuit breaker, bounded dispatch queue, or admission control; a failed request does not suppress a thread's later iterations.</li>
<li>Latency shown is JMeter's <code>elapsed</code> time: full request send through response received, including AtScale-side processing and network/gateway time. It excludes the think time and JMeter's own startup/ramp-up delay before a thread's first request.</li>
<li>"Requests in flight" is computed from each request's own start and end time -- the concurrency the server actually saw. "Active threads" is JMeter's <code>allThreads</code>: how many virtual users were alive; with think time most of them are pausing at any instant, so it is an upper bound on load, not a measure of it, and neither is independent proof of simultaneous execution on the AtScale engine itself.</li>
<li>Cache-hit ratio and monitoring coverage come from joining results.jtl to AtScale's own Query Monitor Data endpoint (query-diagnostics.jsonl) by exact <code>queryId</code>; a sample with no match (endpoint not reachable, or run before fetch-query-diagnostics.py) is excluded from the cache-hit denominator, not counted as a miss.</li>
<li>This report is not signed or checksummed -- the underlying evidence is results.jtl, query-diagnostics.jsonl, and run-window.json under results/, readable and re-derivable directly.</li>
</ul>
"""

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>AtScale load test -- executive summary</title>
<style>{EXEC_SUMMARY_STYLE}</style></head>
<body><div class="viz-root">
<h1>AtScale semantic layer -- load test</h1>
<div class="meta">
Endpoint: <code>{meta.get('xmla_endpoint', 'n/a')}</code>{f" &middot; SQL: <code>{meta['sql_endpoint']}</code>" if meta.get('sql_endpoint') else ""}<br>
Catalog / model: <code>{model}</code> &middot; Run window: {meta.get('start', 'n/a')} &rarr; {meta.get('end', 'n/a')} &middot; Measured span {summary['span_s']:.1f} s<br>
Pacing: {meta.get('pacing', 'n/a')}{_set_line_html(meta)}
</div>
<div class="banner {banner_status}">{banner_status}</div>
<div class="caveat">Decision applies only to the recorded workload, endpoint, pacing and SLA thresholds below. Review workload provenance (which queries, which catalog/model) before using this for approval.</div>
<div class="tiles">{tiles_html}</div>
<p class="stat-line">Successful-only P95: {fmt_ms(summary['p95_success'])} &middot; HTTP attempts: {summary['total']} &middot; Matched to AtScale diagnostics: {summary['matched_count']} / {summary['xmla_count']} XMLA &middot; SQL samples: {summary['sql_count']}</p>

<h2>{"Goals (" + html.escape(meta["goals"]["source"] or "LOADTEST_GOALS could not be read") + ")" if meta.get("goals") else "SLA assessment (default thresholds; set LOADTEST_GOALS for your own)"}</h2>
<table class="sla"><tr><th>Metric</th><th>Observed</th><th>Requirement</th><th>Status</th></tr>{sla_rows_html}</table>

<h2>Response-time percentile curve</h2>
<div class="chart-card">{curve}</div>
<p class="stat-line">All measured requests, including failures; exact nearest-rank percentiles.</p>

<h2>Model coverage</h2>
{model_table}

<h2>Failures</h2>
{failures_html}

<h2>Interpretation and audit</h2>
{audit_notes}
</div></body></html>
"""


def query_set_meta(window: dict) -> dict:
    """Set name (from the plan path in run-window.json) and the window its queries were exported from."""
    plan = Path(str(window.get("plan") or "").replace("\\", "/"))
    if plan.parent.parent.name != "jmeter" or not plan.parent.name:
        return {}
    info_path = EXTRACTED_ROOT / plan.parent.name / "set.json"
    try:
        export_window = json.loads(info_path.read_text()).get("window") or {}
    except (OSError, ValueError):
        export_window = {}
    return {"query_set": plan.parent.name, "export_window": export_window}


def goals_meta(samples: list[dict]) -> dict | None:
    """LOADTEST_GOALS checked per stage that ran; None when no goals are set.
    A goal text that does not parse gives a report without a verdict and says why."""
    stages = sorted({s["stage"] for s in samples if s["stage"]})
    try:
        per_stage = [(stage, *_goals.goals_for_stage(stage)) for stage in stages]
    except ValueError as exc:
        return {"stage": ", ".join(stages), "source": "", "passed": False, "rows": [], "error": str(exc)}
    per_stage = [(stage, goals, source) for stage, goals, source in per_stage if goals]
    if not per_stage:
        return None
    rows: list[dict] = []
    for stage, goals, _source in per_stage:
        stage_rows = _goals.evaluate(goals, [s for s in samples if s["stage"] == stage])["rows"]
        if len(per_stage) > 1:  # a multi-stage plan: name the stage in each row
            for r in stage_rows:
                r["goal"] = f"{stage}: {r['goal']}"
        rows += stage_rows
    by_target = _goals.evaluate_by_target(per_stage[0][1], samples) if len(per_stage) == 1 else []
    return {"stage": ", ".join(s for s, _g, _src in per_stage), "source": " / ".join(sorted({src for _s, _g, src in per_stage})),
            "passed": all(r["met"] for r in rows), "rows": rows, "by_target": by_target}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dominant-threshold", type=float, default=0.5)
    parser.add_argument("--slo-cache-ms", type=int, default=5000, help="P95 SLO for cache-hit-dominant stages")
    parser.add_argument("--slo-passthrough-ms", type=int, default=15000, help="P95 SLO for pass-through-heavy stages")
    parser.add_argument("--stages-csv", type=Path, default=STAGES_CSV, help="Ramp schedule that was actually run (default: scripts/defaults/stages-loadtest-allqueries.csv)")
    parser.add_argument("--sla-success-rate", type=float, default=0.99, help="Executive summary: minimum success rate, e.g. 0.99 for 99%%")
    parser.add_argument("--sla-p95-ms", type=float, default=5000, help="Executive summary: max P95 latency (all outcomes)")
    parser.add_argument("--sla-p99-ms", type=float, default=10000, help="Executive summary: max P99 latency (all outcomes)")
    parser.add_argument("--sla-min-qps", type=float, default=10.0, help="Executive summary: minimum successful throughput")
    parser.add_argument("--sla-min-coverage", type=float, default=0.9, help="Executive summary: minimum fraction of samples matched to AtScale diagnostics")
    parser.add_argument("--results-dir", type=Path, default=None, help="Folder with results.jtl and run-window.json (default: results/); the reports are written there too")
    args = parser.parse_args()

    _env.load_env()
    if args.results_dir is not None:
        set_results_dir(args.results_dir.resolve())
    stages = load_stages(args.stages_csv)
    samples = load_jtl_samples()
    diagnostics = load_diagnostics()
    window = json.loads(RUN_WINDOW_PATH.read_text()) if RUN_WINDOW_PATH.exists() else {}

    # One run is one stage: rows for the other stages of the file would only show as FAIL with no data.
    # A plan of one stage: rows for the file's other stages (other plans) would
    # only show as FAIL with no data. Stages of the plan that ran stay, with
    # or without samples.
    ran = {s["stage"] for s in samples}
    plan_file = Path(str(window.get("plan") or "").replace("\\", "/")).name
    stages = [st for st in stages if st["stage"] in ran or not (st.get("plan_file") or "").strip()
              or st["plan_file"].strip() == plan_file] or stages
    rows, join_mode = build_stage_rows(stages, samples, diagnostics, args.cache_dominant_threshold, args.slo_cache_ms, args.slo_passthrough_ms, window)

    meta = {
        "xmla_endpoint": _env.mask_xmla(window.get("xmla_endpoint", _env.os.environ.get("XMLA_ENDPOINT", ""))),
        "sql_endpoint": (window.get("sql_endpoint") or "").split("?")[0],
        "api_base": _env.os.environ.get("ATSCALE_API_BASE", ""),
        "start": window.get("start", "n/a"),
        "end": window.get("end", "n/a"),
        "pacing": pacing_from_samples(samples),
        "join_mode": join_mode,
    }
    meta.update(query_set_meta(window))
    goals = goals_meta(samples)
    if goals:
        meta["goals"] = goals
    target_rows = build_target_rows(samples, diagnostics)
    if not target_rows:
        meta["target"] = run_target(samples)
        meta["model"] = target_text(meta["target"])
    else:
        meta["model"] = f"{len([t for t in target_rows if t['model']])} catalog/model targets"
        meta["targets"] = target_rows

    md = render_markdown(rows, meta, join_mode)
    (RESULTS_DIR / "summary-report.md").write_text(md)
    (RESULTS_DIR / "summary-report.html").write_text(render_html(md, meta))
    (RESULTS_DIR / "summary.json").write_text(json.dumps({"meta": meta, "stages": rows}, indent=2, default=str))
    (RESULTS_DIR / "atscale-dashboard.html").write_text(render_dashboard_html(rows, meta, diagnostics))

    exec_summary = build_executive_summary(
        samples, diagnostics, meta,
        sla_success_rate=args.sla_success_rate,
        sla_p95_ms=args.sla_p95_ms,
        sla_p99_ms=args.sla_p99_ms,
        sla_min_qps=args.sla_min_qps,
        sla_min_coverage=args.sla_min_coverage,
    )
    (RESULTS_DIR / "executive-summary.html").write_text(render_executive_summary_html(exec_summary, meta))
    (RESULTS_DIR / "executive-summary.json").write_text(json.dumps({"meta": meta, "summary": {k: v for k, v in exec_summary.items() if k != "elapsed_all"}}, indent=2, default=str))

    print(f"Wrote {RESULTS_DIR / 'summary-report.md'}")
    print(f"Wrote {RESULTS_DIR / 'summary-report.html'}")
    print(f"Wrote {RESULTS_DIR / 'atscale-dashboard.html'}")
    print(f"Wrote {RESULTS_DIR / 'executive-summary.html'}")


if __name__ == "__main__":
    main()
