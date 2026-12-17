"""Query sets for scripts/loadtest.py: export, list, switch, merge, status.

Purpose
    Each export is its own query set (queries/1-extracted/<set>/). The
    current set is QUERY_SET in config/.env; every command also takes --set.

Run
    Imported by scripts/loadtest.py.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import _paths
import lt_review
import lt_stages
from lt_common import (ARCHIVE_DIR, ENV_PATH, UserError, current_set, env, python_cmd, rel, run, say,
                       update_env_file)

EXPORT_FILE = "export.json"


def default_name() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M")


def load_export(qs: _paths.QuerySet) -> list[dict]:
    """All records of a set's export files (every *.json except set.json)."""
    files = sorted(p for p in qs.extracted.glob("*.json") if p.name != "set.json")
    if not files:
        raise UserError(f"Set {qs.name} has no export in {rel(qs.extracted)}.")
    records: list[dict] = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise UserError(f"{rel(path)} is not valid JSON: {exc}") from exc
        if not isinstance(data, list):
            raise UserError(f"{rel(path)}: expected a JSON list of query records")
        records.extend(r for r in data if isinstance(r, dict) and r.get("id"))
    return records


def set_info(qs: _paths.QuerySet) -> dict:
    try:
        return json.loads((qs.extracted / "set.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_review(path: Path) -> dict[str, tuple[bool, str, str]]:
    """review.csv rows, with a bad keep value as a message for the customer."""
    try:
        return lt_review.read_rows(path)
    except ValueError as exc:
        raise UserError(f"{exc}. Correct the keep column (yes or no) and save the file again.") from exc


def make_current(name: str) -> str:
    """Write QUERY_SET; return the previous value."""
    previous = env("QUERY_SET")
    update_env_file({"QUERY_SET": name})
    return previous


def write_review(qs: _paths.QuerySet, records: list[dict], earlier: dict[str, bool] | None = None) -> None:
    review_path = qs.extracted / lt_review.FILE_NAME
    if earlier is None:
        earlier = {i: keep for i, (keep, _c, _m) in read_review(review_path).items()}
    carried = lt_review.decisions_from_other_sets(_paths.EXTRACTED_ROOT, qs.name)
    counts = lt_review.write_review(review_path, records, earlier, carried)
    say(f"Review file: {rel(review_path)} ({counts['rows']} queries)")
    say(f"  {counts['new']} new, {counts['premarked_no']} of them pre-marked keep=no; "
        f"{counts['carried']} decisions copied from other sets; {counts['kept_decision']} earlier decisions kept.")
    say(f"  {counts['rows'] - counts['keep_no']} queries will run. Open the file in Excel, change keep to no for "
        "queries that are not real user traffic, save it, then run: loadtest prepare")


def export(name: str | None, replace: bool, passthrough: list[str]) -> None:
    name = name or default_name()
    try:
        qs = _paths.query_set(_paths.validate_set_name(name))
    except SystemExit as exc:
        raise UserError(str(exc)) from exc
    if (qs.extracted / EXPORT_FILE).exists() and not replace:
        raise UserError(f"Set {name} already exists. Pick another --name, or pass --replace to export it again.")
    earlier = {i: keep for i, (keep, _c, _m) in read_review(qs.extracted / lt_review.FILE_NAME).items()} if replace else {}
    args = ["--set", name, "--format", "json"] + (["--replace"] if replace else []) + passthrough
    run(python_cmd("1-setup/export-queries.py", *args))
    records = load_export(qs)
    write_review(qs, records, earlier)
    previous = make_current(name)
    say(f"Current set: {name}" + (f" (previous: {previous}; switch back with: loadtest use {previous})" if previous and previous != name else ""))


def runs_of(name: str) -> list[Path]:
    """Archived run folders of a set (run-info.json names the set; older runs only the folder name)."""
    out = []
    for info_path in sorted(ARCHIVE_DIR.glob("*/run-info.json")):
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if info.get("query_set") == name or (not info.get("query_set") and f"_{name}_" in info_path.parent.name):
            out.append(info_path.parent)
    return out


def describe(name: str) -> dict:
    qs = _paths.query_set(name)
    info = set_info(qs)
    window = info.get("window") or {}
    try:
        decisions = lt_review.read_decisions(qs.extracted / lt_review.FILE_NAME)
    except ValueError:
        decisions = {}
    return {
        "name": name,
        "exported": (info.get("exported_at") or "")[:16].replace("T", " "),
        "window": f"{(window.get('start') or '?')[:10]} to {(window.get('end') or '?')[:10]}" if window else "",
        "queries": info.get("records", "?"),
        "dropped": sum(1 for keep in decisions.values() if not keep),
        "targets": len(info.get("targets") or []),
        "stages": [lt_stages.stage_name_of(r) for r in lt_stages.prepared_stages(qs.jmeter)],
        "runs": len(runs_of(name)),
    }


def list_sets() -> None:
    names = _paths.existing_sets()
    if not names:
        say("No query sets yet. Run: loadtest export")
        return
    current = env("QUERY_SET")
    say(f"{'':2}{'set':<24}{'exported':<18}{'query window':<26}{'queries':>8}{'keep=no':>9}{'targets':>9}  {'prepared stages':<24}{'runs':>5}")
    for name in names:
        d = describe(name)
        mark = "* " if name == current else "  "
        say(f"{mark}{d['name']:<24}{d['exported']:<18}{d['window']:<26}{d['queries']!s:>8}{d['dropped']:>9}{d['targets']:>9}  "
            f"{','.join(d['stages']) or '-':<24}{d['runs']:>5}")
    say("\n* = current set. Switch with: loadtest use <set>")


def use(name: str) -> None:
    current_set(name)  # validates and checks it exists
    previous = make_current(name)
    say(f"Current set: {name}" + (f" (previous: {previous})" if previous and previous != name else ""))


def merge(sources: list[str], name: str | None, replace: bool) -> None:
    if len(sources) < 2:
        raise UserError("merge needs at least two sets")
    sets = [current_set(s) for s in sources]
    name = name or f"merged-{default_name()}"
    try:
        target = _paths.query_set(_paths.validate_set_name(name))
    except SystemExit as exc:
        raise UserError(str(exc)) from exc
    if target.extracted.exists() and not replace:
        raise UserError(f"Set {name} already exists. Pick another --name, or pass --replace.")
    records, origin = _merge_records(sets)
    target.extracted.mkdir(parents=True, exist_ok=True)
    (target.extracted / EXPORT_FILE).write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    _write_merged_info(target, sets, records)
    # Decisions of the merged sets, the most recently edited review file last so it wins.
    reviews = sorted((qs.extracted / lt_review.FILE_NAME for qs in sets if (qs.extracted / lt_review.FILE_NAME).is_file()),
                     key=lambda p: p.stat().st_mtime)
    by_key: dict[tuple[str, str, str], bool] = {}
    for path in reviews:
        by_key.update({lt_review.decision_key(i, c, m): keep for i, (keep, c, m) in read_review(path).items()})
    decisions = {new_id: by_key[key] for new_id, key in origin.items() if key in by_key}
    say(f"Merged {len(sets)} sets into {name}: {len(records)} distinct queries, "
        f"{sum(int(r.get('weight') or 0) for r in records)} executions.")
    write_review(target, records, decisions)
    previous = make_current(name)
    say(f"Current set: {name}" + (f" (previous: {previous})" if previous else ""))


def _merge_records(sets: list[_paths.QuerySet]) -> tuple[list[dict], dict[str, tuple[str, str, str]]]:
    """One record per (query id, catalog, model), executions added up. The same
    statement on another target keeps its own record and gets a new id (the
    first 8 characters name the converted files, so ids must stay distinct).
    Returns the records and, per new id, the decision key of the original."""
    merged: dict[tuple[str, str, str], dict] = {}
    for qs in sets:
        for rec in load_export(qs):
            key = lt_review.decision_key(rec["id"], rec.get("catalogName", ""), rec.get("modelName", ""))
            if key in merged:
                merged[key]["weight"] = int(merged[key].get("weight") or 0) + int(rec.get("weight") or 0)
            else:
                merged[key] = dict(rec)
    seen_ids: set[str] = set()
    origin: dict[str, tuple[str, str, str]] = {}
    for key, rec in merged.items():
        if rec["id"] in seen_ids:
            digest = hashlib.sha256("\x1f".join(key).encode()).hexdigest()
            rec["id"] = f"{digest[:8]}-{digest[8:20]}"
        seen_ids.add(rec["id"])
        origin[rec["id"]] = key
    records = sorted(merged.values(), key=lambda r: -int(r.get("weight") or 0))
    return records, origin


def _write_merged_info(target: _paths.QuerySet, sets: list[_paths.QuerySet], records: list[dict]) -> None:
    import lt_api
    infos = [set_info(qs) for qs in sets]
    starts = [i["window"]["start"] for i in infos if (i.get("window") or {}).get("start")]
    ends = [i["window"]["end"] for i in infos if (i.get("window") or {}).get("end")]
    for r in records:
        r["weight"] = int(r.get("weight") or 0)
    info = {
        "set": target.name,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "loadtest merge of " + ", ".join(qs.name for qs in sets),
        "merged_from": [qs.name for qs in sets],
        "window": {"start": min(starts) if starts else None, "end": max(ends) if ends else None},
        "records": len(records),
        "catalog_names": "from the merged sets",
        "targets": lt_api.summarize_targets(records),
    }
    (target.extracted / "set.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")


def status(explicit: str | None) -> None:
    say(f"Configuration: {rel(ENV_PATH)} {'found' if ENV_PATH.is_file() else 'MISSING -- run: loadtest init'}")
    if not ENV_PATH.is_file():
        return
    name = explicit or env("QUERY_SET")
    if not name:
        say("Query set: none yet.\nNext: loadtest check, then loadtest export")
        return
    qs = current_set(name)
    d = describe(name)
    has_review = (qs.extracted / lt_review.FILE_NAME).is_file()
    converted = len(list(qs.converted.glob("*.meta.json"))) if qs.converted.is_dir() else 0
    say(f"Query set: {name} (exported {d['exported'] or '?'}, query window {d['window'] or '?'})")
    say(f"  export:   {d['queries']} queries, {d['targets']} catalog/model target(s)")
    say(f"  review:   {'review.csv, ' + str(d['dropped']) + ' marked keep=no' if has_review else 'no review.csv (every query runs)'}")
    say(f"  prepared: {converted} queries converted; stages {', '.join(d['stages']) or 'none'}")
    say(f"  runs:     {d['runs']}")
    if not d["stages"]:
        nxt = "loadtest prepare"
    elif d["runs"] == 0:
        nxt = "loadtest smoke"
    else:
        nxt = "loadtest run <stage> (loadtest run lists them), then loadtest share"
    say(f"Next: {nxt}")
