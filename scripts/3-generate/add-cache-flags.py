#!/usr/bin/env python3
"""Add cache and aggregate switches to an inline-mode XMLA load-test plan.

Purpose
    Copy an existing inline plan (for example loadtest-10u-allqueries.jmx)
    to a new plan, keep its query order and sampler labels, and add three
    run-time flags that every XMLA Execute request sends in its PropertyList:

        QueryCacheFlag          -> <UseQueryCache> and <UseAggregateCache>
        UseAggregatesFlag       -> <UseAggregates>
        GenerateAggregatesFlag  -> <GenerateAggregates>

    Each flag is a JMeter property with a default, so a run can switch it with
    -JQueryCacheFlag=false etc. These are standard AtScale XMLA connection
    properties.

    SQL samplers (JDBC, PostgreSQL wire protocol) get two session settings
    instead, sent on the sampler's own connection right before each query,
    the way AtScale's TPC-DS benchmark plan does it over JDBC:

        QueryCacheFlag          -> set use_local_cache = <flag>
        GenerateAggregatesFlag  -> set create_aggregates = <flag>

    UseAggregatesFlag has no SQL session setting: a SQL query still uses
    existing aggregates when the flag is false. The SET statements run as
    JDBC PreProcessors with "Update Statement", because the PostgreSQL driver
    rejects a statement without a result set in "Select Statement" mode. A
    failed SET is logged in jmeter.log and does not fail the query sample.

Inputs
    --src      existing inline .jmx (the one you run today)
    --out      new .jmx to write (refuses to overwrite --src)
    --threads  default NumberOfThreads baked into the new plan
    --stage-id thread-group prefix; build-report.py groups results by it
    --cache-default / --use-aggs-default / --generate-aggs-default
               default flag values (true/false)

Output
    The new .jmx. If --src already has the flags, only the defaults, thread
    count and stage id change (safe to re-run).

Run
    python3 scripts/3-generate/add-cache-flags.py \
        --src queries/3-ready/jmeter/Internet_Sales_20261209/loadtest-10u-allqueries.jmx \
        --out queries/3-ready/jmeter/Internet_Sales_20261209/loadtest-1u-allqueries.jmx \
        --threads 1 --stage-id loadtest-1u

Why not generate-jmx.py: regenerating from queries/2-converted orders the
queries differently from existing plans, so Q01..Q40
would no longer mean the same query across 1u/10u/30u/50u/100u results.
"""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

FLAGS = (
    # (variable, XMLA properties it drives, description)
    ("QueryCacheFlag", ("UseQueryCache", "UseAggregateCache"),
     "true/false -- XMLA UseQueryCache and UseAggregateCache, SQL set use_local_cache. false = no result from the query cache or aggregate cache"),
    ("UseAggregatesFlag", ("UseAggregates",),
     "true/false -- XMLA UseAggregates (no SQL equivalent). false = every XMLA query goes to the warehouse tables"),
    ("GenerateAggregatesFlag", ("GenerateAggregates",),
     "true/false -- XMLA GenerateAggregates, SQL set create_aggregates. false = this run does not make AtScale build new aggregates"),
)
# Plans write the body line either with a "&#xd;" suffix or without one, and
# with LF or CRLF; the new property lines copy the indent and ending found.
# (variable, SQL session setting) for the JDBC samplers; see the module docstring.
SQL_SETTINGS = (("QueryCacheFlag", "use_local_cache"), ("GenerateAggregatesFlag", "create_aggregates"))
JDBC_SAMPLER_TREE = re.compile(r"(</JDBCSampler>\r?\n( *)<hashTree>\r?\n)")
# ${CatalogName} in one-target plans, ${__escapeXml(${CatalogName_N})} in
# multi-target plans (see generate-jmx.py _inline_envelope).
CATALOG_LINE = re.compile(r"^( *)(&lt;Catalog&gt;\$\{(?:CatalogName|__escapeXml\(\$\{CatalogName_\d+\}\))\}&lt;/Catalog&gt;)(&#xd;)?(\r?\n)", re.M)


def _bool(value: str) -> str:
    v = value.strip().lower()
    if v not in ("true", "false"):
        raise argparse.ArgumentTypeError(f"expected true or false, got {value!r}")
    return v


def _udv_block(name: str, default: str, desc: str, indent: str) -> str:
    return (
        f'{indent}<elementProp name="{name}" elementType="Argument">\n'
        f'{indent}  <stringProp name="Argument.name">{name}</stringProp>\n'
        f'{indent}  <stringProp name="Argument.value">${{__P({name},{default})}}</stringProp>\n'
        f'{indent}  <stringProp name="Argument.desc">{desc}</stringProp>\n'
        f'{indent}  <stringProp name="Argument.metadata">=</stringProp>\n'
        f'{indent}</elementProp>\n'
    )


def add_udvs(text: str, defaults: dict[str, str]) -> str:
    """Insert the flag variables after the Label variable, or reset their defaults."""
    for name, _props, _desc in FLAGS:
        text = re.sub(rf"\$\{{__P\({name},(true|false)\)\}}", f"${{__P({name},{defaults[name]})}}", text)
    if "QueryCacheFlag" in text:
        return text
    m = re.search(r'( *)<elementProp name="Label" elementType="Argument">.*?</elementProp>\n', text, re.S)
    if not m:
        sys.exit("No Label variable in the plan -- is this an inline-mode plan?")
    blocks = "".join(_udv_block(n, defaults[n], d, m.group(1)) for n, _p, d in FLAGS)
    return text[:m.end()] + blocks + text[m.end():]


def _sql_preprocessor(variable: str, setting: str, indent: str) -> str:
    return (
        f'{indent}  <JDBCPreProcessor guiclass="TestBeanGUI" testclass="JDBCPreProcessor" testname="SQL session: {setting}" enabled="true">\n'
        f'{indent}    <stringProp name="dataSource">atscale_sql</stringProp>\n'
        f'{indent}    <stringProp name="query">set {setting} = ${{{variable}}}</stringProp>\n'
        f'{indent}    <stringProp name="queryArguments"></stringProp>\n'
        f'{indent}    <stringProp name="queryArgumentsTypes"></stringProp>\n'
        f'{indent}    <stringProp name="queryTimeout"></stringProp>\n'
        f'{indent}    <stringProp name="queryType">Update Statement</stringProp>\n'
        f'{indent}    <stringProp name="resultSetHandler">Store as String</stringProp>\n'
        f'{indent}    <stringProp name="resultSetMaxRows"></stringProp>\n'
        f'{indent}    <stringProp name="resultVariable"></stringProp>\n'
        f'{indent}    <stringProp name="variableNames"></stringProp>\n'
        f'{indent}  </JDBCPreProcessor>\n'
        f'{indent}  <hashTree/>\n'
    )


def add_sql_settings(text: str) -> str:
    """Add the SQL session settings as PreProcessors to every JDBC sampler."""
    if "<JDBCSampler " not in text or "SQL session: use_local_cache" in text:
        return text
    def _insert(m: re.Match) -> str:
        return m.group(1) + "".join(_sql_preprocessor(v, st, m.group(2)) for v, st in SQL_SETTINGS)
    text, count = JDBC_SAMPLER_TREE.subn(_insert, text)
    if count != text.count("<JDBCSampler "):
        sys.exit(f"Added SQL session settings to {count} of {text.count('<JDBCSampler ')} JDBC samplers.")
    return text


def add_properties(text: str) -> str:
    """Add the switches to every request: XMLA properties after <Catalog>,
    SQL session settings before every JDBC sampler."""
    text = add_sql_settings(text)
    if "&lt;UseQueryCache&gt;" in text or "<HTTPSamplerProxy " not in text:
        return text  # XMLA flags already there, or a SQL-only plan with no XMLA request
    def _insert(m: re.Match) -> str:
        indent, cr, eol = m.group(1), m.group(3) or "", m.group(4)
        props = "".join(
            f"{indent}&lt;{prop}&gt;${{{name}}}&lt;/{prop}&gt;{cr}{eol}"
            for name, props_, _d in FLAGS for prop in props_
        )
        return m.group(0) + props

    text, count = CATALOG_LINE.subn(_insert, text)
    if count == 0:
        sys.exit("No <Catalog>${CatalogName}</Catalog> (or ${CatalogName_N}) line found in the request bodies.")
    return text


def set_threads_and_stage(text: str, threads: int, stage_id: str) -> str:
    text, n = re.subn(r"\$\{__P\(NumberOfThreads,\d+\)\}", f"${{__P(NumberOfThreads,{threads})}}", text)
    if n != 1:
        sys.exit(f"Expected one NumberOfThreads default, found {n}.")
    text, n = re.subn(r'(<ThreadGroup [^>]*testname=")[^" ]+( - )', rf"\g<1>{stage_id}\g<2>", text)
    if n != 1:
        sys.exit(f"Expected one ThreadGroup, found {n}.")
    return text


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--threads", type=int, required=True)
    p.add_argument("--stage-id", required=True)
    p.add_argument("--cache-default", type=_bool, default="true")
    p.add_argument("--use-aggs-default", type=_bool, default="true")
    p.add_argument("--generate-aggs-default", type=_bool, default="true")
    a = p.parse_args()

    if a.threads < 1:
        sys.exit("--threads must be >= 1")
    if a.out.resolve() == a.src.resolve():
        sys.exit("--out must differ from --src")
    defaults = {"QueryCacheFlag": a.cache_default, "UseAggregatesFlag": a.use_aggs_default,
                "GenerateAggregatesFlag": a.generate_aggs_default}

    text = a.src.read_text(encoding="utf-8")
    text = add_udvs(text, defaults)
    text = add_properties(text)
    text = set_threads_and_stage(text, a.threads, a.stage_id)
    if "add-cache-flags.py" not in text:
        text = text.replace("-- do not hand-edit.", f"-- do not hand-edit. Cache/aggregate flags added by scripts/3-generate/add-cache-flags.py from {a.src.name}.", 1)

    ET.fromstring(text.encode("utf-8"))  # fail before writing if the XML broke
    a.out.write_text(text, encoding="utf-8")
    print(f"{text.count('&lt;UseQueryCache&gt;')} XMLA and {text.count('<JDBCSampler ')} SQL requests with cache/aggregate flags, "
          f"NumberOfThreads={a.threads}, stage {a.stage_id} -> {a.out}")


if __name__ == "__main__":
    main()
