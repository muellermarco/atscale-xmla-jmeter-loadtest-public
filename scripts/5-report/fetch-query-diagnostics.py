#!/usr/bin/env python3
"""Pull AtScale's own per-query phase breakdown for the test run window from
the Query Monitor Data endpoint:
https://documentation.atscale.com/container-api/get-query-monitor-data

    GET {ATSCALE_API_BASE}/v1/query/monitoring
        ?queryStartTimeFrom=<ISO with millis>   (required)
        &queryStartTimeTo=<ISO with millis>     (optional)
        &maxInboundQueries=<int>                (required -- a cap, not a page size)
        &includeQueryText=<bool>                (required)

Confirmed live (2026-09-19) against a known 200-query run window: one bulk
call already returns every record with no pagination field to drive (the doc
gives no `hasNextPage`/cursor -- `maxInboundQueries` is a hard cap on one
response, not a page size) -- so --max-inbound-queries just needs to be set
above the expected count. The response's top-level `queryId` per record was
confirmed to exactly match `atscale_query_id` in results.jtl (100% overlap
on a 200/200 test), so the same exact-id correlation build-report.py relies
on still holds; there is no per-id filter on this endpoint, but none is
needed since the bulk call is already complete and correct (unlike the old
GET /v1/query bulk endpoint, which silently undercounted under the same
combination of filters -- see git history for that finding).

This endpoint's schema is NOT the GET /v1/query shape: durations are
**seconds** (float), not milliseconds; there is no `events[]`/`optimization[]`
-- instead nested `subqueries[]` and separate duration fields. This script
still writes results/query-diagnostics.jsonl in the SAME shape
build-report.py already expects (queryId, status, duration (ms),
optimization[], events[] with Inbound Query/Planning/Outbound/Result
Processing), by mapping:

    receivedTime -> startedPlanning        = Inbound Query  (queryPrePlanningDuration)
    startedPlanning -> finishedPlanning    = Planning       (queryPlanningDuration)
    subqueries' wait+exec+fetch            = Outbound       (subqueriesWallRunningDuration)
    orchestration overhead after that      = Result Processing (subqueriesWallDuration)

The Planning mapping is a direct rename (same concept, same boundary
timestamps). Outbound and Result Processing are inferred from two live
examples (one cache hit, one cache miss) rather than a documented field
mapping -- subqueriesWallRunningDuration is consistently the dominant,
warehouse/cache-facing duration (matches "Outbound" both by definition and
by observed magnitude); subqueriesWallDuration is consistently a small
residual after that (matches "Result Processing" as engine-side
orchestration overhead) -- but both examples seen had exactly one subquery,
so this hasn't been confirmed against a multi-subquery query. Re-verify if
you see a query with subqueries[] longer than 1.

Bonus this endpoint provides that GET /v1/query didn't: `subqueryWaitDuration`
/ `subqueriesFirstWaitDuration` is AtScale's own measurement of queueing time
before a subquery started executing -- i.e. actual warehouse/cache
contention, not just "time spent". Written to each record as
`warehouse_wait_ms`, and reported separately in build-report.py rather than
folded into the four phases above.

Cache/aggregate signal: optimization[] is synthesized as ["CACHE"] if any
subquery has usedLocalCache=true, plus ["AGGS"] if aggregateDefinitionIds is
non-empty -- replacing GET /v1/query's single optimization[] list.

There is no modelId/catalogId filter on this endpoint (unlike GET /v1/query),
so ATSCALE_MODEL_ID/ATSCALE_CATALOG_ID are applied client-side after the
bulk fetch instead.
"""
import argparse
import csv
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env

REPO_ROOT = _env.REPO_ROOT
RESULTS_DIR = REPO_ROOT / "results"
STAGES_CSV = REPO_ROOT / "config" / "stages" / "stages.csv"
RUN_WINDOW_JSON = RESULTS_DIR / "run-window.json"
OUT_PATH = RESULTS_DIR / "query-diagnostics.jsonl"

EVENT_NAMES = ["Inbound Query", "Planning", "Outbound", "Result Processing"]


def _to_millis_iso(ts: str) -> str:
    """'2026-09-18T11:35:56Z' -> '2026-09-18T11:35:56.000Z' (endpoint's documented format)."""
    if "." in ts:
        return ts
    return ts.replace("Z", ".000Z")


def _parse_ts(ts: str) -> datetime:
    # receivedTime/etc come back as e.g. "2026-09-18T11:36:06.629880Z" (microseconds)
    ts = ts.rstrip("Z")
    if "." in ts:
        whole, frac = ts.split(".")
        ts = f"{whole}.{frac[:6].ljust(6, '0')}"
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc)
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def stage_windows(run_start: datetime, stages_csv: Path = STAGES_CSV) -> list[dict]:
    """Absolute [start, end) window per stage, in stages.csv order, back to back.

    Returns [] if stages_csv doesn't exist (e.g. this repo ships per-scale
    files like stages-loadtest-allqueries.csv, not a plain stages.csv, and
    the caller didn't pass --stages-csv) -- stage bucketing is then just
    skipped (every record's "stage" field is left None) rather than crashing
    the whole diagnostics fetch over a cosmetic field.
    """
    if not stages_csv.exists():
        print(f"{stages_csv} not found -- skipping stage bucketing (pass --stages-csv to enable it).", file=sys.stderr)
        return []
    with stages_csv.open() as f:
        stages = sorted(csv.DictReader(f), key=lambda s: int(s["order"]))
    windows = []
    cursor = run_start
    for s in stages:
        duration = timedelta(seconds=int(s["ramp_up_sec"]) + int(s["hold_sec"]))
        windows.append({"stage": s["stage"], "start": cursor, "end": cursor + duration})
        cursor += duration
    return windows


def bucket_stage(ts: datetime, windows: list[dict]) -> str | None:
    if not windows:
        return None
    for w in windows:
        if w["start"] <= ts < w["end"]:
            return w["stage"]
    return None


def known_query_ids_from_jtl(jtl_path: Path) -> set[str]:
    if not jtl_path.exists():
        return set()
    with jtl_path.open() as f:
        reader = csv.DictReader(f)
        if "atscale_query_id" not in (reader.fieldnames or []):
            return set()
        ids = {row["atscale_query_id"].strip() for row in reader}
    return {i for i in ids if i and i != "NOTFOUND"}


# Same label form build-report.py parses: "... - Catalog: <c> - Model: <m>[ - Threads: ..]".
LABEL_TARGET = re.compile(r" - Catalog: (.*?) - Model: (.*?)(?: - Threads: .*)?$")


def targets_in_jtl(jtl_path: Path) -> set[tuple[str, str]]:
    """The (catalog, model) pairs the run's sampler labels name."""
    if not jtl_path.exists():
        return set()
    with jtl_path.open(newline="") as f:
        return {(m.group(1), m.group(2)) for row in csv.DictReader(f)
                if (m := LABEL_TARGET.search(row.get("label") or ""))}


def fetch_monitoring(api_base: str, headers: dict, start: str, end: str | None, max_inbound: int, include_query_text: bool, insecure: bool, timeout: float) -> list[dict]:
    ctx = None
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    params = {
        "queryStartTimeFrom": _to_millis_iso(start),
        "maxInboundQueries": max_inbound,
        "includeQueryText": str(include_query_text).lower(),
    }
    if end:
        params["queryStartTimeTo"] = _to_millis_iso(end)

    url = f"{api_base}/v1/query/monitoring?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        payload = json.loads(resp.read())
    return payload.get("results", [])


def _ms(seconds) -> float | None:
    return None if seconds is None else seconds * 1000.0


def transform(rec: dict) -> dict:
    subqueries = rec.get("subqueries") or []
    cache_hit = any(sq.get("usedLocalCache") for sq in subqueries)
    has_aggs = bool(rec.get("aggregateDefinitionIds"))

    events = [
        {"name": "Inbound Query", "duration": _ms(rec.get("queryPrePlanningDuration"))},
        {"name": "Planning", "duration": _ms(rec.get("queryPlanningDuration"))},
        {"name": "Outbound", "duration": _ms(rec.get("subqueriesWallRunningDuration"))},
        {"name": "Result Processing", "duration": _ms(rec.get("subqueriesWallDuration"))},
    ]

    return {
        "queryId": rec.get("queryId"),
        "status": "successful" if rec.get("succeeded") else "failed",
        "modelId": rec.get("modelId"),
        "modelName": rec.get("modelName"),
        "catalogId": rec.get("catalogId"),
        "catalogName": None,  # not present in this endpoint's schema
        "startTime": rec.get("receivedTime"),
        "duration": _ms(rec.get("queryWallDuration")),
        "warehouse_wait_ms": _ms(rec.get("subqueriesFirstWaitDuration")),
        "queryType": None,  # not present in this endpoint's schema
        "dialect": subqueries[0].get("dialect") if subqueries else None,
        "optimization": (["CACHE"] if cache_hit else []) + (["AGGS"] if has_aggs else []),
        "aggregatesTables": rec.get("aggregateInstanceTableNames") or [],
        "failedMessage": None if rec.get("succeeded") else "query did not succeed (get-query-monitor-data does not include an error message field)",
        "events": events,
        "subquery_count": len(subqueries),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--max-inbound-queries", type=int, default=None, help="Cap for maxInboundQueries (default: 2x known query ids from results.jtl, or 2000 if unknown)")
    parser.add_argument("--timeout", type=float, default=900, help="Seconds to wait for the monitoring endpoint before giving up (default: 900 = 15 minutes)")
    parser.add_argument("--include-query-text", action="store_true", help="Ask the endpoint to include subquery SQL text (larger response, useful for debugging)")
    parser.add_argument("--jtl", type=Path, default=RESULTS_DIR / "results.jtl", help="Where to read atscale_query_id values from, for client-side correlation (default: results/results.jtl)")
    parser.add_argument("--stages-csv", type=Path, default=STAGES_CSV, help="Ramp schedule that was actually run, for the per-record 'stage' field (default: config/stages/stages.csv, which this repo doesn't actually ship -- pass e.g. config/stages/stages-loadtest-allqueries.csv). Omit entirely to just leave 'stage' unset.")
    args = parser.parse_args()

    _env.load_env()
    api_base = _env.require("ATSCALE_API_BASE").rstrip("/")
    headers = _env.auth_header()
    model_id = _env.os.environ.get("ATSCALE_MODEL_ID", "")
    catalog_id = _env.os.environ.get("ATSCALE_CATALOG_ID", "")

    if not RUN_WINDOW_JSON.exists():
        print(f"{RUN_WINDOW_JSON} not found -- run scripts/4-run/mac/run-test.sh first.", file=sys.stderr)
        sys.exit(1)
    window = json.loads(RUN_WINDOW_JSON.read_text())

    known_ids = known_query_ids_from_jtl(args.jtl)
    max_inbound = args.max_inbound_queries or (max(2000, len(known_ids) * 2) if known_ids else 2000)

    print(
        f"Requesting query monitoring data for {window['start']} -> {window.get('end') or 'now'} "
        f"(maxInboundQueries={max_inbound}, timeout {args.timeout:.0f}s)...",
        file=sys.stderr,
        flush=True,
    )
    try:
        raw = fetch_monitoring(api_base, headers, window["start"], window.get("end"), max_inbound, args.include_query_text, args.insecure, args.timeout)
    except (TimeoutError, urllib.error.URLError) as e:
        if not isinstance(getattr(e, "reason", e), TimeoutError):
            raise
        print(f"Monitoring endpoint did not answer within {args.timeout:.0f}s -- raise --timeout, or re-run later with process-results.py.", file=sys.stderr)
        sys.exit(1)
    print(f"{len(raw)} record(s) returned by the monitoring endpoint (maxInboundQueries={max_inbound})", file=sys.stderr)

    if known_ids:
        before = len(raw)
        raw = [r for r in raw if r.get("queryId") in known_ids]
        print(f"Filtered to {len(raw)}/{before} matching a known atscale_query_id from {args.jtl}", file=sys.stderr)
        unmatched = known_ids - {r.get("queryId") for r in raw}
        if unmatched:
            print(f"{len(unmatched)} known query id(s) from {args.jtl} had no matching record (indexing lag? re-run in a few seconds, or raise --max-inbound-queries).", file=sys.stderr)

    # The query-id filter above already keeps exactly this run's queries, of
    # every catalog and model it ran (multi-target sets included). The single
    # ATSCALE_MODEL_ID / ATSCALE_CATALOG_ID filters only narrow a time-window
    # fetch, for runs whose results.jtl carries no query ids, and only when
    # the run had one target: one id pair cannot describe several.
    id_filters = not known_ids
    if id_filters and (model_id or catalog_id) and len(targets_in_jtl(args.jtl)) > 1:
        print("The run had several catalog/model targets: ATSCALE_MODEL_ID / ATSCALE_CATALOG_ID filters not applied.", file=sys.stderr)
        id_filters = False
    if model_id and id_filters:
        raw = [r for r in raw if r.get("modelId") == model_id]
    if catalog_id and id_filters:
        raw = [r for r in raw if r.get("catalogId") == catalog_id]

    windows = stage_windows(_parse_ts(window["start"]), args.stages_csv)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    with OUT_PATH.open("w") as f:
        for rec in raw:
            row = transform(rec)
            start_time = rec.get("receivedTime")
            row["stage"] = bucket_stage(_parse_ts(start_time), windows) if start_time else None
            f.write(json.dumps(row) + "\n")

    print(f"{len(raw)} diagnostic record(s) -> {OUT_PATH}")
    if not raw:
        print(
            "No records returned. Check ATSCALE_MODEL_ID/ATSCALE_CATALOG_ID in config/.env, "
            "and confirm the run window in results/run-window.json actually overlaps when "
            "the test ran.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
