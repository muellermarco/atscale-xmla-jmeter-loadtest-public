#!/usr/bin/env python3
"""Fetch a volume/duration sanity signal from AtScale's Query Data API
(GET /v1/query) -- for comparing this load test's own achieved throughput
against real historical usage. Not a source of replayable queries; see
convert-queries.py and the README's "Input data" section for that.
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

REPO_ROOT = _env.REPO_ROOT
RESULTS_DIR = REPO_ROOT / "results"


def baseline(days: int, insecure: bool) -> None:
    _env.load_env()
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

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS_DIR / "baseline-query-volume.json"
    out_path.write_text(
        json.dumps(
            {
                "window": {"start": start, "end": end, "days": days},
                "query_count": len(all_results),
                "queries": all_results,
            },
            indent=2,
        )
    )
    print(f"{len(all_results)} query record(s) written to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--insecure", action="store_true", help="Skip TLS verification (self-signed dev/demo certs)")
    args = parser.parse_args()
    baseline(args.days, args.insecure)


if __name__ == "__main__":
    main()
