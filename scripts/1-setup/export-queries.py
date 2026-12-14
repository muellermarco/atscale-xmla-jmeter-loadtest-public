#!/usr/bin/env python3
"""Export the inbound MDX, DAX and SQL of one AtScale model from the query
log, as the delivered query set that scripts/2-convert/convert-queries.py reads.

Purpose
    Pull successful user queries for a time window, keep the inbound
    statement text, group identical statements and write one record per
    distinct statement with `weight` = how often it ran in the window.
    Inbound languages: MDX and DAX (XMLA clients such as Excel and Power BI)
    and SQL (clients on the AtScale PostgreSQL wire protocol endpoint).
    The outbound SQL AtScale sends to the warehouse is never exported.
    --language picks the languages: ALL (default) or a list, e.g. MDX,DAX.

Inputs (config/.env)
    ATSCALE_API_BASE     Container API base, e.g. https://<host>/api
    ATSCALE_API_TOKEN    API token (see README "Install")
    ATSCALE_TABLE        model name to export (or --model)
    ATSCALE_MODEL_LABEL  optional model label (or --model-label). The query log
                         can report a model by its label (e.g. "Sales Margin
                         Analytics") and not its name (sales_margin_analytics); a
                         record matches when its modelName equals either one,
                         case ignored.
    ATSCALE_CATALOG_ID   optional catalog GUID filter (or --catalog-id)
    ATSCALE_MODEL_ID     optional model GUID filter (or --model-id)
  For source 0 (internal query-text API), all optional:
    ATSCALE_ENGINE_USER       user to act as (Keycloak requested_subject); needs role queries_view
    ATSCALE_ENGINE_CRED       client secret of the Keycloak client below
    ATSCALE_KC_CLIENT_ID      default atscale-engine
    ATSCALE_KC_AUDIENCE       default atscale-api (the API rejects tokens without it)
    ATSCALE_API_SUB_PATH      prefix of the internal API, default /api

Sources, tried in order until one returns inbound text
    0. GET {api}/v1/query for the query ids, then GET {api}{sub_path}/queries/{id}/text
       per id, with a token from a Keycloak token exchange
       ({api}/auth/realms/atscale/protocol/openid-connect/token). Only when
       ATSCALE_ENGINE_USER and ATSCALE_ENGINE_CRED are set.
    1. GET {api}/v1/query                         (paged; status=successful, queryType=User)
    2. GET {api}/v1/query/monitoring?includeQueryText=true
    3. GET {--legacy-url}/monitoring/queries/orgId/{org}?includeQueryText=True  (only if --legacy-url is set)
    Only top-level statement fields are read. Nested subquery text is the
    outbound SQL AtScale sent to the warehouse and is never exported.

Outputs
    queries/1-extracted/<set>/export.json (or .csv with --format csv)
    queries/1-extracted/<set>/set.json   what the export contains: model,
                              window, filters, source, record count
    <set> is --set, default <model>_<YYYYMMDD> of the window end. The next
    steps (convert, generate) use the same set name; put it in QUERY_SET in
    config/.env so you do not have to pass --set to them.
    results/export-raw.json   the raw records of the source used, for checking
                              field names when nothing comes out (gitignored)

Run
    python3 scripts/1-setup/export-queries.py --days 7
    python3 scripts/1-setup/export-queries.py --days 7 --set Internet_Sales_20261209
    python3 scripts/1-setup/export-queries.py --start 2026-09-16T19:00:00Z --end 2026-09-17T19:00:00Z --format csv
    python3 scripts/1-setup/export-queries.py --days 7 --language SQL

Exit codes: 0 written, 2 no inbound text found, 1 configuration or API error.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import csv
import hashlib
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import _env  # noqa: E402
import _paths  # noqa: E402

REPO_ROOT = _env.REPO_ROOT
TEXT_KEYS = ("inboundQueryText", "inboundQuery", "inbound_query", "queryText", "query_text", "statement", "queryString")
LANG_KEYS = ("inboundQueryLanguage", "queryLanguage", "query_language", "language", "inboundDialect")
SKIP_NESTED = re.compile(r"subquer|outbound|aggregate", re.I)
LANGUAGES = ("MDX", "DAX", "SQL")
MDX_MARKS = ("[MEASURES]", "NON EMPTY", ".MEMBERS", "ON COLUMNS", "ON ROWS", "ON 0", "CROSSJOIN(")
# Catalog lookups BI tools send over the PostgreSQL wire protocol. They do not
# read the model, so they are not part of the workload.
SQL_METADATA = re.compile(r"\b(pg_catalog|information_schema)\b|\bpg_\w+\s*\(|\bcurrent_schema\s*\(", re.I)
FIELDS = ["id", "sql", "language", "catalogId", "modelId", "modelName", "weight",
          "queryKind", "source", "sourceQueryId", "lastSucceededUtc"]


class ApiError(RuntimeError):
    pass


# ---------------------------------------------------------------- HTTP

def _ssl_context(insecure: bool):
    if not insecure:
        return None
    print("WARNING: TLS certificate verification is disabled (--insecure).", file=sys.stderr)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def get_json(url: str, headers: dict, ctx, timeout: float):
    req = urllib.request.Request(url, headers={**headers, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise ApiError(f"GET {url.split('?')[0]} -> HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise ApiError(f"GET {url.split('?')[0]} failed: {e}") from e


def _records(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    for key in ("results", "data", "queries", "response"):
        val = payload.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict) and isinstance(val.get("queries"), list):
            return val["queries"]
    return []


# ---------------------------------------------------------------- sources

def fetch_v1_query(api: str, headers: dict, ctx, a) -> list[dict]:
    params = {"startDate": a.start, "endDate": a.end, "status": "successful",
              "queryType": "User", "showCanaries": "false", "size": a.page_size}
    if a.catalog_id:
        params["catalogId"] = a.catalog_id
    if a.model_id:
        params["modelId"] = a.model_id
    out: list[dict] = []
    for page in range(1, a.max_pages + 1):  # the API is 1-indexed
        params["page"] = page
        payload = get_json(f"{api}/v1/query?{urllib.parse.urlencode(params)}", headers, ctx, a.timeout)
        recs = _records(payload)
        out.extend(recs)
        if not recs or not payload.get("hasNextPage"):
            return out
    print(f"WARNING: stopped after --max-pages {a.max_pages}; the window has more records.", file=sys.stderr)
    return out


def exchange_token(api: str, ctx, a) -> str:
    """JWT for the internal API: Keycloak token exchange that acts as ATSCALE_ENGINE_USER."""
    env = _env.os.environ
    form = {
        "client_id": env.get("ATSCALE_KC_CLIENT_ID", "atscale-engine"),
        "client_secret": _env.require("ATSCALE_ENGINE_CRED"),
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "requested_subject": _env.require("ATSCALE_ENGINE_USER"),
        "audience": env.get("ATSCALE_KC_AUDIENCE", "atscale-api"),
    }
    url = f"{api}/auth/realms/atscale/protocol/openid-connect/token"
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode())
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=a.timeout) as resp:
            return json.loads(resp.read())["access_token"]
    except urllib.error.HTTPError as e:
        raise ApiError(f"token exchange -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from e
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
        raise ApiError(f"token exchange failed: {e}") from e


def fetch_text(url: str, jwt: str, ctx, timeout: float, attempts: int = 3) -> str:
    """One query's inbound text. Retries 429/5xx and network errors with backoff."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {jwt}", "Accept": "text/plain"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                raise ApiError(f"query text -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:150]}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == attempts:
                raise ApiError(f"query text failed: {e}") from e
        time.sleep(2 ** (attempt - 1))
    return ""


def fetch_internal_text(api: str, headers: dict, ctx, a) -> list[dict]:
    """Source 0: query ids from /v1/query, inbound text from the internal API, one call per id."""
    recs = [r for r in fetch_v1_query(api, headers, ctx, a) if _model_matches(r, a) and r.get("queryId")]
    jwt = exchange_token(api, ctx, a)
    sub_path = "/" + _env.os.environ.get("ATSCALE_API_SUB_PATH", "/api").strip("/")
    sub_path = "" if sub_path == "/" else sub_path

    def one(rec: dict) -> None:
        qid = urllib.parse.quote(rec["queryId"], safe="")
        try:
            rec["inboundQueryText"] = fetch_text(f"{api}{sub_path}/queries/{qid}/text", jwt, ctx, a.timeout)
        except ApiError as e:
            rec["textError"] = str(e)

    print(f"fetching text for {len(recs)} queries ({a.workers} in parallel)", file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        list(pool.map(one, recs))
    errors = [r["textError"] for r in recs if "textError" in r]
    if errors and len(errors) == len(recs):
        raise ApiError(f"every text call failed, first error: {errors[0]}")
    if errors:
        print(f"WARNING: {len(errors)} of {len(recs)} text calls failed, first: {errors[0]}", file=sys.stderr)
    return recs


def fetch_v1_monitoring(api: str, headers: dict, ctx, a) -> list[dict]:
    params = {"queryStartTimeFrom": a.start, "queryStartTimeTo": a.end,
              "maxInboundQueries": a.max_inbound, "includeQueryText": "true"}
    recs = _records(get_json(f"{api}/v1/query/monitoring?{urllib.parse.urlencode(params)}", headers, ctx, a.timeout))
    if len(recs) >= a.max_inbound:
        print(f"WARNING: {len(recs)} records = --max-inbound cap; raise it or shorten the window.", file=sys.stderr)
    return [r for r in recs if r.get("succeeded", True)]


def fetch_legacy(headers: dict, ctx, a) -> list[dict]:
    params = {"queryStartTimeFrom": a.start, "maxInboundQueries": a.max_inbound,
              "includeQueryText": "True", "queryBody": "True"}
    url = f"{a.legacy_url.rstrip('/')}/monitoring/queries/orgId/{a.org}?{urllib.parse.urlencode(params)}"
    return _records(get_json(url, headers, ctx, a.timeout))


# ---------------------------------------------------------------- parsing

def classify(text: str, lang_hint: str | None) -> str | None:
    """MDX, DAX or SQL for a replayable inbound statement, None otherwise.

    SQL is only a SELECT or WITH query. Session commands (SET, SHOW, BEGIN)
    and catalog lookups (pg_catalog, information_schema) return None: BI tools
    send them over the PostgreSQL wire protocol, but they do not read the model.
    The language hint of the query log wins; without one the text decides."""
    hint = (lang_hint or "").upper()
    head = re.sub(r"^\s*((/\*.*?\*/|--[^\n]*\n)\s*)+", "", text, flags=re.S).lstrip().upper()
    if hint in ("MDX", "DAX"):
        return hint
    if hint == "NONE":
        return None
    if hint not in ("", "SQL", "POSTGRESQL", "PGWIRE"):
        print(f"WARNING: unknown query language {lang_hint!r}, classifying by text", file=sys.stderr)
    if head.startswith(("EVALUATE", "DEFINE")) and hint != "SQL":
        return "DAX"
    if not head.startswith(("SELECT", "WITH", "DRILLTHROUGH")):
        return None
    if hint != "SQL" and any(m in text.upper() for m in MDX_MARKS):
        return "MDX"
    if head.startswith("DRILLTHROUGH") or SQL_METADATA.search(text):
        return None
    return "SQL"


def inbound_text(rec: dict) -> tuple[str | None, str | None]:
    """Statement text + language hint from top-level fields (one level into
    non-subquery dicts). Never descends into subqueries: that is outbound SQL."""
    candidates = [rec] + [v for k, v in rec.items() if isinstance(v, dict) and not SKIP_NESTED.search(k)]
    for obj in candidates:
        lang = next((obj[k] for k in LANG_KEYS if isinstance(obj.get(k), str)), None)
        for key in TEXT_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and len(val.strip()) >= 10:
                return val, lang
    return None, None


def _model_names(a) -> set[str]:
    """The model name and label to accept, case-folded."""
    return {n.strip().casefold() for n in (a.model, a.model_label) if n and n.strip()}


def _model_matches(rec: dict, a) -> bool:
    names = _model_names(a)
    rec_name = rec.get("modelName")
    if names and isinstance(rec_name, str) and rec_name.strip().casefold() not in names:
        return False
    if a.model_id and rec.get("modelId") not in (None, a.model_id):
        return False
    return not (a.catalog_id and rec.get("catalogId") not in (None, a.catalog_id))


def _received(rec: dict) -> str:
    """Query start as fixed-width ISO UTC with milliseconds, so strings compare in time order."""
    for key in ("receivedTime", "startTime", "query_start_time"):
        val = rec.get(key)
        try:
            if isinstance(val, (int, float)):
                when = datetime.fromtimestamp(val / 1000, timezone.utc)
            elif isinstance(val, str) and val:
                when = datetime.fromisoformat(val.replace("Z", "+00:00"))
            else:
                continue
        except (ValueError, OverflowError):
            continue
        return when.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return ""


def group_statements(recs: list[dict], a) -> tuple[list[dict], collections.Counter]:
    stats: collections.Counter = collections.Counter()
    groups: dict[str, dict] = {}
    for rec in recs:
        if not _model_matches(rec, a):
            stats["other model or catalog"] += 1
            continue
        text, hint = inbound_text(rec)
        lang = classify(text, hint) if text else None
        if not text:
            stats["no statement text"] += 1
            continue
        if not lang or lang not in a.languages:
            stats[f"skipped language ({lang or 'metadata/unknown'})"] += 1
            continue
        key = hashlib.sha256(re.sub(r"\s+", " ", text.strip()).encode()).hexdigest()
        g = groups.setdefault(key, {"hash": key, "sql": text.strip(), "language": lang, "weight": 0,
                                    "catalogId": rec.get("catalogId"), "modelId": rec.get("modelId"),
                                    "modelName": rec.get("modelName"), "sourceQueryId": rec.get("queryId"),
                                    "lastSucceededUtc": ""})
        g["weight"] += 1
        seen = _received(rec)
        if seen >= g["lastSucceededUtc"]:
            g["lastSucceededUtc"], g["sourceQueryId"] = seen, rec.get("queryId") or g["sourceQueryId"]
        stats["kept"] += 1
    return list(groups.values()), stats


def to_records(groups: list[dict], a, source_label: str) -> list[dict]:
    groups = sorted((g for g in groups if g["weight"] >= a.min_count), key=lambda g: -g["weight"])
    if a.top:
        groups = groups[: a.top]
    out = []
    for g in groups:
        out.append({
            "id": g["hash"][:8] + "-" + g["hash"][8:20],  # first 8 chars name the converted files
            "sql": g["sql"],
            "language": g["language"],
            "catalogId": g["catalogId"] or a.catalog_id or "unknown",
            "modelId": g["modelId"] or a.model_id or "unknown",
            "modelName": g["modelName"] or a.model or "unknown",
            "weight": g["weight"],
            "queryKind": f"InboundSemantic{g['language'].title()}",
            "source": f"{source_label}; window {a.start} to {a.end}; sha256 {g['hash']}",
            "sourceQueryId": g["sourceQueryId"] or "",
            "lastSucceededUtc": g["lastSucceededUtc"],
        })
    prefixes = collections.Counter(r["id"][:8] for r in out)
    clash = [p for p, n in prefixes.items() if n > 1]
    if clash:
        raise ApiError(f"id prefix collision {clash}: convert-queries.py names files by the first 8 characters")
    return out


# ---------------------------------------------------------------- output

def write_output(records: list[dict], path: Path, fmt: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "json":
        path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(records)


def print_summary(records: list[dict], stats: collections.Counter, scanned: int, source: str, path: Path) -> None:
    by_lang = collections.Counter(r["language"] for r in records)
    print(f"\nsource: {source}")
    print(f"scanned {scanned} records: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    print(f"distinct statements: {len(records)} ({', '.join(f'{v} {k}' for k, v in sorted(by_lang.items()))}), "
          f"executions represented: {sum(r['weight'] for r in records)}")
    for r in records[:10]:
        print(f"  {r['id'][:8]}  {r['language']}  weight {r['weight']:<5} {len(r['sql'])} chars  model {r['modelName']}")
    if len(records) > 10:
        print(f"  ... {len(records) - 10} more")
    print(f"\nwrote {path}")
    print("Review the list before a load test: drop one-off exploration, DRILLTHROUGH dumps and test traffic.")


# ---------------------------------------------------------------- main

def _hint_model_names(recs: list[dict], stats: collections.Counter) -> None:
    """When the model filter dropped records, show which model names the log uses."""
    if not stats["other model or catalog"]:
        return
    seen = collections.Counter(str(r.get("modelName")) for r in recs).most_common(5)
    print(f"  model filter dropped {stats['other model or catalog']} records; modelName values in the log: "
          + ", ".join(f"{n!r} ({c})" for n, c in seen)
          + ". Set ATSCALE_MODEL_LABEL (or --model-label) to the one you want.", file=sys.stderr)


def _parse_languages(value: str) -> tuple[str, ...]:
    """'ALL' -> every language; 'mdx,sql' -> ('MDX', 'SQL')."""
    parts = [v.strip().upper() for v in value.split(",") if v.strip()]
    if parts == ["ALL"]:
        return LANGUAGES
    unknown = [v for v in parts if v not in LANGUAGES]
    if not parts or unknown:
        raise argparse.ArgumentTypeError(f"expected ALL or a list of {', '.join(LANGUAGES)}, got {value!r}")
    return tuple(dict.fromkeys(parts))


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=7, help="window length back from now (default 7); ignored with --start")
    p.add_argument("--start", help="window start, ISO UTC, e.g. 2026-09-16T19:00:00Z")
    p.add_argument("--end", help="window end, ISO UTC (default: now minus --exclude-last-minutes)")
    p.add_argument("--exclude-last-minutes", type=float, default=15,
                   help="drop the most recent minutes: your own discovery and test queries are logged as user queries too")
    p.add_argument("--model", help="model name (default ATSCALE_TABLE)")
    p.add_argument("--model-label", help="model label, also accepted as the model (default ATSCALE_MODEL_LABEL)")
    p.add_argument("--catalog-id", help="catalog GUID filter (default ATSCALE_CATALOG_ID)")
    p.add_argument("--model-id", help="model GUID filter (default ATSCALE_MODEL_ID)")
    p.add_argument("--language", type=_parse_languages, default="ALL", metavar="ALL|MDX,DAX,SQL",
                   help="inbound languages to export: ALL (default) or a comma list, e.g. MDX,DAX or SQL")
    p.add_argument("--min-count", type=int, default=1, help="drop statements seen fewer than N times")
    p.add_argument("--top", type=int, default=0, help="keep only the N most frequent (0 = all)")
    p.add_argument("--format", choices=["json", "csv"], default="json")
    p.add_argument("--set", dest="query_set", help="query set name (default <model>_<YYYYMMDD> of the window end)")
    p.add_argument("--replace", action="store_true", help="overwrite the set's existing export file")
    p.add_argument("--out", type=Path, help="output file instead of queries/1-extracted/<set>/export.<format> (no set.json is written)")
    p.add_argument("--legacy-url", help="engine base URL for the legacy /monitoring endpoint (source 3, off by default)")
    p.add_argument("--org", default="default", help="orgId for the legacy endpoint")
    p.add_argument("--page-size", type=int, default=200)
    p.add_argument("--max-pages", type=int, default=500)
    p.add_argument("--max-inbound", type=int, default=50000, help="cap for the monitoring endpoints")
    p.add_argument("--timeout", type=float, default=300, help="seconds per API call")
    p.add_argument("--workers", type=int, default=4, help="parallel text calls for source 0 (default 4, max 16)")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed demo instances only)")
    a = p.parse_args()
    a.languages = a.language if isinstance(a.language, tuple) else _parse_languages(a.language)
    return a


def resolve_window(a: argparse.Namespace) -> None:
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    now = datetime.now(timezone.utc) - timedelta(minutes=a.exclude_last_minutes)
    end = datetime.fromisoformat(a.end.replace("Z", "+00:00")) if a.end else now
    start = datetime.fromisoformat(a.start.replace("Z", "+00:00")) if a.start else end - timedelta(days=a.days)
    if start >= end:
        raise SystemExit("error: window start is not before its end")
    a.start, a.end = start.astimezone(timezone.utc).strftime(fmt), end.astimezone(timezone.utc).strftime(fmt)


def set_export_path(a: argparse.Namespace) -> Path:
    """queries/1-extracted/<set>/export.<format>; refuses to overwrite without --replace."""
    default = _paths.safe_set_name(f"{a.model or a.model_label or 'all-models'}_{a.end[:10].replace('-', '')}")
    qs = _paths.query_set(a.query_set or default)
    out = qs.extracted / f"export.{a.format}"
    if out.exists() and not a.replace:
        raise SystemExit(f"error: {out.relative_to(REPO_ROOT)} exists. Pass --replace to overwrite it, or --set NAME for a new set.")
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def write_set_info(path: Path, a: argparse.Namespace, source: str, n_records: int) -> None:
    info = {
        "set": path.parent.name,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "window": {"start": a.start, "end": a.end},
        "model": a.model, "model_label": a.model_label,
        "catalog_id": a.catalog_id, "model_id": a.model_id,
        "languages": list(a.languages), "min_count": a.min_count, "top": a.top,
        "records": n_records,
    }
    path.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    a = parse_args()
    _env.load_env()
    api = _env.require("ATSCALE_API_BASE").rstrip("/")
    headers = _env.auth_header()
    env = _env.os.environ
    a.model = a.model or env.get("ATSCALE_TABLE") or None
    a.model_label = a.model_label or env.get("ATSCALE_MODEL_LABEL") or None
    a.catalog_id = a.catalog_id or env.get("ATSCALE_CATALOG_ID") or None
    a.model_id = a.model_id or env.get("ATSCALE_MODEL_ID") or None
    if not (a.model or a.model_label or a.model_id):
        print("WARNING: no model filter (ATSCALE_TABLE / --model): exporting every model's queries.", file=sys.stderr)
    resolve_window(a)
    ctx = _ssl_context(a.insecure)
    shown = " / ".join(n for n in (a.model, a.model_label) if n) or a.model_id or "all"
    print(f"window {a.start} -> {a.end}, model {shown}", file=sys.stderr)

    a.workers = max(1, min(a.workers, 16))
    sources = []
    if env.get("ATSCALE_ENGINE_USER") and env.get("ATSCALE_ENGINE_CRED"):
        sources.append(("GET /v1/query + /queries/{id}/text", lambda: fetch_internal_text(api, headers, ctx, a)))
    sources += [("GET /v1/query", lambda: fetch_v1_query(api, headers, ctx, a)),
               ("GET /v1/query/monitoring", lambda: fetch_v1_monitoring(api, headers, ctx, a))]
    if a.legacy_url:
        sources.append(("legacy /monitoring/queries", lambda: fetch_legacy(headers, ctx, a)))

    raw_path = REPO_ROOT / "results" / "export-raw.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    failed = 0
    for label, fetch in sources:
        try:
            recs = fetch()
        except ApiError as e:
            print(f"{label}: {e}", file=sys.stderr)
            failed += 1
            continue
        groups, stats = group_statements(recs, a)
        print(f"{label}: {len(recs)} records, {stats['kept']} with inbound {'/'.join(a.languages)}", file=sys.stderr)
        raw_path.write_text(json.dumps(recs[:2000], indent=2, default=str), encoding="utf-8")
        if not groups:
            _hint_model_names(recs, stats)
            continue
        records = to_records(groups, a, f"AtScale {label}")
        out = a.out or set_export_path(a)
        write_output(records, out, a.format)
        if not a.out:
            write_set_info(out.parent / "set.json", a, label, len(records))
        print_summary(records, stats, len(recs), label, out)
        if any(r["language"] == "SQL" for r in records) and not env.get("SQL_ENDPOINT"):
            print("NOTE: the set has SQL queries. Set SQL_ENDPOINT, SQL_USER and SQL_PAT in config/.env "
                  "before you run it (README 'Configure the connection').", file=sys.stderr)
        return 0

    if failed == len(sources):
        print("\nerror: every source failed (see above). Check ATSCALE_API_BASE, the token and the network.", file=sys.stderr)
        return 1
    print(f"\nNo inbound {'/'.join(a.languages)} text found. Check {raw_path} for the record fields this "
          "AtScale version returns. Common causes: no user queries for this model in the window, "
          "the token's user cannot see other users' queries, or query text is not logged. "
          "Without text, see README 'Export queries' for the alternatives.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ApiError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(1)
