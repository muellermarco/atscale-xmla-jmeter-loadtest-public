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

The XMLA `<Catalog>` property is a catalog NAME (the branch-qualified name
XMLA expects, e.g. "AtScaleModels_main"), never the record's `catalogId`.
Confirmed live that XMLA's DBSCHEMA_CATALOGS discovery exposes catalog
*names* only, no GUID field at all -- so a `catalogId` (a Container-API GUID)
is never a valid `<Catalog>` value. Where the name comes from:

  - Set with one catalog: ATSCALE_SCHEMA from config/.env, else the records'
    `catalogName` (written by export-queries.py from GET /v1/catalogs). A
    warning names both when they differ.
  - Set with several catalogs: each record's own `catalogName`, so every
    query runs against the catalog and model it was logged under.
    ATSCALE_SCHEMA is not used. Records without `catalogName` stop the
    conversion: re-export them with export-queries.py.

--xmla-catalog and --model-override retarget queries, e.g. at a dev branch:
  --xmla-catalog NAME              every query (one-catalog sets only)
  --xmla-catalog SRC=DST           only queries of catalog SRC (repeatable)
  --model-override MODEL           every query (one-model sets only)
  --model-override SRC=DST         only queries of model SRC (repeatable)

`catalogId`/`modelId` are still recorded in each `.meta.json` (useful for
cross-referencing against the Query Monitor Data API's GUID fields), just
not sent to XMLA.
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


class Retarget:
    """--xmla-catalog / --model-override values: one plain NAME for every
    query, or SRC=DST mappings that apply to queries of SRC only."""

    def __init__(self, values: list[str] | None, what: str) -> None:
        self.what = what
        self.plain: str | None = None
        self.mapping: dict[str, str] = {}
        self.used: set[str] = set()
        for value in values or []:
            src, sep, dst = value.partition("=")
            if not sep:
                if self.plain is not None or self.mapping:
                    raise SystemExit(f"{what}: give one NAME, or SRC=DST mappings, not both")
                self.plain = value.strip()
                continue
            if self.plain is not None:
                raise SystemExit(f"{what}: give one NAME, or SRC=DST mappings, not both")
            if not src.strip() or not dst.strip():
                raise SystemExit(f"{what}: {value!r} is not SRC=DST")
            self.mapping[src.strip()] = dst.strip()

    def __bool__(self) -> bool:
        return self.plain is not None or bool(self.mapping)

    def apply(self, name: str) -> str | None:
        """The new name for `name`, or None when it is not retargeted."""
        if self.plain is not None:
            return self.plain
        if name in self.mapping:
            self.used.add(name)
            return self.mapping[name]
        return None

    def warn_unused(self) -> None:
        for src in sorted(set(self.mapping) - self.used):
            print(f"WARNING: {self.what} {src}=... matched no query", file=sys.stderr)


def _catalog_key(rec: dict) -> str:
    name = str(rec.get("catalogName") or "").strip()
    return name or f"id:{str(rec.get('catalogId') or '').strip()}"


def plan_catalogs(records: list[dict], *, env_schema: str, catalog_retarget: Retarget, model_retarget: Retarget):
    """Decide where each record's XMLA catalog comes from. Returns a function
    record -> catalog name. Stops on a set that spans several catalogs when a
    record has no catalogName, or on a plain override that would merge targets."""
    keys = {_catalog_key(r) for r in records}
    models = {str(r.get("modelName") or "").strip() for r in records} - {""}
    if model_retarget.plain is not None and len(models) > 1:
        raise SystemExit(f"--model-override {model_retarget.plain!r} would send {len(models)} models to one model. "
                         "Use --model-override SRC=DST for each model you want to retarget.")
    if len(keys) <= 1:
        if catalog_retarget.plain is not None:
            return lambda rec: catalog_retarget.plain
        logged = sorted({str(r.get("catalogName") or "").strip() for r in records} - {""})
        if env_schema and logged and env_schema not in logged:
            # ATSCALE_SCHEMA wins, as before catalogName existed: that is how a
            # set is replayed on another branch. But say so, it may be stale.
            print(f"WARNING: ATSCALE_SCHEMA={env_schema!r} differs from the catalog the queries were logged on "
                  f"({logged[0]!r}). Every request gets ATSCALE_SCHEMA. If that is not what you want, empty "
                  f"ATSCALE_SCHEMA in config/.env or pass --xmla-catalog {logged[0]!r}.", file=sys.stderr)
        def single(rec: dict) -> str:
            base = env_schema or str(rec.get("catalogName") or "").strip()
            if not base:
                raise SystemExit("No catalog name: set ATSCALE_SCHEMA in config/.env, pass --xmla-catalog, "
                                 "or re-export with export-queries.py (it writes catalogName).")
            return catalog_retarget.apply(base) or base
        return single
    if catalog_retarget.plain is not None:
        if any(not r.get("catalogName") for r in records):
            # Records from an older export: no names, the user forces one catalog.
            print(f"WARNING: the set spans {len(keys)} catalog ids; --xmla-catalog sends every query to "
                  f"{catalog_retarget.plain!r}.", file=sys.stderr)
            return lambda rec: catalog_retarget.plain
        raise SystemExit(f"--xmla-catalog {catalog_retarget.plain!r} would send {len(keys)} catalogs to one catalog. "
                         "Use --xmla-catalog SRC=DST for each catalog you want to retarget.")
    unnamed = sorted({str(r.get("catalogId") or "?") for r in records if not str(r.get("catalogName") or "").strip()})
    if unnamed:
        raise SystemExit(f"The set spans {len(keys)} catalogs, but records of catalog id(s) {', '.join(unnamed)} "
                         "have no catalogName. Re-export with scripts/1-setup/export-queries.py (it reads the names "
                         "from GET /v1/catalogs), or add a catalogName column/field to those records.")
    if env_schema:
        print(f"Set spans {len(keys)} catalogs: each query keeps its own catalog, ATSCALE_SCHEMA={env_schema!r} is not used.")
    def per_record(rec: dict) -> str:
        base = str(rec["catalogName"]).strip()
        return catalog_retarget.apply(base) or base
    return per_record


def _import_records(records: list[dict], *, out_dir: Path, source_client: str, source_file: str, catalog_for, model_retarget: Retarget) -> int:
    """Shared conversion logic for both from-json and from-csv -- both
    formats normalize to the same list-of-dicts shape before reaching here.
    catalog_for maps a record to its XMLA catalog name (see plan_catalogs).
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
        xmla_catalog = catalog_for(rec)
        model_override = model_retarget.apply(rec["modelName"])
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
    p_json.add_argument("--xmla-catalog", action="append", default=None, metavar="NAME|SRC=DST", help="Override the XMLA Catalog property. NAME: every query (one-catalog sets only; default ATSCALE_SCHEMA from config/.env there). SRC=DST: queries of catalog SRC only, repeatable.")
    p_json.add_argument("--model-override", action="append", default=None, metavar="MODEL|SRC=DST", help="Retarget queries at another cube/model: rewrites the MDX FROM [..] clause, the DAX <Cube> property and the quoted model name in SQL. MODEL: every query (one-model sets only). SRC=DST: queries of model SRC only, repeatable. For replaying a delivered set against a differently named model, e.g. a dev copy; dimension/measure names are NOT translated.")

    p_csv = sub.add_parser("from-csv", help="Convert a query-export CSV file")
    p_csv.add_argument("files", type=Path, nargs="*", help="export file(s); default: every *.csv in queries/1-extracted/<set>/")
    p_csv.add_argument("--source", default="delivered-csv", help="source_client label recorded in each .meta.json")
    p_csv.add_argument("--xmla-catalog", action="append", default=None, metavar="NAME|SRC=DST", help="Override the XMLA Catalog property (see from-json --xmla-catalog)")
    p_csv.add_argument("--model-override", action="append", default=None, metavar="MODEL|SRC=DST", help="Retarget queries at another cube/model (see from-json --model-override)")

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
    # (only) the catalog being unreachable. plan_catalogs picks ATSCALE_SCHEMA
    # or each record's catalogName (see the module docstring).
    catalog_retarget = Retarget(args.xmla_catalog, "--xmla-catalog")
    model_retarget = Retarget(args.model_override, "--model-override")
    if model_retarget.plain is not None:
        print(f"Retargeting every query at model/cube {model_retarget.plain!r} (MDX FROM clause, DAX Cube property, quoted model name in SQL)")
    elif model_retarget:
        print("Retargeting models " + ", ".join(f"{s!r} -> {d!r}" for s, d in model_retarget.mapping.items())
              + " (MDX FROM clause, DAX Cube property, quoted model name in SQL)")
    fmt = "json" if args.cmd == "from-json" else "csv"
    files = input_files(args.files, fmt, qs)
    by_file = [(path, read_records(path, fmt)) for path in files]
    catalog_for = plan_catalogs([r for _p, recs in by_file for r in recs],
                                env_schema=_env.os.environ.get("ATSCALE_SCHEMA", "").strip(),
                                catalog_retarget=catalog_retarget, model_retarget=model_retarget)
    prepare_out_dir(qs.converted, replace=args.replace, append=args.append)
    total = 0
    for path, records in by_file:
        total += _import_records(records, out_dir=qs.converted, source_client=args.source,
                                 source_file=path.name, catalog_for=catalog_for, model_retarget=model_retarget)
    catalog_retarget.warn_unused()
    model_retarget.warn_unused()
    print(f"Set {qs.name}: {total} request(s) from {len(files)} file(s) -> {qs.converted}")


if __name__ == "__main__":
    main()
