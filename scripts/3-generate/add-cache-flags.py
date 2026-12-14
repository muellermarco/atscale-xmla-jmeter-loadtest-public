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
     "true/false -- XMLA UseQueryCache and UseAggregateCache. false = no result from the query cache or aggregate cache"),
    ("UseAggregatesFlag", ("UseAggregates",),
     "true/false -- XMLA UseAggregates. false = every query goes to the warehouse tables"),
    ("GenerateAggregatesFlag", ("GenerateAggregates",),
     "true/false -- XMLA GenerateAggregates. false = this run does not make AtScale build new aggregates"),
)
# Plans write the body line either with a "&#xd;" suffix or without one, and
# with LF or CRLF; the new property lines copy the indent and ending found.
CATALOG_LINE = re.compile(r"^( *)(&lt;Catalog&gt;\$\{CatalogName\}&lt;/Catalog&gt;)(&#xd;)?(\r?\n)", re.M)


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


def add_properties(text: str) -> str:
    """Add the XMLA properties after <Catalog> in every request body."""
    if "&lt;UseQueryCache&gt;" in text:
        return text
    def _insert(m: re.Match) -> str:
        indent, cr, eol = m.group(1), m.group(3) or "", m.group(4)
        props = "".join(
            f"{indent}&lt;{prop}&gt;${{{name}}}&lt;/{prop}&gt;{cr}{eol}"
            for name, props_, _d in FLAGS for prop in props_
        )
        return m.group(0) + props

    text, count = CATALOG_LINE.subn(_insert, text)
    if count == 0:
        sys.exit("No <Catalog>${CatalogName}</Catalog> line found in the request bodies.")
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
    print(f"{text.count('&lt;UseQueryCache&gt;')} requests with cache/aggregate flags, NumberOfThreads={a.threads}, stage {a.stage_id} -> {a.out}")


if __name__ == "__main__":
    main()
