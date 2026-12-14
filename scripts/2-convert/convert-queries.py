#!/usr/bin/env python3
"""Convert a delivered query set (CSV or JSON) into replayable requests in
queries/2-converted/<set>/: one XMLA SOAP Execute envelope (.xml) per MDX or
DAX query, one plain statement file (.sql) per SQL query. SQL queries run on
the AtScale PostgreSQL wire protocol endpoint (SQL_ENDPOINT), not on XMLA.
Each request gets a .meta.json with its weight, language and source.

Neither the Query Data nor the Query Monitor Data API returns the original
inbound MDX/DAX statement (confirmed live -- see README's "Why phase
breakdown" section), so the query set has to be delivered as data: a file
with one row/record per query, built from whatever your organization's own
query-log/monitoring source is. See the README's "Input data" section for
the exact CSV and JSON schemas this script accepts. `language` is MDX, DAX
or SQL.

Usage:
    scripts/2-convert/convert-queries.py from-json --set Internet_Sales_20261209
    scripts/2-convert/convert-queries.py from-json a.json b.json --set MySet
    scripts/2-convert/convert-queries.py from-csv queries.csv --set MySet

Without file arguments it reads every export in queries/1-extracted/<set>/
(*.json without set.json, or *.csv). --set defaults to QUERY_SET in
config/.env. If queries/2-converted/<set>/ already holds envelopes, the
script stops: pass --replace to empty it first, or --append to add to it.

The XMLA `<Catalog>` property on every generated envelope comes from
ATSCALE_SCHEMA in config/.env (the branch-qualified catalog name XMLA
expects, e.g. "AtScaleModels_main"), NOT the delivered record's own
`catalogId`. Confirmed live that XMLA's DBSCHEMA_CATALOGS discovery exposes
catalog *names* only, no GUID field at all -- so a record's `catalogId` (a
Container-API GUID) is never a valid `<Catalog>` value. `catalogId`/`modelId`
are still recorded in each `.meta.json` (useful for cross-referencing
against the Query Monitor Data API's GUID fields), just not sent to XMLA.
"""
import argparse
import csv
import json
import re
import sys
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env
import _paths

REPO_ROOT = _env.REPO_ROOT

REQUIRED_FIELDS = ["id", "sql", "language", "catalogId", "modelId", "modelName", "weight"]
OPTIONAL_FIELDS = ["queryKind", "source"]


LANGUAGES = ("MDX", "DAX", "SQL")
REQUEST_SUFFIXES = (".xml", ".sql")


def _write_envelope(body: str, *, out_dir: Path, model: str, source_client: str, weight: int, name_hint: str, extra_meta: dict, suffix: str = ".xml") -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    qid = (name_hint or uuid.uuid4().hex)[:8]
    xml_path = out_dir / f"{stamp}_{qid}{suffix}"
    meta_path = out_dir / f"{stamp}_{qid}.meta.json"
    xml_path.write_text(body)
    meta = {
        "weight": weight,
        "source_client": source_client,
        "model": model,
        "captured_at": stamp,
    }
    meta.update(extra_meta)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    return xml_path


def _mdx_envelope(statement: str, catalog: str) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{escape(statement)}</Statement></Command>
      <Properties><PropertyList>
        <Catalog>{escape(catalog)}</Catalog>
        <Format>Multidimensional</Format>
        <AxisFormat>TupleFormat</AxisFormat>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"""


def _dax_envelope(statement: str, catalog: str, cube: str) -> str:
    # CONFIRMED live (2026-09-19) against a customer AtScale instance:
    # omitting Cube fails every DAX request instantly with the SOAP Fault
    # "DAX query requires a cube property" (no warehouse round-trip at all --
    # that's what was misread earlier as a concurrency ceiling, since MDX
    # queries in the same run succeeded and take much longer). Cube is the
    # query's modelName -- confirmed correct by seeing the same-shaped Fault
    # go away once passed. Format=Tabular and no AxisFormat, since DAX
    # returns a rowset rather than a multidimensional axis result.
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{escape(statement)}</Statement></Command>
      <Properties><PropertyList>
        <Catalog>{escape(catalog)}</Catalog>
        <Cube>{escape(cube)}</Cube>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"""


def _retarget_mdx(statement: str, source_model: str, target_model: str) -> str:
    """Point an MDX statement's `FROM [source_model]` at target_model. The
    cube name lives INSIDE the MDX statement (unlike DAX, where it's the
    envelope's <Cube> property), so changing the XMLA <Catalog> alone never
    redirects an MDX query -- confirmed live 2026-09-21: delivered
    queries fail on a dev catalog with "Unable to find cube named: <model>"
    whatever the catalog. Only the FROM clause is
    touched; dimension/measure names are left as delivered, so a query that
    references members the target model doesn't have still fails at run time
    (as it should -- that's a real model difference, not a harness problem)."""
    return re.sub(rf"FROM\s*\[{re.escape(source_model)}\]", f"FROM [{target_model}]", statement, flags=re.I)


def _retarget_sql(statement: str, source_model: str, target_model: str) -> str:
    """Point a SQL statement at target_model. Over the PostgreSQL wire protocol
    a model is a table, written as a quoted identifier ("Internet Sales"), so
    every quoted occurrence of the source model name is replaced. Column names
    are left as delivered, like _retarget_mdx."""
    quoted = '"' + target_model.replace('"', '""') + '"'
    return re.sub(r'"' + re.escape(source_model.replace('"', '""')) + r'"', lambda _m: quoted, statement)


def _import_records(records: list[dict], *, out_dir: Path, source_client: str, source_file: str, xmla_catalog: str, model_override: str | None = None) -> int:
    """Shared conversion logic for both from-json and from-csv -- both
    formats normalize to the same list-of-dicts shape before reaching here.
    """
    count = 0
    for rec in records:
        missing = [f for f in REQUIRED_FIELDS if not str(rec.get(f, "")).strip()]
        if missing:
            print(f"skip record {rec.get('id', '?')}: missing required field(s) {missing}", file=sys.stderr)
            continue

        language = rec["language"].strip().upper()
        if language not in LANGUAGES:
            print(f"skip record {rec['id']}: language {rec['language']!r} is not one of {', '.join(LANGUAGES)}", file=sys.stderr)
            continue
        statement = rec["sql"]
        model = model_override or rec["modelName"]
        suffix = ".xml"
        if language == "DAX":
            body = _dax_envelope(statement, xmla_catalog, model)
        elif language == "SQL":
            body = _retarget_sql(statement, rec["modelName"], model_override) if model_override else statement
            suffix = ".sql"
        else:
            if model_override:
                statement = _retarget_mdx(statement, rec["modelName"], model_override)
            body = _mdx_envelope(statement, xmla_catalog)
        path = _write_envelope(
            body,
            out_dir=out_dir,
            model=model,
            source_client=source_client,
            weight=int(rec["weight"]),
            name_hint=rec["id"],
            suffix=suffix,
            extra_meta={
                "source_id": rec["id"],
                "source_model": rec["modelName"],
                "language": language,
                "catalog_id": rec["catalogId"],
                "model_id": rec["modelId"],
                "xmla_catalog": xmla_catalog,
                "query_kind": rec.get("queryKind", ""),
                # MDX and DAX envelopes: confirmed live 2026-09-19 (see
                # _dax_envelope). SQL replay over the PostgreSQL wire protocol
                # is not yet confirmed against a live instance.
                "envelope_verified": language != "SQL",
                "source_field": rec.get("source", ""),
                "source_file": source_file,
            },
        )
        print(f"converted {path.name} ({language})")
        count += 1
    print(f"\n{count} request(s) written to {out_dir} from {source_file}")
    return count


def read_records(path: Path, fmt: str) -> list[dict]:
    if fmt == "json":
        records = json.loads(path.read_text())
        if not isinstance(records, list):
            raise SystemExit(f"{path}: expected a JSON list of query records")
        return records
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def input_files(given: list[Path], fmt: str, qs: _paths.QuerySet) -> list[Path]:
    """The files named on the command line, else every export in 1-extracted/<set>/."""
    if given:
        return given
    files = sorted(f for f in qs.extracted.glob(f"*.{fmt}") if f.name != "set.json")
    if not files:
        raise SystemExit(f"No *.{fmt} export in {qs.extracted}. Run scripts/1-setup/export-queries.py --set {qs.name}, or name the file(s).")
    return files


def prepare_out_dir(out_dir: Path, *, replace: bool, append: bool) -> None:
    """Stop on a non-empty set folder unless --replace (empty it) or --append."""
    existing = sorted(f for suffix in (*REQUEST_SUFFIXES, ".meta.json") for f in out_dir.glob(f"*{suffix}"))
    if not existing:
        return
    if replace:
        for f in existing:
            f.unlink()
        print(f"--replace: removed {len(existing)} file(s) from {out_dir}")
        return
    if not append:
        raise SystemExit(f"{out_dir} already holds {len(existing)} file(s). Pass --replace to empty it first, or --append to add to it.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_json = sub.add_parser("from-json", help="Convert a query-export JSON file")
    p_json.add_argument("files", type=Path, nargs="*", help="export file(s); default: every *.json in queries/1-extracted/<set>/ except set.json")
    p_json.add_argument("--source", default="delivered-json", help="source_client label recorded in each .meta.json")
    p_json.add_argument("--xmla-catalog", default=None, help="Override the XMLA Catalog property (default: ATSCALE_SCHEMA from config/.env)")
    p_json.add_argument("--model-override", default=None, metavar="MODEL", help="Retarget every query at this cube/model instead of the record's modelName: rewrites the MDX FROM [..] clause, the DAX <Cube> property and the quoted model name in SQL. For replaying a delivered set against a differently named model, e.g. a dev copy; dimension/measure names are NOT translated.")

    p_csv = sub.add_parser("from-csv", help="Convert a query-export CSV file")
    p_csv.add_argument("files", type=Path, nargs="*", help="export file(s); default: every *.csv in queries/1-extracted/<set>/")
    p_csv.add_argument("--source", default="delivered-csv", help="source_client label recorded in each .meta.json")
    p_csv.add_argument("--xmla-catalog", default=None, help="Override the XMLA Catalog property (default: ATSCALE_SCHEMA from config/.env)")
    p_csv.add_argument("--model-override", default=None, metavar="MODEL", help="Retarget every query at this cube/model (see from-json --model-override)")

    for p in (p_json, p_csv):
        p.add_argument("--set", dest="query_set", default=None, help="query set name (default: QUERY_SET from config/.env)")
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--replace", action="store_true", help="empty queries/2-converted/<set>/ before converting")
        mode.add_argument("--append", action="store_true", help="add to the envelopes already in queries/2-converted/<set>/")

    args = parser.parse_args()

    _env.load_env()
    qs = _paths.query_set(args.query_set)
    # XMLA's <Catalog> property is a catalog NAME (e.g. "AtScaleModels_main"),
    # confirmed live -- DBSCHEMA_CATALOGS doesn't expose a GUID at all, and a
    # delivered record's own catalogId is a Container-API GUID, not a valid
    # XMLA catalog name. Passing that GUID straight through was the likely
    # cause of "Couldn't find schema named <catalogId>" seen earlier, not
    # (only) the catalog being unreachable. ATSCALE_SCHEMA in config/.env is
    # the branch-qualified catalog name XMLA expects -- that's what's used here.
    xmla_catalog = args.xmla_catalog or _env.require("ATSCALE_SCHEMA")

    if args.model_override:
        print(f"Retargeting every query at model/cube {args.model_override!r} (MDX FROM clause, DAX Cube property, quoted model name in SQL)")
    fmt = "json" if args.cmd == "from-json" else "csv"
    files = input_files(args.files, fmt, qs)
    prepare_out_dir(qs.converted, replace=args.replace, append=args.append)
    total = 0
    for path in files:
        total += _import_records(read_records(path, fmt), out_dir=qs.converted, source_client=args.source,
                                 source_file=path.name, xmla_catalog=xmla_catalog, model_override=args.model_override)
    print(f"Set {qs.name}: {total} request(s) from {len(files)} file(s) -> {qs.converted}")


if __name__ == "__main__":
    main()
