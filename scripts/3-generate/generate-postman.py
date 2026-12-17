#!/usr/bin/env python3
"""Build a Postman v2.1 collection from an inline loadtest-*.jmx plan.

Every HTTP sampler in the plan (one per query, Q01..Q40) becomes one Postman
request that POSTs the same SOAP Execute envelope to {{XMLA_ENDPOINT}} with
the same headers JMeter sends (Content-Type text/xml; SOAPAction Execute).
JMeter's ${CatalogName}/${ModelName} placeholders become the Postman
collection variables {{CatalogName}}/{{ModelName}}, so the catalog and model
are set once on the collection and apply to all requests. A multi-target
plan's numbered ${CatalogName_N}/${ModelName_N} pairs become
{{CatalogName_N}}/{{ModelName_N}}, with the defaults the plan carries for
each target (--catalog-default/--model-default apply to one-target plans
only). Each request has a
test script asserting HTTP 200, no <soap:Fault>, and logs the AtScale queryId
from the SOAP header for cross-referencing the Query Monitor Data API.

Usage:
  scripts/3-generate/generate-postman.py [--set NAME]
                              [--jmx queries/3-ready/jmeter/<set>/loadtest-10u-allqueries.jmx]
                              [--out queries/3-ready/postman/<set>/<set>.postman_collection.json]
                              [--catalog-default SET_CATALOG_NAME] [--model-default SET_MODEL_NAME]
"""
from __future__ import annotations

import argparse
import json
import re
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import _env  # noqa: E402
import _paths  # noqa: E402

TEST_SCRIPT = """\
pm.test("HTTP 200", () => pm.response.to.have.status(200));
const body = pm.response.text() || "";
pm.test("No SOAP Fault", () => {
    pm.expect(body).to.not.include("<soap:Fault");
    pm.expect(body).to.not.include(":Fault>");
});
const m = body.match(/queryId[^>]*>([^<]+)</);
if (m) {
    console.log(pm.info.requestName, "queryId:", m[1], "elapsed ms:", pm.response.responseTime);
    pm.collectionVariables.set("LastQueryId", m[1]);
}
"""


def _samplers(jmx: Path):
    root = ET.parse(jmx).getroot()
    for s in root.iter("HTTPSamplerProxy"):
        name = s.get("testname", "")
        body = None
        for sp in s.iter("stringProp"):
            if sp.get("name") == "Argument.value":
                body = sp.text or ""
                break
        yield name, body


def _short_name(testname: str) -> str:
    # "Q01 DAX 108c1e77 - Label: ${Label} - ..." -> "Q01 DAX 108c1e77"
    return testname.split(" - Label:")[0].strip()


def _to_postman_vars(text: str) -> str:
    # Multi-target plans wrap the variable in __escapeXml; Postman has no such
    # function, so a value with & or < must be typed XML-escaped there.
    text = re.sub(r"\$\{__escapeXml\(\$\{((?:CatalogName|ModelName)_\d+)\}\)\}", r"{{\1}}", text)
    return re.sub(r"\$\{((?:CatalogName|ModelName)(?:_\d+)?)\}", r"{{\1}}", text)


TARGET_UDV = re.compile(r"^\$\{__P\(((?:CatalogName|ModelName)_(\d+)),(.*)\)\}$", re.S)


def _target_defaults(jmx: Path) -> list[tuple[str, str, str]]:
    """(variable, default, description) of a multi-target plan's numbered
    CatalogName_N/ModelName_N variables, in target order; [] for a one-target plan."""
    root = ET.parse(jmx).getroot()
    found = []
    for el in root.iter("elementProp"):
        if el.get("elementType") != "Argument":
            continue
        props = {sp.get("name"): sp.text or "" for sp in el.findall("stringProp")}
        m = TARGET_UDV.match(props.get("Argument.value", ""))
        if m:
            default = re.sub(r"\\(.)", r"\1", m.group(3))  # undo the plan's \, escapes
            found.append((int(m.group(2)), m.group(1).startswith("Model"), m.group(1), default, props.get("Argument.desc", "")))
    return [(name, default, desc) for _n, _is_model, name, default, desc in sorted(found)]


def _statement(body: str) -> str:
    """The statement for the request description, with a multi-target plan's
    ${__escapeXml(${ModelName_N})} shown as ${ModelName_N}."""
    m = re.search(r"<Statement>(.*?)</Statement>", body, flags=re.S)
    return re.sub(r"\$\{__escapeXml\((\$\{\w+\})\)\}", r"\1", m.group(1)) if m else ""


def build(jmx: Path, catalog_default: str, model_default: str, endpoint_default: str) -> dict:
    items_mdx, items_dax = [], []
    for testname, body in _samplers(jmx):
        if body is None:
            continue
        name = _short_name(testname)
        lang = "DAX" if " DAX " in f" {name} " else "MDX"
        pm_body = _to_postman_vars(body).rstrip("\n")
        stmt = _statement(body)
        item = {
            "name": name,
            "event": [{"listen": "test", "script": {"type": "text/javascript", "exec": TEST_SCRIPT.splitlines()}}],
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "text/xml; charset=utf-8"},
                    {"key": "SOAPAction", "value": "urn:schemas-microsoft-com:xml-analysis:Execute"},
                ],
                "body": {"mode": "raw", "raw": pm_body, "options": {"raw": {"language": "xml"}}},
                "url": {"raw": "{{XMLA_ENDPOINT}}", "host": ["{{XMLA_ENDPOINT}}"]},
                "description": f"{lang} query replayed from the AtScale load test plan.\n\nStatement:\n\n```\n{stmt[:4000]}\n```",
            },
            "response": [],
        }
        (items_dax if lang == "DAX" else items_mdx).append(item)

    total = len(items_mdx) + len(items_dax)
    targets = _target_defaults(jmx)
    if targets:
        target_vars = [{"key": k, "value": v, "type": "string", "description": d} for k, v, d in targets]
        vars_doc = ("- CatalogName_N / ModelName_N: catalog and model of target N; the defaults are the "
                    "catalogs and models the queries were logged on (see each variable's description)\n\n")
    else:
        target_vars = [
            {"key": "CatalogName", "value": catalog_default, "type": "string"},
            {"key": "ModelName", "value": model_default, "type": "string"},
        ]
        vars_doc = ("- CatalogName: branch-qualified XMLA catalog name (e.g. AtScaleModels_main)\n"
                    "- ModelName: cube/model the queries target (set to ATSCALE_TABLE)\n\n")
    collection = {
        "info": {
            "_postman_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "atscale-xmla-loadtest-postman")),
            "name": f"AtScale XMLA - {total} load-test queries",
            "description": (
                "All queries from the AtScale XMLA load test (MDX + DAX), one request each, "
                "posted as XMLA Execute SOAP envelopes.\n\n"
                "Set the collection variables before running:\n"
                "- XMLA_ENDPOINT: https://<host>/engine/xmla/<xmla-token>\n"
                + vars_doc +
                "Run the whole collection with the Collection Runner (or `newman run`) to fire "
                "all queries sequentially; each request asserts HTTP 200 and no SOAP Fault and "
                "logs the AtScale queryId to the console."
            ),
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "item": [
            {"name": f"MDX ({len(items_mdx)})", "item": items_mdx},
            {"name": f"DAX ({len(items_dax)})", "item": items_dax},
        ],
        "variable": [
            {"key": "XMLA_ENDPOINT", "value": endpoint_default, "type": "string"},
            *target_vars,
            {"key": "LastQueryId", "value": "", "type": "string"},
        ],
    }
    return collection


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--set", dest="query_set", default=None, help="query set (default: QUERY_SET from config/.env)")
    p.add_argument("--jmx", type=Path, default=None, help="inline plan to read (default: queries/3-ready/jmeter/<set>/loadtest-10u-allqueries.jmx)")
    p.add_argument("--out", type=Path, default=None, help="collection to write (default: queries/3-ready/postman/<set>/<set>.postman_collection.json)")
    p.add_argument("--catalog-default", default="SET_CATALOG_NAME")
    p.add_argument("--model-default", default="SET_MODEL_NAME")
    p.add_argument("--endpoint-default", default="https://<host>/engine/xmla/<token>")
    a = p.parse_args()

    _env.load_env()
    qs = _paths.query_set(a.query_set)
    jmx = a.jmx or qs.jmeter / "loadtest-10u-allqueries.jmx"
    if not jmx.is_file():
        raise SystemExit(f"No plan at {jmx}. Run scripts/3-generate/generate-jmx.py --set {qs.name} --all-stages first, or pass --jmx.")
    col = build(jmx, a.catalog_default, a.model_default, a.endpoint_default)
    out = a.out or qs.postman / f"{qs.name}.postman_collection.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(col, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    n = sum(len(f["item"]) for f in col["item"])
    print(f"{n} requests -> {out}")
    n_sql = jmx.read_text(encoding="utf-8").count("<JDBCSampler ")
    if n_sql:
        print(f"Skipped {n_sql} SQL quer{'y' if n_sql == 1 else 'ies'}: Postman sends HTTP only. "
              "Run SQL queries with a PostgreSQL client on SQL_ENDPOINT.")


if __name__ == "__main__":
    main()
