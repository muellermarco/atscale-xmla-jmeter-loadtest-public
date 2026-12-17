#!/usr/bin/env python3
"""Fetch a volume/duration sanity signal from AtScale's Query Data API
(GET /v1/query) -- for comparing this load test's own achieved throughput
against real historical usage. Not a source of replayable queries; see
convert-queries.py and the README's "Input data" section for that.

Scope: ATSCALE_CATALOG_ID / ATSCALE_MODEL_ID from config/.env, as before.
When the query set (--set, default QUERY_SET) spans several catalog/model
targets (its set.json from export-queries.py lists them), the counts cover
all of those targets instead, with a count per target.
"""
import argparse
import json
import ssl
import time
import urllib.parse
import urllib.request

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env
import _paths

REPO_ROOT = _env.REPO_ROOT
RESULTS_DIR = REPO_ROOT / "results"


def set_targets(set_name: str | None) -> list[dict]:
    """Targets of a multi-target query set (set.json), [] otherwise."""
    name = set_name or _env.os.environ.get("QUERY_SET", "")
    if not name:
        return []
    info_path = _paths.query_set(name).extracted / "set.json"
    try:
        targets = json.loads(info_path.read_text()).get("targets") or []
    except (OSError, ValueError):
        return []
    return targets if len(targets) > 1 else []


def target_index(rec: dict, targets: list[dict]) -> int | None:
    """Index of the set.json target a query-log record belongs to: same
    catalog GUID, and same model GUID or model name (case ignored)."""
    model_name = str(rec.get("modelName") or "").casefold()
    for i, t in enumerate(targets):
        if rec.get("catalogId") not in (t.get("catalogIds") or []):
            continue
        if rec.get("modelId") in (t.get("modelIds") or []) or model_name == str(t.get("model") or "").casefold():
            return i
    return None


def baseline(days: int, insecure: bool, set_name: str | None = None) -> None:
    _env.load_env()
    targets = set_targets(set_name)
    api_base = _env.require("ATSCALE_API_BASE").rstrip("/")
    headers = _env.auth_header()

    end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))

    params = {
        "startDate": start,
        "endDate": end,
        "queryType": "User",
        "status": "successful",
        "showCanaries": "false",
        "page": 1,
        "size": 200,
    }
    catalog_id = _env.os.environ.get("ATSCALE_CATALOG_ID")
    model_id = _env.os.environ.get("ATSCALE_MODEL_ID")
    if targets:
        catalog_id = model_id = None  # several targets: filtered below, per record
    if catalog_id:
        params["catalogId"] = catalog_id
    if model_id:
        params["modelId"] = model_id

    ctx = None
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    all_results = []
    page = 1  # API is 1-indexed; page=0 is a 400 validation error (confirmed live)
    while True:
        params["page"] = page
        qs = urllib.parse.urlencode(params, doseq=True)
        url = f"{api_base}/v1/query?{qs}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, context=ctx) as resp:
            payload = json.loads(resp.read())
        results = payload.get("results", payload.get("data", []))
        all_results.extend(results)
        if not payload.get("hasNextPage"):
            break
        page += 1

    per_target = None
    if targets:
        counts = [0] * len(targets)
        kept = []
        for r in all_results:
            i = target_index(r, targets)
            if i is not None:
                counts[i] += 1
                kept.append(r)
        all_results = kept
        per_target = [{"catalog": t.get("catalog"), "model": t.get("model"), "query_count": n}
                      for t, n in zip(targets, counts)]

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS_DIR / "baseline-query-volume.json"
    report = {
        "window": {"start": start, "end": end, "days": days},
        "query_count": len(all_results),
    }
    if per_target is not None:
        report["targets"] = per_target
    report["queries"] = all_results
    out_path.write_text(json.dumps(report, indent=2))
    print(f"{len(all_results)} query record(s) written to {out_path}")
    for t in per_target or []:
        print(f"  {t['catalog']}/{t['model']}: {t['query_count']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--insecure", action="store_true", help="Skip TLS verification (self-signed dev/demo certs)")
    parser.add_argument("--set", dest="query_set", default=None, help="Query set whose targets to count (default: QUERY_SET from config/.env)")
    args = parser.parse_args()
    baseline(args.days, args.insecure, args.query_set)


if __name__ == "__main__":
    main()
