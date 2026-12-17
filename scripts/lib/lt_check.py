"""`loadtest check`: preflight before an export or a run.

Purpose
    Find setup problems in one minute instead of in the middle of a run:
    tools, config/.env, the API token, the Keycloak token exchange, the
    catalog and model names, and one probe query per target on XMLA and SQL,
    each with a timeout. Every line is PASS, WARN, FAIL or SKIP, with a fix.

Inputs
    config/.env; the current query set when there is one (its converted
    queries are the probes, so a probe is a real query of the test).

Output
    A list of results; exit code 1 from the caller when any line is FAIL.

Run
    python3 scripts/loadtest.py check   (or loadtest check)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import _paths
import goals
import lt_api
import pgwire
from lt_common import ENV_PATH, IS_WINDOWS, REPO_ROOT, env, say

PROBE_TIMEOUT_SEC = 60
VENDOR = REPO_ROOT / "vendor"
JMETER_HOME = VENDOR / "apache-jmeter-5.6.3"
_FAULT = re.compile(r"<faultstring>(.*?)</faultstring>", re.S)


@dataclass
class Result:
    status: str   # PASS, WARN, FAIL, SKIP
    name: str
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class Target:
    catalog: str
    model: str


# ------------------------------------------------------------- tools and config

def check_python() -> Result:
    ok = sys.version_info >= (3, 10)
    return Result("PASS" if ok else "FAIL", "Python", f"{sys.version.split()[0]} at {sys.executable}",
                  "" if ok else "Install Python 3.10 or newer, or use the bundled one (loadtest.bat does this on Windows).")


def java_works() -> bool:
    """True when `java -version` runs. macOS has a /usr/bin/java stub that fails without a JDK."""
    if not shutil.which("java"):
        return False
    try:
        return subprocess.run(["java", "-version"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def jmeter_on_path() -> str | None:
    """The jmeter command the run will use: on PATH, else the bundled one when Java works."""
    found = shutil.which("jmeter")
    if found:
        return found
    bundled = JMETER_HOME / "bin" / "jmeter"
    return str(bundled) if bundled.is_file() and java_works() else None


def check_jmeter() -> Result:
    if IS_WINDOWS:
        jre = VENDOR / "jre-windows-x64" / "bin" / "java.exe"
        jm = JMETER_HOME / "bin" / "jmeter.bat"
        ok = jre.is_file() and jm.is_file()
        return Result("PASS" if ok else "FAIL", "Java and JMeter", "bundled JRE and JMeter in vendor\\" if ok else "bundled JRE or JMeter missing",
                      "" if ok else "Download the full repository ZIP again; vendor\\ must be complete.")
    found = jmeter_on_path()
    if found:
        return Result("PASS", "Java and JMeter", found)
    return Result("FAIL", "Java and JMeter", "no jmeter on PATH and no java for the bundled JMeter",
                  "Install Java 17 or newer (for example: brew install openjdk), or install JMeter (brew install jmeter).")


def check_goals() -> Result:
    """LOADTEST_GOALS and every LOADTEST_GOALS_<STAGE> must parse before any load goes out."""
    keys = sorted(k for k in os.environ if k == "LOADTEST_GOALS" or k.startswith("LOADTEST_GOALS_"))
    for key in keys:
        try:
            goals.parse_goals(os.environ[key])
        except ValueError as exc:
            return Result("FAIL", "Result goals", f"{key}: {exc}", f"Correct {key} in config/.env.")
    if not env("LOADTEST_GOALS"):
        return Result("WARN", "Result goals", "LOADTEST_GOALS is empty: runs get no verdict", "Set e.g. LOADTEST_GOALS=p95<=5s, errors<=1%")
    return Result("PASS", "Result goals", env("LOADTEST_GOALS"))


def check_config() -> Result:
    if not ENV_PATH.is_file():
        return Result("FAIL", "config/.env", "missing", "Run: loadtest init")
    missing = [k for k in ("ATSCALE_API_BASE", "ATSCALE_API_TOKEN") if not env(k)]
    if missing:
        return Result("FAIL", "config/.env", f"empty: {', '.join(missing)}", "Run: loadtest init")
    return Result("PASS", "config/.env", f"API {env('ATSCALE_API_BASE')}")


# ------------------------------------------------------------- AtScale API

def check_api(insecure: bool) -> tuple[Result, list[dict] | None]:
    started = time.monotonic()
    try:
        cats = lt_api.catalogs(insecure, PROBE_TIMEOUT_SEC)
    except lt_api.api_error() as exc:
        fix = ("The token is wrong or expired: get a new one in AtScale (profile icon -> API Token) and run loadtest init."
               if "401" in str(exc) or "403" in str(exc) else "Check ATSCALE_API_BASE and the network path to AtScale.")
        return Result("FAIL", "AtScale API", str(exc)[:200], fix), None
    took = time.monotonic() - started
    n_models = sum(len(c["models"]) for c in cats)
    return Result("PASS", "AtScale API", f"{len(cats)} catalogs, {n_models} models ({took:.1f}s)"), cats


def check_token_exchange(insecure: bool) -> Result:
    if not (env("ATSCALE_ENGINE_USER") and env("ATSCALE_ENGINE_CRED")):
        return Result("WARN", "Query text access", "ATSCALE_ENGINE_USER / ATSCALE_ENGINE_CRED not set",
                      "Needed for loadtest export (it reads the query text). Ask your AtScale administrator, then run loadtest init.")
    try:
        lt_api.exchange_token(insecure, PROBE_TIMEOUT_SEC)
    except lt_api.api_error() as exc:
        return Result("FAIL", "Query text access", str(exc)[:200],
                      "Check ATSCALE_ENGINE_USER and ATSCALE_ENGINE_CRED with your AtScale administrator.")
    return Result("PASS", "Query text access", f"token exchange as {env('ATSCALE_ENGINE_USER')}")


# ------------------------------------------------------------- targets

def targets_from_set(qs: _paths.QuerySet | None) -> list[Target]:
    if qs is None:
        return []
    try:
        info = json.loads((qs.extracted / "set.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    # A set exported without catalog names ran on ATSCALE_SCHEMA (convert-queries.py does the same).
    return [Target(t.get("catalog") or env("ATSCALE_SCHEMA"), t.get("model") or "")
            for t in info.get("targets") or [] if t.get("model")]


def targets_from_env(cats: list[dict] | None) -> list[Target]:
    """ATSCALE_TABLE entries; a plain model name gets ATSCALE_SCHEMA, or the catalog that has it."""
    entries = [e.strip() for e in env("ATSCALE_TABLE").split(",") if e.strip()]
    out = []
    for entry in entries:
        catalog, sep, model = entry.partition("/")
        if sep:
            out.append(Target(catalog.strip(), model.strip()))
        elif len(entries) == 1 and env("ATSCALE_SCHEMA"):
            out.append(Target(env("ATSCALE_SCHEMA"), entry))
        else:
            owners = [c["name"] for c in cats or [] if any(m["name"].casefold() == entry.casefold() for m in c["models"])]
            out.append(Target(owners[0] if len(owners) == 1 else "", entry))
    return out


def check_targets(targets: list[Target], cats: list[dict] | None) -> list[Result]:
    if cats is None:
        return [Result("SKIP", "Catalog and model names", "API not reachable")]
    if not targets:
        return [Result("WARN", "Catalog and model names", "no model chosen yet", "Run loadtest init and pick the models to test.")]
    by_name = {c["name"].casefold(): c for c in cats}
    results = []
    for t in targets:
        cat = by_name.get(t.catalog.casefold())
        if cat is None:
            hint = f"Model {t.model!r} is in several catalogs or none; write it as catalog/model in ATSCALE_TABLE." if not t.catalog \
                else f"No catalog {t.catalog!r}. Run loadtest init to pick from the list."
            results.append(Result("FAIL", f"Target {t.catalog}/{t.model}", "catalog not found", hint))
            continue
        names = [m["name"] for m in cat["models"]]
        if t.model.casefold() in (n.casefold() for n in names):
            results.append(Result("PASS", f"Target {t.catalog}/{t.model}", "catalog and model exist"))
        else:
            results.append(Result("FAIL", f"Target {t.catalog}/{t.model}", "model not in this catalog",
                                  f"Models in {t.catalog}: {', '.join(names[:8]) or 'none'}"))
    return results


# ------------------------------------------------------------- probes

def probe_requests(qs: _paths.QuerySet | None, targets: list[Target]) -> dict[Target, dict[str, Path]]:
    """The first converted request per target and language family (xmla, sql)."""
    out: dict[Target, dict[str, Path]] = {t: {} for t in targets}
    if qs is None or not qs.converted.is_dir():
        return out
    for meta_path in sorted(qs.converted.glob("*.meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        t = Target(meta.get("xmla_catalog", ""), meta.get("model", ""))
        family = "sql" if meta.get("language") == "SQL" else "xmla"
        request = meta_path.with_name(meta_path.name.replace(".meta.json", ".sql" if family == "sql" else ".xml"))
        if t in out and family not in out[t] and request.is_file():
            out[t][family] = request
    return out


def _xmla_post(body: str, insecure: bool) -> tuple[bool, str]:
    req = urllib.request.Request(env("XMLA_ENDPOINT"), data=body.encode("utf-8"), method="POST", headers={
        "Content-Type": "text/xml; charset=utf-8", "SOAPAction": "urn:schemas-microsoft-com:xml-analysis:Execute"})
    try:
        with urllib.request.urlopen(req, context=lt_api.ssl_context(insecure), timeout=PROBE_TIMEOUT_SEC) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        fault = _FAULT.search(text)
        return False, f"HTTP {exc.code}" + (f": {fault.group(1).strip()[:160]}" if fault else "")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]
    if "soap:Fault" in text or "faultcode" in text:
        fault = _FAULT.search(text)
        return False, f"SOAP fault: {fault.group(1).strip()[:160] if fault else 'see AtScale query log'}"
    return True, "answered"


def check_xmla(targets: list[Target], probes: dict, insecure: bool) -> list[Result]:
    if not env("XMLA_ENDPOINT"):
        return [Result("FAIL", "XMLA endpoint", "XMLA_ENDPOINT is empty", "Run loadtest init.")]
    results = []
    for t in targets:
        request = probes.get(t, {}).get("xmla")
        if request is not None:
            body, what = request.read_text(encoding="utf-8"), f"query {request.stem.split('_')[-1]}"
        elif "sql" in probes.get(t, {}):
            continue  # this target has only SQL queries
        else:
            body, what = lt_api.mdx_envelope(f"SELECT FROM [{t.model}]", t.catalog), "SELECT FROM [model]"
        started = time.monotonic()
        ok, detail = _xmla_post(body, insecure)
        took = time.monotonic() - started
        name = f"XMLA probe {t.catalog}/{t.model}"
        if ok:
            results.append(Result("PASS", name, f"{what} in {took:.1f}s"))
        else:
            fix = ("The query did not finish within 60 s: check the warehouse (running, not suspended, not queued) before a load test."
                   if "imeout" in detail or "timed out" in detail else
                   "A 404 on every request means the XMLA token in XMLA_ENDPOINT is wrong or stale: copy the URL again (loadtest init).")
            results.append(Result("FAIL", name, f"{what}: {detail}", fix))
    return results


def check_sql(targets: list[Target], probes: dict, needed: bool, why_not: str = "no SQL queries",
              insecure: bool = False) -> list[Result]:
    if not needed:
        return [Result("SKIP", "SQL endpoint", why_not)]
    missing = [k for k in ("SQL_ENDPOINT", "SQL_USER", "SQL_PAT") if not env(k)]
    if missing:
        return [Result("FAIL", "SQL endpoint", f"empty: {', '.join(missing)}", "Run loadtest init and give the SQL user and token.")]
    jar = sorted((VENDOR / "jdbc").glob("postgresql-*.jar"))
    results = [Result("PASS" if jar else "FAIL", "PostgreSQL JDBC driver", jar[0].name if jar else "missing in vendor/jdbc/",
                      "" if jar else "Download the full repository again.")]
    probes_sql = [("select 1", "SQL connection", "select 1")]
    probes_sql += [(p["sql"].read_text(encoding="utf-8"), f"SQL probe {t.catalog}/{t.model}", f"query {p['sql'].stem.split('_')[-1]}")
                   for t in targets if "sql" in (p := probes.get(t, {}))]
    for statement, name, what in probes_sql:
        started = time.monotonic()
        try:
            rows = pgwire.query(env("SQL_ENDPOINT"), env("SQL_USER"), env("SQL_PAT"), statement, PROBE_TIMEOUT_SEC, insecure)
            results.append(Result("PASS", name, f"{what}: {rows} rows in {time.monotonic() - started:.1f}s"))
        except TimeoutError:
            results.append(Result("FAIL", name, f"{what}: no answer within {PROBE_TIMEOUT_SEC}s",
                                  "Check the warehouse (running, not suspended, not queued) before a load test."))
        except (pgwire.PgError, OSError, ValueError) as exc:
            results.append(Result("FAIL", name, f"{what}: {exc}"[:200],
                                  "Check SQL_ENDPOINT, SQL_USER and SQL_PAT (the user's personal access token)."))
            if name == "SQL connection":
                break
    return results


def set_languages(qs: _paths.QuerySet | None) -> set[str]:
    if qs is None or not qs.converted.is_dir():
        return set()
    return {"SQL" if p.suffix == ".sql" else "XMLA" for p in qs.converted.iterdir() if p.suffix in (".sql", ".xml")}


def run_checks(qs: _paths.QuerySet | None, insecure: bool = False) -> list[Result]:
    results = [check_python(), check_jmeter(), check_goals(), check_config()]
    if results[-1].status == "FAIL":
        return results
    api_result, cats = check_api(insecure)
    results.append(api_result)
    results.append(check_token_exchange(insecure))
    targets = targets_from_set(qs) or targets_from_env(cats)
    results += check_targets(targets, cats)
    if any(r.status == "FAIL" for r in results if r.name.startswith("Target")):
        return results
    probes = probe_requests(qs, targets)
    langs = set_languages(qs)
    if not langs or "XMLA" in langs:
        results += check_xmla(targets, probes, insecure)
    sql_needed = "SQL" in langs or (not langs and bool(env("SQL_USER")))
    why_not = "the prepared set has no SQL queries" if langs else "no prepared set yet and SQL_USER is empty"
    results += check_sql(targets, probes, sql_needed, why_not, insecure)
    return results


def print_results(results: list[Result]) -> bool:
    """Print the table; True when nothing failed."""
    for r in results:
        say(f"  {r.status:<5} {r.name:<44} {r.detail}")
        if r.fix and r.status in ("FAIL", "WARN"):
            say(f"        -> {r.fix}")
    failed = [r for r in results if r.status == "FAIL"]
    say(f"\n{'All checks passed.' if not failed else f'{len(failed)} check(s) failed. Fix them, then run: loadtest check'}")
    return not failed
