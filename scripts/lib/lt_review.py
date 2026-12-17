"""review.csv: the customer's keep/no decision per exported query.

Purpose
    `loadtest export` writes queries/1-extracted/<set>/review.csv next to the
    export. The customer opens it in Excel, sets keep to no for queries that
    are not real user traffic, and saves it. `loadtest prepare` converts only
    the rows with keep=yes.

    Rows that look like non-user traffic are pre-marked keep=no, with the
    reason in the reason column:
      - statements issued by the AtScale MCP server (AI agents, not dashboards)
      - LIMIT 1 probes (tools that test a connection or read a schema)
      - single executions, when other queries of the set ran 5 or more times

    Decisions carry over: a row keeps the decision of the same query id in
    this set's earlier review.csv, else the decision for the same query id
    and the same catalog and model in the most recent review.csv of any other
    set. Query ids come from the statement text, so the same statement has
    the same id in every export (also when it ran on another model).

Inputs / outputs
    Export records (list of dicts with id, sql, language, catalogName,
    modelName, weight); review.csv files.

Run
    Imported by scripts/loadtest.py.
"""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path

FILE_NAME = "review.csv"
COLUMNS = ["keep", "id", "language", "catalog", "model", "weight", "reason", "statement"]
PREVIEW_CHARS = 120
FREQUENT = 5
_MCP = re.compile(r"issued by atscale mcp", re.I)
_LIMIT_1 = re.compile(r"\blimit\s+1\s*;?\s*$", re.I)
_YES = {"yes", "y", "1", "true", "x", "keep", "ja", "j"}
_NO = {"no", "n", "0", "false", "drop", "nein"}


def premark(records: list[dict]) -> dict[str, str]:
    """Reason to drop, per record id, for records that look like non-user traffic."""
    max_weight = max((int(r.get("weight") or 0) for r in records), default=0)
    reasons: dict[str, str] = {}
    for r in records:
        statement = r.get("sql") or ""
        if _MCP.search(statement):
            reasons[r["id"]] = "issued by the AtScale MCP server"
        elif _LIMIT_1.search(statement.strip()):
            reasons[r["id"]] = "LIMIT 1 probe"
        elif int(r.get("weight") or 0) <= 1 and max_weight >= FREQUENT:
            reasons[r["id"]] = f"ran once; other queries ran up to {max_weight} times"
    return reasons


def _preview(statement: str) -> str:
    one_line = " ".join((statement or "").split())
    return one_line[:PREVIEW_CHARS] + ("..." if len(one_line) > PREVIEW_CHARS else "")


def _parse_keep(value: str) -> bool | None:
    v = (value or "").strip().lower()
    if v in _YES:
        return True
    if v in _NO:
        return False
    return None


def _read_text(path: Path) -> str:
    """Excel may save as UTF-8 with BOM or as the Windows code page."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def read_decisions(path: Path) -> dict[str, bool]:
    """id -> keep from a review.csv. Raises ValueError on a keep value that is not yes or no."""
    return {rec_id: keep for rec_id, (keep, _catalog, _model) in read_rows(path).items()}


def read_rows(path: Path) -> dict[str, tuple[bool, str, str]]:
    """id -> (keep, catalog, model) from a review.csv. Accepts comma or semicolon (Excel with a German locale)."""
    if not path.is_file():
        return {}
    text = _read_text(path)
    first = text.splitlines()[0] if text else ""
    delimiter = ";" if first.count(";") > first.count(",") else ","
    rows: dict[str, tuple[bool, str, str]] = {}
    for n, row in enumerate(csv.DictReader(io.StringIO(text), delimiter=delimiter), start=2):
        rec_id = (row.get("id") or "").strip()
        if not rec_id:
            continue
        keep = _parse_keep(row.get("keep", ""))
        if keep is None:
            raise ValueError(f"{path}: line {n}: keep must be yes or no, got {row.get('keep')!r}")
        rows[rec_id] = (keep, (row.get("catalog") or "").strip(), (row.get("model") or "").strip())
    return rows


def decision_key(rec_id: str, catalog: str, model: str) -> tuple[str, str, str]:
    return rec_id, (catalog or "").casefold(), (model or "").casefold()


def decisions_from_other_sets(extracted_root: Path, exclude: str) -> dict[tuple[str, str, str], bool]:
    """The most recent decision per (query id, catalog, model) across the review.csv of all other sets."""
    files = sorted((p for p in extracted_root.glob(f"*/{FILE_NAME}") if p.parent.name != exclude),
                   key=lambda p: p.stat().st_mtime)
    merged: dict[tuple[str, str, str], bool] = {}
    for path in files:  # oldest first, so a newer file overwrites
        try:
            rows = read_rows(path)
        except ValueError:
            continue  # a broken file in another set does not block this export
        merged.update({decision_key(i, c, m): keep for i, (keep, c, m) in rows.items()})
    return merged


def write_review(path: Path, records: list[dict], earlier: dict[str, bool],
                 carried: dict[tuple[str, str, str], bool]) -> dict:
    """Write review.csv. earlier: this set's own decisions by id; carried: from other
    sets by decision_key. Returns counts for the console."""
    reasons = premark(records)
    counts = {"rows": 0, "kept_decision": 0, "carried": 0, "new": 0, "premarked_no": 0, "keep_no": 0}
    rows = []
    for r in sorted(records, key=lambda r: -int(r.get("weight") or 0)):
        rec_id = r["id"]
        key = decision_key(rec_id, r.get("catalogName", ""), r.get("modelName", ""))
        if rec_id in earlier:
            keep, reason, kind = earlier[rec_id], "your earlier decision", "kept_decision"
        elif key in carried:
            keep, reason, kind = carried[key], "decision from another set", "carried"
        else:
            keep, reason, kind = rec_id not in reasons, reasons.get(rec_id, ""), "new"
            counts["premarked_no"] += rec_id in reasons
        counts[kind] += 1
        counts["rows"] += 1
        counts["keep_no"] += not keep
        rows.append({"keep": "yes" if keep else "no", "id": rec_id, "language": r.get("language", ""),
                     "catalog": r.get("catalogName", ""), "model": r.get("modelName", ""),
                     "weight": r.get("weight", ""), "reason": reason, "statement": _preview(r.get("sql", ""))})
    # utf-8-sig: Excel then reads names with umlauts correctly.
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return counts


def apply(records: list[dict], decisions: dict[str, bool]) -> tuple[list[dict], int]:
    """Records to keep, and how many were dropped. A record without a decision is kept."""
    kept = [r for r in records if decisions.get(r["id"], True)]
    return kept, len(records) - len(kept)
