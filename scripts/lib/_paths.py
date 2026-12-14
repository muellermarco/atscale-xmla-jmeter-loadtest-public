"""Query-set folders shared by the pipeline scripts.

A query set is one collection of queries (one export from the AtScale query
log, for example Internet_Sales_20261209). Each pipeline step keeps
it in a folder of the same name:

    queries/1-extracted/<set>/      export file(s) + set.json
    queries/2-converted/<set>/      XMLA envelopes (*.xml + *.meta.json)
    queries/3-ready/jmeter/<set>/   .jmx plans, manifest and selection CSVs
    queries/3-ready/postman/<set>/  Postman collection

The set name comes from --set, else from QUERY_SET in config/.env.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from _env import REPO_ROOT

QUERIES_DIR = REPO_ROOT / "queries"
EXTRACTED_ROOT = QUERIES_DIR / "1-extracted"
CONVERTED_ROOT = QUERIES_DIR / "2-converted"
JMETER_ROOT = QUERIES_DIR / "3-ready" / "jmeter"
POSTMAN_ROOT = QUERIES_DIR / "3-ready" / "postman"

_SET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


@dataclass(frozen=True)
class QuerySet:
    name: str
    extracted: Path
    converted: Path
    jmeter: Path
    postman: Path


def safe_set_name(raw: str) -> str:
    """Turn free text (e.g. a model name with spaces) into a valid set name."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw.strip()).strip("_.-")
    return name[:100]


def validate_set_name(name: str) -> str:
    if not _SET_NAME.match(name or "") or ".." in name:
        raise SystemExit(
            f"Invalid query set name {name!r}: use letters, digits, '_', '-' and '.', "
            "start with a letter or digit, no '..'."
        )
    return name


def existing_sets() -> list[str]:
    names: set[str] = set()
    for root in (EXTRACTED_ROOT, CONVERTED_ROOT, JMETER_ROOT, POSTMAN_ROOT):
        if root.is_dir():
            names.update(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    names.discard("reference")
    return sorted(names)


def query_set(name: str | None) -> QuerySet:
    """Folders of a query set. name None -> QUERY_SET from the environment."""
    name = name or os.environ.get("QUERY_SET", "")
    if not name:
        known = ", ".join(existing_sets()) or "none yet"
        raise SystemExit(f"No query set given: pass --set NAME or set QUERY_SET in config/.env (existing sets: {known}).")
    validate_set_name(name)
    return QuerySet(
        name=name,
        extracted=EXTRACTED_ROOT / name,
        converted=CONVERTED_ROOT / name,
        jmeter=JMETER_ROOT / name,
        postman=POSTMAN_ROOT / name,
    )
