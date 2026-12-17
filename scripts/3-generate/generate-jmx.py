#!/usr/bin/env python3
"""Rebuild the JMeter test plans of one query set from queries/2-converted/<set>/.

Query set: --set NAME, default QUERY_SET from config/.env. The plans, the
manifest and the selection CSVs go to queries/3-ready/jmeter/<set>/. A bare
--out file name (no folder) lands in that folder too.

--all-stages builds the whole plan family of the set in one call: one inline
plan per row of scripts/defaults/stages-loadtest-allqueries.csv that has a
plan_file, with that row's users, ramp-up and pause, and the cache/aggregate
switches of add-cache-flags.py. All plans of one call share one query order,
so Q01..Qnn mean the same query across 1u/10u/.../burst results.

SQL queries (.sql files from convert-queries.py, inbound SQL from clients on
the AtScale PostgreSQL wire protocol endpoint) become JDBC samplers on one
JDBC Connection Configuration that reads SQL_ENDPOINT, SQL_USER and SQL_PAT
as JMeter properties; run-test.sh/.bat pass them from config/.env together
with the PostgreSQL JDBC driver in vendor/jdbc/. Each user gets its own
connection. Only --mode inline and --all-stages support SQL. A set can mix
MDX, DAX and SQL: every user runs all of them in one fixed order.

Multi-target sets: a set can hold queries of several catalogs and models
(export-queries.py --model a/m1,m2). Each query keeps the catalog and model
it was logged under. Inline plans then get one numbered variable pair per
target, CatalogName_1/ModelName_1, CatalogName_2/ModelName_2, ..., numbered
in sorted (catalog, model) order; each variable's description names its
target, and -JCatalogName_2=... retargets one of them at run time. A set
with one target keeps the plain CatalogName/ModelName pair. CSV-driven plans
(all-queries, loopcount, ramp) send each envelope as converted and add the
catalog and model to the sampler label, so build-report.py can break the
results down per target.

Idempotent: re-run any time convert-queries.py changes the set. It always
regenerates query-manifest.csv and the plans from scratch -- don't hand-edit
the .jmx, edits will be overwritten.

    python3 scripts/3-generate/generate-jmx.py --set Internet_Sales_20261209 --all-stages

One "Concurrency Thread Group" (bzm Custom Thread Groups plugin, jpgc-casutg)
is emitted per row of the --stages-csv file. Requires that plugin to be
installed via the JMeter Plugins Manager (see README) — JMeter will refuse to
recognize com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroup
without it.

Pacing: every load plan gets a Uniform Random Timer on the sampler
(--think-time MIN,MAX seconds, default 3,8) so each user pauses between
queries the way a real Excel / Power BI user does. Without it, N users is N
queries permanently in flight -- see _think_time_timer for the arithmetic.
--think-time 0 gives that back-to-back stress mode (the smoke test uses it).

Weighted/shuffled query selection is implemented without any extra plugin:
query-selection.csv is the manifest expanded by each file's weight (a
weight-3 file appears 3 times) and shuffled once at generation time, then
each stage's CSV Data Set Config reads it with recycle=true and
shareMode=group (shared read position across the threads in that one stage's
thread group). This is a reasonable JMeter-native approximation of weighted
random sampling, not true independent random draws per request — see README.

Query-id correlation: confirmed live (2026-09-18) that AtScale's XMLA
Execute response carries the query id in a SOAP header block --
`<soap:Header><as:queryId ...>...</as:queryId></soap:Header>` -- not in the
documented response body, and that this id is exactly the `queryId` GET
/v1/query returns for the same query. Each sampler gets a Regular Expression
Extractor pulling it into the `atscale_query_id` variable; run-test.sh passes
`-Jsample_variables=atscale_query_id` so it lands as an extra column in
results.jtl, and build-report.py joins on it directly instead of
timestamp-bucketing.
"""
import argparse
import csv
import json
import os
import random
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env
import _paths
import importlib.util

REPO_ROOT = _env.REPO_ROOT
DEFAULT_QUERY_TIMEOUT_SEC = 300
LOADTEST_STAGES_CSV = REPO_ROOT / "scripts" / "defaults" / "stages-loadtest-allqueries.csv"
DEFAULT_PLAN_NAME = "loadtest-100u-allqueries.jmx"

SOAP_ACTION_EXECUTE = "urn:schemas-microsoft-com:xml-analysis:Execute"
REQUEST_SUFFIXES = (".xml", ".sql")
JDBC_POOL = "atscale_sql"


def _request_files(recorded_dir: Path) -> list[Path]:
    """Converted requests in file-name order: XMLA envelopes and SQL statements together."""
    return sorted((f for suffix in REQUEST_SUFFIXES for f in recorded_dir.glob(f"*{suffix}")), key=lambda f: f.name)


def _meta_for(request_file: Path) -> dict:
    meta_file = request_file.with_suffix("").with_suffix(".meta.json")
    return json.loads(meta_file.read_text()) if meta_file.exists() else {}


def scan_recorded_queries(recorded_dir: Path) -> list[dict]:
    rows = []
    for request_file in _request_files(recorded_dir):
        meta = _meta_for(request_file)
        rows.append(
            {
                "filename": request_file.name,
                "weight": int(meta.get("weight", 1)),
                "model": meta.get("model", ""),
                "source_client": meta.get("source_client", ""),
                "catalog": meta.get("xmla_catalog", ""),
            }
        )
    return rows


def targets_of(rows: list[dict]) -> list[tuple[str, str]]:
    """Distinct (catalog, model) pairs of converted queries, sorted: the
    numbering of the per-target variables (target 1 = first pair)."""
    return sorted({(r.get("catalog", ""), r.get("model", "")) for r in rows})


# Selection CSV columns. Multi-target sets add catalog and model, which the
# CSV Data Set reads into ${catalog}/${model} for the sampler label.
SELECTION_COLUMNS = ["queryfile"]
TAGGED_SELECTION_COLUMNS = ["queryfile", "catalog", "model"]


def _selection_row(row: dict, tagged: bool) -> list[str]:
    return [row["filename"], row.get("catalog", ""), row.get("model", "")] if tagged else [row["filename"]]


def write_manifest(rows: list[dict], manifest_csv: Path, tagged: bool = False) -> None:
    manifest_csv.parent.mkdir(parents=True, exist_ok=True)
    fields = ["filename", "weight", "model", "source_client"] + (["catalog"] if tagged else [])
    with manifest_csv.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} recorded quer{'y' if len(rows) == 1 else 'ies'} -> {manifest_csv}")


def write_selection_csv(rows: list[dict], seed: int | None, out_path: Path, tagged: bool = False) -> None:
    expanded = []
    for row in rows:
        expanded.extend([row] * max(1, row.get("weight", 1)))
    rng = random.Random(seed)
    rng.shuffle(expanded)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(TAGGED_SELECTION_COLUMNS if tagged else SELECTION_COLUMNS)
        for row in expanded:
            writer.writerow(_selection_row(row, tagged))
    print(f"{len(expanded)} weighted/shuffled row(s) -> {out_path}")


def write_all_queries_csv(rows: list[dict], out_path: Path, tagged: bool = False) -> int:
    """One row per distinct recorded query, fixed source-file order, no weight
    duplication -- for a "fire every recorded query once" test rather than
    the ramp schedule's weighted/shuffled long-run sampling."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(TAGGED_SELECTION_COLUMNS if tagged else SELECTION_COLUMNS)
        for row in rows:
            writer.writerow(_selection_row(row, tagged))
    return len(rows)


def load_stages(stages_csv: Path) -> list[dict]:
    with stages_csv.open() as f:
        stages = list(csv.DictReader(f))
    stages.sort(key=lambda s: int(s["order"]))
    return stages


# --- JMX rendering -----------------------------------------------------

def _header_manager(name: str, headers: dict[str, str]) -> str:
    entries = "\n".join(
        f"""            <elementProp name="" elementType="Header">
              <stringProp name="Header.name">{escape(k)}</stringProp>
              <stringProp name="Header.value">{escape(v)}</stringProp>
            </elementProp>"""
        for k, v in headers.items()
    )
    return f"""
        <HeaderManager guiclass="HeaderPanel" testclass="HeaderManager" testname="{escape(name)}" enabled="true">
          <collectionProp name="HeaderManager.headers">
{entries}
          </collectionProp>
        </HeaderManager>
        <hashTree/>"""


def _csv_data_set(filename: str = "queries/3-ready/jmeter/query-selection.csv", share_mode: str = "shareMode.group", tagged: bool = False) -> str:
    # tagged: the multi-target columns; quotedData because a catalog or model
    # name may contain a comma (csv.writer quotes it then).
    columns = TAGGED_SELECTION_COLUMNS if tagged else SELECTION_COLUMNS
    return f"""
        <CSVDataSet guiclass="TestBeanGUI" testclass="CSVDataSet" testname="CSV Data Set Config" enabled="true">
          <stringProp name="delimiter">,</stringProp>
          <stringProp name="fileEncoding">UTF-8</stringProp>
          <stringProp name="filename">{escape(filename)}</stringProp>
          <boolProp name="ignoreFirstLine">true</boolProp>
          <boolProp name="quotedData">{"true" if tagged else "false"}</boolProp>
          <boolProp name="recycle">true</boolProp>
          <stringProp name="shareMode">{share_mode}</stringProp>
          <boolProp name="stopThread">false</boolProp>
          <stringProp name="variableNames">{",".join(columns)}</stringProp>
        </CSVDataSet>
        <hashTree/>"""


# Sampler label of the CSV-driven plans. Multi-target plans add the target in
# the same "Catalog: .. - Model: .." form as the inline plans' labels.
CSV_SAMPLER_NAME = "XMLA Execute"
TAGGED_CSV_SAMPLER_NAME = "XMLA Execute - Catalog: ${catalog} - Model: ${model}"


def _relpath(target: Path, start_dir: Path) -> str:
    """Path to `target`, relative to `start_dir` -- with forward slashes, since
    that's what JMeter's __FileToString/CSVDataSet expect regardless of OS.

    JMeter always resolves a relative filename against the loaded .jmx's own
    parent directory (its FileServer "base"), never the repo root or the
    process's CWD -- so every relative path baked into the .jmx must be
    computed relative to wherever that .jmx will actually live (`start_dir`),
    not relative to REPO_ROOT.
    """
    return os.path.relpath(target, start=start_dir).replace(os.sep, "/")


def _http_sampler(recorded_dir_rel: str = "queries/2-converted", body: str | None = None, name: str = "XMLA Execute") -> str:
    """One XMLA Execute POST. Default body: the envelope file named by the
    CSV Data Set's ${queryfile} (loaded at run time via __FileToString).
    With `body`, the envelope text is written INTO the .jmx instead -- one
    sampler per query, like AtScale's TPC-DS benchmark plan, and no
    machine-specific path in the plan."""
    if body is None:
        body = f"${{__FileToString({recorded_dir_rel}/${{queryfile}},,)}}"
    return f"""
        <HTTPSamplerProxy guiclass="HttpTestSampleGui" testclass="HTTPSamplerProxy" testname="{escape(name)}" enabled="true">
          <boolProp name="HTTPSampler.postBodyRaw">true</boolProp>
          <elementProp name="HTTPsampler.Arguments" elementType="Arguments">
            <collectionProp name="Arguments.arguments">
              <elementProp name="" elementType="HTTPArgument">
                <boolProp name="HTTPArgument.always_encode">false</boolProp>
                <stringProp name="Argument.value">{escape(body)}</stringProp>
                <stringProp name="Argument.metadata">=</stringProp>
              </elementProp>
            </collectionProp>
          </elementProp>
          <stringProp name="HTTPSampler.domain"></stringProp>
          <stringProp name="HTTPSampler.port"></stringProp>
          <stringProp name="HTTPSampler.protocol"></stringProp>
          <stringProp name="HTTPSampler.path">${{XMLA_ENDPOINT}}</stringProp>
          <stringProp name="HTTPSampler.method">POST</stringProp>
          <boolProp name="HTTPSampler.follow_redirects">true</boolProp>
          <boolProp name="HTTPSampler.auto_redirects">false</boolProp>
          <boolProp name="HTTPSampler.use_keepalive">true</boolProp>
          <boolProp name="HTTPSampler.DO_MULTIPART_POST">false</boolProp>
          <stringProp name="HTTPSampler.embedded_url_re"></stringProp>
          <stringProp name="HTTPSampler.connect_timeout"></stringProp>
          <stringProp name="HTTPSampler.response_timeout">${{QueryTimeoutMs}}</stringProp>
        </HTTPSamplerProxy>
        <hashTree>
{_gaussian_timer_placeholder()}
{_response_assertions()}
{_query_id_extractor()}
        </hashTree>"""


def _jdbc_sampler(query: str, name: str) -> str:
    """One SQL query on the JDBC pool, with the statement written into the .jmx.

    "Count Records" reads every row of the result, like a BI client does, but
    keeps only the row count, so 100 users do not hold 100 result sets in the
    JMeter heap. A JDBC error marks the sample as failed by itself, so no
    assertion is needed. The PostgreSQL wire protocol returns no AtScale query
    id: these samples join the AtScale diagnostics by time window only."""
    return f"""
        <JDBCSampler guiclass="TestBeanGUI" testclass="JDBCSampler" testname="{escape(name)}" enabled="true">
          <stringProp name="dataSource">{JDBC_POOL}</stringProp>
          <stringProp name="query">{escape(query)}</stringProp>
          <stringProp name="queryArguments"></stringProp>
          <stringProp name="queryArgumentsTypes"></stringProp>
          <stringProp name="queryTimeout">${{QueryTimeoutSec}}</stringProp>
          <stringProp name="queryType">Select Statement</stringProp>
          <stringProp name="resultSetHandler">Count Records</stringProp>
          <stringProp name="resultSetMaxRows"></stringProp>
          <stringProp name="resultVariable"></stringProp>
          <stringProp name="variableNames"></stringProp>
        </JDBCSampler>
        <hashTree>
__THINK_TIME__
        </hashTree>"""


def _jdbc_connection() -> str:
    """JDBC Connection Configuration for the AtScale PostgreSQL wire protocol endpoint.

    poolMax 0 gives every JMeter thread its own connection, like N users with
    N BI clients. keepAlive is off: a validation query would show up in the
    AtScale query log as user traffic. The values are JMeter properties, not
    User Defined Variables, because the pool is built when the test starts."""
    return f"""
      <JDBCDataSource guiclass="TestBeanGUI" testclass="JDBCDataSource" testname="AtScale SQL (PostgreSQL wire protocol)" enabled="true">
        <boolProp name="autocommit">true</boolProp>
        <stringProp name="checkQuery"></stringProp>
        <stringProp name="connectionAge">5000</stringProp>
        <stringProp name="connectionProperties"></stringProp>
        <stringProp name="dataSource">{JDBC_POOL}</stringProp>
        <stringProp name="dbUrl">${{__P(SQL_ENDPOINT,)}}</stringProp>
        <stringProp name="driver">org.postgresql.Driver</stringProp>
        <stringProp name="initQuery"></stringProp>
        <boolProp name="keepAlive">false</boolProp>
        <stringProp name="password">${{__P(SQL_PAT,)}}</stringProp>
        <stringProp name="poolMax">0</stringProp>
        <boolProp name="preinit">false</boolProp>
        <stringProp name="timeout">60000</stringProp>
        <stringProp name="transactionIsolation">DEFAULT</stringProp>
        <stringProp name="trimInterval">60000</stringProp>
        <stringProp name="username">${{__P(SQL_USER,)}}</stringProp>
      </JDBCDataSource>
      <hashTree/>"""


def _query_id_extractor() -> str:
    return """
          <RegexExtractor guiclass="RegexExtractorGui" testclass="RegexExtractor" testname="Extract AtScale queryId" enabled="true">
            <stringProp name="RegexExtractor.useHeaders">false</stringProp>
            <stringProp name="RegexExtractor.refname">atscale_query_id</stringProp>
            <stringProp name="RegexExtractor.regex">&lt;[\\w]*:?queryId[^&gt;]*&gt;([0-9a-fA-F-]{36})&lt;</stringProp>
            <stringProp name="RegexExtractor.template">$1$</stringProp>
            <stringProp name="RegexExtractor.default">NOTFOUND</stringProp>
            <stringProp name="RegexExtractor.match_number">1</stringProp>
          </RegexExtractor>
          <hashTree/>"""


def _think_time_timer(think_min: float, think_max: float) -> str:
    """Uniform Random Timer scoped to the XMLA Execute sampler: the thread
    pauses a uniform-random think_min..think_max seconds before each request.

    Why: N users with NO timer is N queries permanently in flight -- a stress
    ceiling, not a workload. Real Excel / Power BI users pause between
    actions; by Little's law the queue depth is roughly N * S / (S + T) for
    mean response time S and mean think time T, so 100 users at S=2s with
    T=5.5s (the 3-8s default) keep ~27 requests in flight, not 100.

    JMeter timers run BEFORE the sampler they're attached to, so the pause
    also precedes a thread's very first request (a natural stagger on top of
    the ramp-up) -- and since a thread blocks on its response anyway, "pause
    after each result before the next query" is exactly what this yields.
    Returns "" for think_max <= 0: no timer, back-to-back (stress mode).
    """
    if think_max <= 0:
        return ""
    if think_min > think_max:
        raise SystemExit(f"--think-time: min {think_min:g} > max {think_max:g}")
    if think_min == think_max:
        # Fixed pause -- the pacing AtScale's internal TPC-DS benchmark plan
        # uses (a 750 ms Constant Timer before every query). Not user think
        # time: with multi-second queries nearly every thread stays in
        # flight, so this measures the engine at ~N concurrent queries.
        return f"""
          <ConstantTimer guiclass="ConstantTimerGui" testclass="ConstantTimer" testname="Think Time {think_min:g}s (constant)" enabled="true">
            <stringProp name="ConstantTimer.delay">{think_min * 1000:.0f}</stringProp>
          </ConstantTimer>
          <hashTree/>"""
    return f"""
          <UniformRandomTimer guiclass="UniformRandomTimerGui" testclass="UniformRandomTimer" testname="Think Time {think_min:g}-{think_max:g}s" enabled="true">
            <stringProp name="ConstantTimer.delay">{think_min * 1000:.0f}</stringProp>
            <stringProp name="RandomTimer.range">{(think_max - think_min) * 1000:.1f}</stringProp>
          </UniformRandomTimer>
          <hashTree/>"""


def _parse_ramp_up(value: str) -> int | str:
    """--ramp-up: an integer number of seconds, or the literal 'threads'."""
    if value.strip().lower() == "threads":
        return "threads"
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--ramp-up must be an integer or 'threads', got {value!r}")


def _think_time_label(think_min: float, think_max: float) -> str:
    # Lands in the thread-group name, so results.jtl's threadName records the
    # pacing that actually ran (build-report.py reads it back from there).
    if think_max <= 0:
        return "no think time"
    if think_min == think_max:
        return f"think {think_min:g}s"
    return f"think {think_min:g}-{think_max:g}s"


def _gaussian_timer_placeholder() -> str:
    # Replaced per-stage by _http_sampler callers via str.replace; kept as a
    # separate function so _http_sampler's template stays readable.
    return "__THINK_TIME__"


def _response_assertions() -> str:
    return """
          <ResponseAssertion guiclass="AssertionGui" testclass="ResponseAssertion" testname="HTTP 200" enabled="true">
            <collectionProp name="Asserion.test_strings">
              <stringProp name="1">200</stringProp>
            </collectionProp>
            <stringProp name="Assertion.custom_message"></stringProp>
            <stringProp name="Assertion.test_field">Assertion.response_code</stringProp>
            <boolProp name="Assertion.assume_success">false</boolProp>
            <intProp name="Assertion.test_type">8</intProp>
          </ResponseAssertion>
          <hashTree/>
          <ResponseAssertion guiclass="AssertionGui" testclass="ResponseAssertion" testname="No SOAP Fault" enabled="true">
            <collectionProp name="Asserion.test_strings">
              <stringProp name="1">soap:Fault</stringProp>
              <stringProp name="2">faultcode</stringProp>
            </collectionProp>
            <stringProp name="Assertion.custom_message"></stringProp>
            <stringProp name="Assertion.test_field">Assertion.response_data</stringProp>
            <boolProp name="Assertion.assume_success">false</boolProp>
            <intProp name="Assertion.test_type">6</intProp>
          </ResponseAssertion>
          <hashTree/>"""


def _thread_group(stage: dict, recorded_dir_rel: str, csv_filename: str, tagged: bool = False) -> str:
    name = f"{stage['stage']} - {stage['purpose']}"[:120]
    target_level = stage["users_max"]
    ramp_up = stage["ramp_up_sec"]
    hold = stage["hold_sec"]
    think_min = float(stage["think_min_sec"])
    think_max = float(stage["think_max_sec"])

    sampler_name = TAGGED_CSV_SAMPLER_NAME if tagged else CSV_SAMPLER_NAME
    sampler_block = _http_sampler(recorded_dir_rel, name=sampler_name).replace("__THINK_TIME__", _think_time_timer(think_min, think_max))

    return f"""
      <com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroup guiclass="com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroupGui" testclass="com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroup" testname="{escape(name)}" enabled="true">
        <stringProp name="ThreadGroup.on_sample_error">continue</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="com.blazemeter.jmeter.control.VirtualUserController"/>
        <stringProp name="TargetLevel">{target_level}</stringProp>
        <stringProp name="RampUp">{ramp_up}</stringProp>
        <stringProp name="Steps"></stringProp>
        <stringProp name="Hold">{hold}</stringProp>
        <stringProp name="LogFilename"></stringProp>
        <stringProp name="Iterations">0</stringProp>
        <stringProp name="Unit">S</stringProp>
      </com.blazemeter.jmeter.threads.concurrency.ConcurrencyThreadGroup>
      <hashTree>
{_csv_data_set(csv_filename, tagged=tagged)}
{sampler_block}
      </hashTree>"""


def _udv(name: str, value: str, desc: str = "") -> str:
    d = f"\n            <stringProp name=\"Argument.desc\">{escape(desc)}</stringProp>" if desc else ""
    return f"""
          <elementProp name="{escape(name)}" elementType="Argument">
            <stringProp name="Argument.name">{escape(name)}</stringProp>
            <stringProp name="Argument.value">{escape(value)}</stringProp>{d}
            <stringProp name="Argument.metadata">=</stringProp>
          </elementProp>"""


def _listener(guiclass: str, name: str, *, enabled: bool = True, filename: str = "") -> str:
    """A JMeter listener (ResultCollector) at test-plan level, with the same
    SampleSaveConfiguration AtScale's TPC-DS benchmark plan uses. GUI
    conveniences: View Results Tree shows each request/response while a
    plan runs from the GUI, Summary Report the per-label aggregate. With no
    filename they write nothing, so a headless run-test.sh/.bat run is
    unaffected (results.jtl still comes from -l)."""
    return f"""
      <ResultCollector guiclass="{guiclass}" testclass="ResultCollector" testname="{escape(name)}" enabled="{'true' if enabled else 'false'}">
        <boolProp name="ResultCollector.error_logging">false</boolProp>
        <objProp>
          <name>saveConfig</name>
          <value class="SampleSaveConfiguration">
            <time>true</time>
            <latency>true</latency>
            <timestamp>true</timestamp>
            <success>true</success>
            <label>true</label>
            <code>true</code>
            <message>true</message>
            <threadName>true</threadName>
            <dataType>true</dataType>
            <encoding>false</encoding>
            <assertions>true</assertions>
            <subresults>true</subresults>
            <responseData>false</responseData>
            <samplerData>false</samplerData>
            <xml>false</xml>
            <fieldNames>true</fieldNames>
            <responseHeaders>false</responseHeaders>
            <requestHeaders>false</requestHeaders>
            <responseDataOnError>false</responseDataOnError>
            <saveAssertionResultsFailureMessage>true</saveAssertionResultsFailureMessage>
            <assertionsResultsToSave>0</assertionsResultsToSave>
            <bytes>true</bytes>
            <sentBytes>true</sentBytes>
            <threadCounts>true</threadCounts>
            <idleTime>true</idleTime>
            <connectTime>true</connectTime>
          </value>
        </objProp>
        <stringProp name="filename">{escape(filename)}</stringProp>
      </ResultCollector>
      <hashTree/>"""


def _wrap_test_plan(thread_groups_xml: str, extra_udvs: list[tuple[str, str, str]] = (), *, with_jdbc: bool = False) -> str:
    header_manager = _header_manager(
        "SOAP headers",
        {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": SOAP_ACTION_EXECUTE,
        },
    )
    listeners = _listener("ViewResultsFullVisualizer", "View Results Tree") + _listener("SummaryReport", "Summary Report")
    udvs = _udv("XMLA_ENDPOINT", "${__P(XMLA_ENDPOINT,)}", "XMLA URL incl. token -- run-test.sh/.bat pass it from config/.env")
    # A query that runs longer fails with a timeout instead of blocking its user for the rest of the run.
    udvs += _udv("QueryTimeoutSec", f"${{__P(QueryTimeoutSec,{DEFAULT_QUERY_TIMEOUT_SEC})}}", "Seconds before a query fails with a timeout (SQL queryTimeout); override with -JQueryTimeoutSec=N")
    udvs += _udv("QueryTimeoutMs", f"${{__jexl3(${{__P(QueryTimeoutSec,{DEFAULT_QUERY_TIMEOUT_SEC})}} * 1000)}}", "The same timeout in ms (XMLA response timeout), computed from QueryTimeoutSec")
    udvs += "".join(_udv(n, v, d) for n, v, d in extra_udvs)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan version="1.2" properties="5.0" jmeter="5.6.3">
  <hashTree>
    <TestPlan guiclass="TestPlanGui" testclass="TestPlan" testname="AtScale XMLA Concurrency Test" enabled="true">
      <stringProp name="TestPlan.comments">Generated by scripts/3-generate/generate-jmx.py -- do not hand-edit.</stringProp>
      <boolProp name="TestPlan.functional_mode">false</boolProp>
      <boolProp name="TestPlan.tearDown_on_shutdown">true</boolProp>
      <boolProp name="TestPlan.serialize_threadgroups">false</boolProp>
      <elementProp name="TestPlan.user_defined_variables" elementType="Arguments" guiclass="ArgumentsPanel" testclass="Arguments" testname="User Defined Variables" enabled="true">
        <collectionProp name="Arguments.arguments">{udvs}
        </collectionProp>
      </elementProp>
      <stringProp name="TestPlan.user_define_classpath"></stringProp>
    </TestPlan>
    <hashTree>
{header_manager}{_jdbc_connection() if with_jdbc else ""}
{thread_groups_xml}
{listeners}
    </hashTree>
  </hashTree>
</jmeterTestPlan>
"""


def render_jmx(stages: list[dict], recorded_dir_rel: str, csv_filename: str, tagged: bool = False) -> str:
    thread_groups = "\n".join(_thread_group(s, recorded_dir_rel, csv_filename, tagged) for s in stages)
    return _wrap_test_plan(thread_groups)


def _standard_thread_group(name: str, threads: int, loops: int, ramp_up_sec: int, csv_filename: str, share_mode: str, recorded_dir_rel: str, think_min: float = 0.0, think_max: float = 0.0, tagged: bool = False) -> str:
    """A plain core JMeter ThreadGroup + LoopController -- no bzm plugin needed.

    Each thread is inherently synchronous already: a JMeter sampler blocks
    until its response arrives before the thread moves to its next loop
    iteration, so "one query at a time per user, next only after the result"
    is the default behavior here, not something extra to configure. Pacing
    between those requests is the think-time timer (see _think_time_timer);
    with think_max == 0 no timer is added and a thread fires its next
    iteration immediately on response -- every thread permanently in flight.

    share_mode "shareMode.thread" gives each thread its own independent
    position in csv_filename, so with loops == the file's row count, every
    thread reads every row exactly once ("fire all queries" per user).
    share_mode "shareMode.group" shares one position across all threads in
    the group instead (used by the plain N-users-x-M-queries loopcount mode,
    where "which of the N threads gets which query" doesn't matter).
    """
    sampler_name = TAGGED_CSV_SAMPLER_NAME if tagged else CSV_SAMPLER_NAME
    sampler_block = _http_sampler(recorded_dir_rel, name=sampler_name).replace("__THINK_TIME__", _think_time_timer(think_min, think_max))
    return f"""
      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="{escape(name)}" enabled="true">
        <stringProp name="ThreadGroup.on_sample_error">continue</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController" guiclass="LoopControlPanel" testclass="LoopController" testname="Loop Controller" enabled="true">
          <boolProp name="LoopController.continue_forever">false</boolProp>
          <stringProp name="LoopController.loops">{loops}</stringProp>
        </elementProp>
        <stringProp name="ThreadGroup.num_threads">{threads}</stringProp>
        <stringProp name="ThreadGroup.ramp_time">{ramp_up_sec}</stringProp>
        <boolProp name="ThreadGroup.scheduler">false</boolProp>
        <stringProp name="ThreadGroup.duration"></stringProp>
        <stringProp name="ThreadGroup.delay"></stringProp>
        <boolProp name="ThreadGroup.same_user_on_next_iteration">true</boolProp>
      </ThreadGroup>
      <hashTree>
{_csv_data_set(csv_filename, share_mode, tagged)}
{sampler_block}
      </hashTree>"""


def render_jmx_loopcount(threads: int, loops: int, ramp_up_sec: int, stage_id: str = "loadtest", csv_filename: str = "queries/3-ready/jmeter/query-selection.csv", share_mode: str = "shareMode.group", recorded_dir_rel: str = "queries/2-converted", think_min: float = 0.0, think_max: float = 0.0, cycles: int = 1, tagged: bool = False) -> str:
    # Keep the "<stage_id> - <description>" shape build-report.py's threadName
    # split relies on (see load_jtl_samples) -- JMeter appends " N-M" per
    # thread after this, so splitting on the first " - " must still land on
    # a stable stage_id shared by every thread regardless of that suffix.
    if cycles > 1:
        # `loops` is queries per cycle here; the thread repeats the whole
        # fixed sequence `cycles` times (TPC-DS plan's NumberOfLoops).
        total_loops = loops * cycles
        desc = f"{threads} users x {loops} queries x {cycles} cycles each ({threads * total_loops} total)"
    else:
        total_loops = loops
        desc = f"{threads} users x {loops} queries each ({threads * loops} total)"
    name = f"{stage_id} - {desc}, {_think_time_label(think_min, think_max)}"
    return _wrap_test_plan(_standard_thread_group(name, threads, total_loops, ramp_up_sec, csv_filename, share_mode, recorded_dir_rel, think_min, think_max, tagged))


STATEMENT_RE = re.compile(r"<Statement>(.*?)</Statement>", re.S)


def _inline_envelope(xml_text: str, model: str, suffix: str = "") -> str:
    """Turn a recorded envelope into a JMeter-variable-driven one: Catalog ->
    ${CatalogName}, DAX Cube -> ${ModelName}, MDX `FROM [model]` -> `FROM
    [${ModelName}]`. Everything else (the statement, Format, AxisFormat)
    stays exactly as recorded, so the plan is the same query under a
    switchable catalog/model -- editable in the JMeter GUI's User Defined
    Variables, or via -JCatalogName/-JModelName (run-test.sh/.bat pass
    ATSCALE_SCHEMA/ATSCALE_TABLE from config/.env). suffix "_2" uses the
    variables of target 2 (CatalogName_2/ModelName_2) of a multi-target plan,
    wrapped in __escapeXml: JMeter puts a variable into the SOAP body as it
    is, and a name such as "R&D" would break the XML. One-target plans keep
    the bare ${CatalogName}/${ModelName} they always had."""
    if suffix:
        catalog_var = f"${{__escapeXml(${{CatalogName{suffix}}})}}"
        model_var = f"${{__escapeXml(${{ModelName{suffix}}})}}"
    else:
        catalog_var, model_var = "${CatalogName}", "${ModelName}"
    text = re.sub(r"<Catalog>[^<]*</Catalog>", lambda _m: f"<Catalog>{catalog_var}</Catalog>", xml_text)
    text = re.sub(r"<Cube>[^<]*</Cube>", lambda _m: f"<Cube>{model_var}</Cube>", text)
    if model:
        text = re.sub(rf"FROM\s*\[{re.escape(model)}\]", lambda _m: f"FROM [{model_var}]", text, flags=re.I)
    return text


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _inline_sql(sql_text: str, model: str, catalog: str, suffix: str = "") -> str:
    """SQL statement with the quoted catalog (schema) and model (table) names
    replaced by "${CatalogName}" and "${ModelName}", the SQL counterpart of
    _inline_envelope. Over the PostgreSQL wire protocol AtScale shows a
    catalog as a schema and a model as a table, e.g.
    "Sales Insights - SF"."Internet Sales"."""
    text = sql_text
    for name, var in ((model, f"${{ModelName{suffix}}}"), (catalog, f"${{CatalogName{suffix}}}")):
        if name:
            text = text.replace(_quoted(name), f'"{var}"')
    return text


def _fn_arg(value: str) -> str:
    """A value as a JMeter function argument: commas escaped."""
    return value.replace("\\", "\\\\").replace(",", "\\,")


def target_udvs(targets: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """CatalogName_N/ModelName_N variables, one pair per target."""
    udvs = []
    for i, (catalog, model) in enumerate(targets, 1):
        udvs.append((f"CatalogName_{i}", f"${{__P(CatalogName_{i},{_fn_arg(catalog)})}}",
                     f"Target {i}: XMLA Catalog for the queries logged on catalog {catalog!r}, model {model!r}"))
        udvs.append((f"ModelName_{i}", f"${{__P(ModelName_{i},{_fn_arg(model)})}}",
                     f"Target {i}: cube/model (MDX FROM [..] and DAX Cube) for the queries logged on catalog {catalog!r}, model {model!r}"))
    return udvs


def render_jmx_inline(queries: list[dict], *, stage_id: str, threads: int, cycles: int, ramp_up_sec: int | str, think_min: float, think_max: float, catalog_default: str, model_default: str, label_default: str, targets: list[tuple[str, str]] | None = None) -> str:
    """One HTTP sampler per recorded query with the SOAP body written into
    the .jmx -- the shape of AtScale's internal TPC-DS benchmark plan
    (one JDBC sampler per query, each with its own timer), on XMLA. Every
    thread runs all samplers in order, NumberOfLoops times. No CSV Data
    Set and no __FileToString, so the plan has no machine-specific path;
    the JMeter HTML dashboard gets per-query rows because each sampler
    has its own label.

    ramp_up_sec is either a number of seconds or the string "threads":
    one second per user, i.e. the ThreadGroup's Ramp-up field is literally
    ${NumberOfThreads}, so the ramp follows the user count (including a
    -JNumberOfThreads override) and the plan has no RampUpSeconds UDV. It
    can't be a User Defined Variable defaulting to ${NumberOfThreads} --
    variables inside one UDV element don't see each other, so a
    ${__P(RampUpSeconds,${NumberOfThreads})} UDV resolves to 0 (checked with
    JMeter 5.6, ramp-up=0 in the log); on the ThreadGroup any expression
    resolves fine. The plain ${NumberOfThreads} is what shows in the GUI's
    Ramp-up field, which is why it's preferred over a property fallback.

    targets: the set's (catalog, model) pairs (targets_of). With more than
    one, each query uses its own target's CatalogName_N/ModelName_N pair and
    catalog_default/model_default are not used."""
    n = len(queries)
    timer = _think_time_timer(think_min, think_max)
    multi = bool(targets) and len(targets) > 1
    number = {t: i for i, t in enumerate(targets or [], 1)}
    samplers = []
    for i, q in enumerate(queries, 1):
        sfx = f"_{number[(q['catalog'], q['model'])]}" if multi else ""
        name = (f"Q{i:02d} {q['language']} {q['source_id'][:8] or q['filename']} - Label: ${{Label}} - Catalog: ${{CatalogName{sfx}}}"
                f" - Model: ${{ModelName{sfx}}} - Threads: ${{NumberOfThreads}} - Loops: ${{NumberOfLoops}}")
        if q["language"] == "SQL":
            sampler = _jdbc_sampler(_inline_sql(q["body"], q["model"], q["catalog"], sfx), name)
        else:
            sampler = _http_sampler(body=_inline_envelope(q["body"], q["model"], sfx), name=name)
        samplers.append(sampler.replace("__THINK_TIME__", timer))
    ramp_follows_threads = ramp_up_sec == "threads"
    ramp_expr = "${NumberOfThreads}" if ramp_follows_threads else "${RampUpSeconds}"
    ramp_label = "ramp-up 1s/user" if ramp_follows_threads else f"ramp-up {ramp_up_sec}s"
    group_name = f"{stage_id} - NumberOfThreads users x {n} queries inline x NumberOfLoops cycles, {_think_time_label(think_min, think_max)}, {ramp_label}"
    thread_group = f"""
      <ThreadGroup guiclass="ThreadGroupGui" testclass="ThreadGroup" testname="{escape(group_name)}" enabled="true">
        <stringProp name="ThreadGroup.on_sample_error">continue</stringProp>
        <elementProp name="ThreadGroup.main_controller" elementType="LoopController" guiclass="LoopControlPanel" testclass="LoopController" testname="Loop Controller" enabled="true">
          <boolProp name="LoopController.continue_forever">false</boolProp>
          <stringProp name="LoopController.loops">${{NumberOfLoops}}</stringProp>
        </elementProp>
        <stringProp name="ThreadGroup.num_threads">${{NumberOfThreads}}</stringProp>
        <stringProp name="ThreadGroup.ramp_time">{ramp_expr}</stringProp>
        <boolProp name="ThreadGroup.scheduler">false</boolProp>
        <stringProp name="ThreadGroup.duration"></stringProp>
        <stringProp name="ThreadGroup.delay"></stringProp>
        <boolProp name="ThreadGroup.same_user_on_next_iteration">true</boolProp>
      </ThreadGroup>
      <hashTree>
{"".join(samplers)}
      </hashTree>"""
    if multi:
        udvs = target_udvs(targets)
    else:
        udvs = [
            ("CatalogName", f"${{__P(CatalogName,{catalog_default})}}", "XMLA Catalog property (branch-qualified catalog NAME, e.g. AtScaleModels_main) -- run-test.sh/.bat pass ATSCALE_SCHEMA from config/.env"),
            ("ModelName", f"${{__P(ModelName,{model_default})}}", "Cube/model the queries run against (MDX FROM [..] and DAX Cube) -- run-test.sh/.bat pass ATSCALE_TABLE from config/.env"),
        ]
    udvs += [
        ("NumberOfThreads", f"${{__P(NumberOfThreads,{threads})}}", "Concurrent users"),
        ("NumberOfLoops", f"${{__P(NumberOfLoops,{cycles})}}", "How many times each user runs the whole query sequence"),
    ]
    if not ramp_follows_threads:
        udvs.append(("RampUpSeconds", f"${{__P(RampUpSeconds,{ramp_up_sec})}}", "Seconds to start all users"))
    udvs.append(("Label", f"${{__P(Label,{label_default})}}", "Free-text run label, lands in every sampler name"))
    return _wrap_test_plan(thread_group, udvs, with_jdbc=any(q["language"] == "SQL" for q in queries))


def load_recorded_envelopes(recorded_dir: Path) -> list[dict]:
    """Every converted request of the set: XMLA envelopes (.xml) and SQL statements (.sql)."""
    rows = []
    for request_file in _request_files(recorded_dir):
        meta = _meta_for(request_file)
        body = request_file.read_text()
        if request_file.suffix == ".sql":
            language = "SQL"
        else:
            language = (meta.get("language") or ("DAX" if "<Cube>" in body else "MDX")).upper()
        rows.append({
            "filename": request_file.name,
            "body": body,
            "language": language,
            "catalog": meta.get("xmla_catalog", ""),
            "model": meta.get("model", ""),
            "source_model": meta.get("source_model") or meta.get("model", ""),
            "source_id": meta.get("source_id", ""),
        })
    return rows


def parse_think_time(value: str) -> tuple[float, float]:
    """'3,8' -> (3.0, 8.0); '0' or '0,0' -> (0.0, 0.0) = no think time."""
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if len(parts) == 1:
        lo = hi = float(parts[0])
    elif len(parts) == 2:
        lo, hi = float(parts[0]), float(parts[1])
    else:
        raise SystemExit(f"--think-time expects MIN,MAX seconds (or a single 0), got {value!r}")
    if lo < 0 or hi < 0 or lo > hi:
        raise SystemExit(f"--think-time: need 0 <= MIN <= MAX, got {value!r}")
    return lo, hi


def _load_cache_flags():
    """add-cache-flags.py as a module (its file name has a hyphen)."""
    path = Path(__file__).resolve().parent / "add-cache-flags.py"
    spec = importlib.util.spec_from_file_location("add_cache_flags", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generate_all_stages(queries: list[dict], qs: "_paths.QuerySet", stages_csv: Path, *, catalog_default: str, model_default: str, label_default: str, targets: list[tuple[str, str]] | None = None) -> None:
    """One inline plan with cache/aggregate switches per stage row that has a plan_file."""
    flags = _load_cache_flags()
    defaults = {name: "true" for name, _props, _desc in flags.FLAGS}
    stages = [s for s in load_stages(stages_csv) if (s.get("plan_file") or "").strip()]
    if not stages:
        sys.exit(f"No row with a plan_file in {stages_csv}")
    qs.jmeter.mkdir(parents=True, exist_ok=True)
    for stage in stages:
        plan_file = stage["plan_file"].strip()
        if Path(plan_file).name != plan_file or not plan_file.endswith(".jmx"):
            sys.exit(f"{stages_csv}: plan_file {plan_file!r} must be a bare .jmx file name")
        plan = qs.jmeter / plan_file
        users = int(stage["users_max"])
        ramp = int(stage["ramp_up_sec"])
        think_min, think_max = float(stage["think_min_sec"]), float(stage["think_max_sec"])
        text = render_jmx_inline(
            queries, stage_id=stage["stage"], threads=users, cycles=1,
            ramp_up_sec="threads" if ramp == users else ramp,
            think_min=think_min, think_max=think_max,
            catalog_default=catalog_default, model_default=model_default, label_default=label_default,
            targets=targets,
        )
        text = flags.add_properties(flags.add_udvs(text, defaults))
        text = text.replace("-- do not hand-edit.", "-- do not hand-edit. Cache/aggregate flags added by scripts/3-generate/add-cache-flags.py.", 1)
        plan.write_text(text, encoding="utf-8")
        print(f"{stage['stage']}: {users} users x {len(queries)} queries, ramp-up {ramp}s, {_think_time_label(think_min, think_max)} -> {plan.relative_to(REPO_ROOT)}")
    print(f"Set {qs.name}: {len(stages)} plan(s), {_defaults_desc(catalog_default, model_default, targets)}")


def _defaults_desc(catalog_default: str, model_default: str, targets: list[tuple[str, str]] | None) -> str:
    if targets and len(targets) > 1:
        return f"{len(targets)} targets: " + ", ".join(f"CatalogName_{i}={c} ModelName_{i}={m}" for i, (c, m) in enumerate(targets, 1))
    return f"CatalogName={catalog_default} ModelName={model_default}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=None, help="Shuffle seed for query-selection.csv (default: random)")
    parser.add_argument("--mode", choices=["all-queries", "loopcount", "ramp", "inline"], default="all-queries", help="'all-queries' (default): --threads users, each firing every recorded query once, in order, sequentially. 'inline': same sequence, but one HTTP sampler per query with the SOAP body inside the .jmx and CatalogName/ModelName/NumberOfThreads/NumberOfLoops as JMeter variables (TPC-DS benchmark plan shape; no machine-specific path). 'loopcount': --threads x --loops of one weighted-random query each. 'ramp': stages.csv-driven Concurrency Thread Groups (multi-stage schedule, needs the bzm Custom Thread Groups plugin -- not the current focus, see README).")
    parser.add_argument("--catalog-default", default=None, help="[inline mode] default for the CatalogName variable baked into the plan (default: ATSCALE_SCHEMA from config/.env). Overridable at run time with -JCatalogName or in the JMeter GUI.")
    parser.add_argument("--model-default", default=None, help="[inline mode] default for the ModelName variable (default: ATSCALE_TABLE from config/.env, else the recorded queries' original model).")
    parser.add_argument("--label-default", default="InteractiveRun", help="[inline mode] default for the Label variable")
    parser.add_argument("--set", dest="query_set", default=None, help="Query set: reads queries/2-converted/<set>/, writes queries/3-ready/jmeter/<set>/ (default: QUERY_SET from config/.env)")
    parser.add_argument("--all-stages", action="store_true", help="Build one inline plan (with cache/aggregate switches) per --stages-csv row that has a plan_file. Ignores --mode/--threads/--ramp-up/--think-time/--stage-id/--out.")
    parser.add_argument("--stages-csv", type=Path, default=None, help="Stage rows: for --all-stages (default scripts/defaults/stages-loadtest-allqueries.csv) or ramp mode (required there)")
    parser.add_argument("--threads", type=int, default=100, help="[loopcount/all-queries mode] concurrent users")
    parser.add_argument("--loops", type=int, default=2, help="[loopcount mode] queries per user (threads x loops = total queries)")
    parser.add_argument("--ramp-up", type=_parse_ramp_up, default=20, metavar="SECONDS|threads", help="seconds to start all threads (default 20), or 'threads' for one second per user -- the ThreadGroup's ramp-up is then ${NumberOfThreads}, so it follows a -JNumberOfThreads override too (the committed loadtest-* plans use this; a plan with a fixed ramp needs --ramp-up N)")
    parser.add_argument("--stage-id", default="loadtest", help="[loopcount/all-queries mode] stage id used in results.jtl's threadName -- must match the 'stage' column of the --stages-csv you pass to build-report.py")
    parser.add_argument("--think-time", default="3,8", metavar="MIN,MAX", help="[loopcount/all-queries mode] seconds each user pauses before every query, uniform-random in MIN..MAX (default 3,8 -- an Excel pivot drag / Power BI slicer click every few seconds). Pass 0 for none: every user permanently in flight (pure stress; what smoketest.jmx uses).")
    parser.add_argument("--cycles", type=int, default=1, help="[all-queries mode] how many times each user repeats the whole fixed query sequence (default 1; the TPC-DS benchmark plan's NumberOfLoops)")
    parser.add_argument("--recorded-dir", type=Path, default=None, help="Absolute queries/2-converted path to bake into the .jmx (default: this repo's). Use it to generate a plan for another machine, e.g. the customer's Windows path -- JMeter's __FileToString needs the path as seen from where the plan RUNS.")
    parser.add_argument("--reuse-selection", type=Path, default=None, help="[all-queries / loopcount mode] existing query-selection CSV to keep/copy for this plan instead of scanning queries/2-converted/ (keeps another machine's envelope filenames; needs --recorded-dir too). Skips the manifest rewrite.")
    parser.add_argument("--out", type=Path, default=None, help=f"Where to write the .jmx (default: queries/3-ready/jmeter/<set>/{DEFAULT_PLAN_NAME}; a bare file name goes into that folder)")
    args = parser.parse_args()

    _env.load_env()
    qs = _paths.query_set(args.query_set)
    if args.out is None:
        args.out = qs.jmeter / DEFAULT_PLAN_NAME
    elif args.out.parent == Path("."):
        args.out = qs.jmeter / args.out
    if args.all_stages:
        args.mode, args.reuse_selection = "inline", None

    if args.reuse_selection is not None:
        if args.mode not in ("all-queries", "loopcount"):
            sys.exit("--reuse-selection only applies to --mode all-queries / loopcount")
        if args.recorded_dir is None:
            sys.exit("--reuse-selection needs --recorded-dir: the reused filenames only exist under the machine that converted them")
        with args.reuse_selection.open(newline="") as f:
            rows = [{"filename": r["queryfile"]} for r in csv.DictReader(f) if r.get("queryfile")]
        if not rows:
            sys.exit(f"No queryfile rows in {args.reuse_selection}")
    else:
        rows = scan_recorded_queries(qs.converted)
        n_sql = sum(1 for r in rows if r["filename"].endswith(".sql"))
        if n_sql and args.mode != "inline":
            sys.exit(f"{qs.converted} has {n_sql} SQL quer{'y' if n_sql == 1 else 'ies'}. "
                     "SQL runs only in --mode inline or with --all-stages.")
        if not rows:
            print(
                f"No recorded queries found in {qs.converted}. Run scripts/2-convert/convert-queries.py --set {qs.name} first.",
                file=sys.stderr,
            )
            sys.exit(1)
        write_manifest(rows, qs.jmeter / "query-manifest.csv", tagged=len(targets_of(rows)) > 1)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    # Every relative path baked into the .jmx must be relative to wherever
    # this .jmx actually lands (args.out.parent), not REPO_ROOT -- see
    # _relpath's docstring. Recompute per --out so a custom --out (e.g. the
    # README's smoketest example) still resolves correctly.
    out_dir = args.out.parent
    # NOT _relpath here: empirically (confirmed live, 2026-09-19), JMeter's
    # __FileToString function resolves relative paths against JMeter's own
    # working directory/install location, not the loaded .jmx's directory --
    # unlike CSVDataSet, which does use the .jmx's directory via FileServer's
    # base and is correctly handled by _relpath above. Since the JMeter
    # install and this repo are on unrelated directory trees, only an
    # absolute path is reliable here.
    recorded_dir_rel = str(args.recorded_dir if args.recorded_dir is not None else qs.converted.resolve()).replace(os.sep, "/")
    think_min, think_max = parse_think_time(args.think_time)
    if args.cycles < 1:
        sys.exit("--cycles must be >= 1")
    pacing = f"{_think_time_label(think_min, think_max)} before each query"
    if args.ramp_up == "threads" and args.mode != "inline":
        args.ramp_up = args.threads  # only inline plans carry NumberOfThreads as a variable
    tagged = args.reuse_selection is None and len(targets_of(rows)) > 1
    if args.mode == "inline":
        queries = load_recorded_envelopes(qs.converted)
        targets = targets_of(queries)
        if len(targets) > 1:
            if args.catalog_default or args.model_default:
                print("NOTE: the set has several targets: --catalog-default/--model-default are ignored. "
                      "Each target gets its own CatalogName_N/ModelName_N defaults from the converted queries.", file=sys.stderr)
            catalog_default = model_default = ""
        else:
            # Defaults: the options, else config/.env, else the converted
            # queries' own catalog and model. ATSCALE_TABLE counts only when it
            # names one model ("catalog/model" -> its model part).
            set_catalog = targets[0][0] if targets else ""
            catalog_default = args.catalog_default or _env.os.environ.get("ATSCALE_SCHEMA", "") or set_catalog
            model_default = (args.model_default or _env.single_model(_env.os.environ.get("ATSCALE_TABLE", ""))
                             or next((q["source_model"] for q in queries if q["source_model"]), ""))
            if not catalog_default or not model_default:
                sys.exit("inline mode needs --catalog-default/--model-default (or ATSCALE_SCHEMA/ATSCALE_TABLE in config/.env)")
        if args.all_stages:
            generate_all_stages(queries, qs, args.stages_csv or LOADTEST_STAGES_CSV, catalog_default=catalog_default,
                                model_default=model_default, label_default=args.label_default, targets=targets)
            return
        args.out.write_text(render_jmx_inline(
            queries, stage_id=args.stage_id, threads=args.threads, cycles=args.cycles, ramp_up_sec=args.ramp_up,
            think_min=think_min, think_max=think_max, catalog_default=catalog_default, model_default=model_default, label_default=args.label_default,
            targets=targets,
        ))
        ramp_desc = "1s per user (follows NumberOfThreads)" if args.ramp_up == "threads" else f"{args.ramp_up}s"
        print(f"{len(queries)} queries inline, one sampler each; defaults NumberOfThreads={args.threads} NumberOfLoops={args.cycles} ramp-up {ramp_desc} {_defaults_desc(catalog_default, model_default, targets)}; {pacing} -> {args.out}")
        if len(targets) > 1:
            print("Override at run time with -JNumberOfThreads=.. -JCatalogName_N=.. -JModelName_N=.. (e.g. in JMETER_ARGS) or edit User Defined Variables in the JMeter GUI.")
        else:
            print("Override at run time with -JNumberOfThreads=.. -JCatalogName=.. -JModelName=.. (run-test.sh/.bat pass CatalogName/ModelName from config/.env) or edit User Defined Variables in the JMeter GUI.")
        return
    if args.mode == "loopcount":
        # A dedicated per-stage-id file, not the shared query-selection.csv --
        # otherwise a later generate-jmx.py run for a different test plan
        # (different queries/2-converted/ contents or weights) would silently
        # change what an already-generated loopcount .jmx replays at RUN
        # time, since the .jmx only stores the filename, not the content.
        loopcount_csv = qs.jmeter / f"query-selection-{args.stage_id}.csv"
        if args.reuse_selection is not None:
            # Keep an existing pool (another machine's envelope filenames)
            # instead of reshuffling from local queries/2-converted/.
            if args.reuse_selection.resolve() != loopcount_csv.resolve():
                loopcount_csv.write_bytes(args.reuse_selection.read_bytes())
            print(f"reusing {len(rows)} selection row(s) from {args.reuse_selection} -> {loopcount_csv}")
        else:
            write_selection_csv(rows, args.seed, loopcount_csv, tagged)
        args.out.write_text(
            render_jmx_loopcount(
                args.threads, args.loops, args.ramp_up, args.stage_id,
                csv_filename=_relpath(loopcount_csv, out_dir),
                recorded_dir_rel=recorded_dir_rel,
                think_min=think_min, think_max=think_max, tagged=tagged,
            )
        )
        print(f"{args.threads} users x {args.loops} queries ({args.threads * args.loops} total), {pacing} -> {args.out}")
        print(f'Reminder: build-report.py needs a --stages-csv with a "{args.stage_id}" row to report on this run.')
    elif args.mode == "all-queries":
        all_queries_csv = qs.jmeter / f"query-selection-all-{args.stage_id}.csv"
        n = write_all_queries_csv(rows, all_queries_csv, tagged)
        args.out.write_text(
            render_jmx_loopcount(
                args.threads, n, args.ramp_up, args.stage_id,
                csv_filename=_relpath(all_queries_csv, out_dir),
                share_mode="shareMode.thread",
                recorded_dir_rel=recorded_dir_rel,
                think_min=think_min, think_max=think_max,
                cycles=args.cycles, tagged=tagged,
            )
        )
        cyc = f" x {args.cycles} cycles" if args.cycles > 1 else ""
        print(f"{args.threads} users x all {n} recorded queries{cyc} each ({args.threads * n * args.cycles} total), {pacing}, ramp-up {args.ramp_up}s -> {args.out}")
        print(f'Reminder: build-report.py needs a --stages-csv with a "{args.stage_id}" row to report on this run.')
    else:
        selection_csv = qs.jmeter / "query-selection.csv"
        write_selection_csv(rows, args.seed, selection_csv, tagged)
        if args.stages_csv is None:
            parser.error("ramp mode needs --stages-csv (a stages file with ramp rows)")
        stages = load_stages(args.stages_csv)
        args.out.write_text(render_jmx(stages, recorded_dir_rel, _relpath(selection_csv, out_dir), tagged))
        print(f"{len(stages)} stage(s) -> {args.out}")


if __name__ == "__main__":
    main()
