"""`loadtest share`: a redacted bundle of the runs, to send to AtScale.

Purpose
    Zip what is needed to interpret the runs and nothing that can carry query
    text or credentials:
      included  reports (HTML, Markdown, JSON), run-info.json, run-window.json
                (XMLA URL reduced to the host), results.jtl,
                query-diagnostics.jsonl without text fields, and the set's
                set.json (export window and targets)
      excluded  plans, envelopes, exports, review.csv, config/.env, and the
                JMeter dashboard (large; results.jtl rebuilds it)
    --anonymize replaces catalog and model names with "target 1", "target 2"...
    Before the zip is written, every file is scanned for the secret values of
    config/.env. A hit stops the command and names the file.

Output
    share/<set>-<YYYYMMDD-HHMM>.zip (share/all-sets-... with --all).

Run
    loadtest share [--set NAME | --all] [--anonymize]
"""
from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import _paths
import lt_sets
from lt_common import SHARE_DIR, UserError, rel, say, secret_values

RUN_FILES = ["executive-summary.html", "executive-summary.json", "summary-report.html", "summary-report.md",
             "summary.json", "atscale-dashboard.html", "run-info.json", "run-window.json", "results.jtl",
             "query-diagnostics.jsonl"]
TEXT_SUFFIXES = {".html", ".md", ".json", ".jsonl", ".jtl"}
_TEXT_KEY = re.compile(r"(text|statement|sql)$", re.I)


def _strip_text(value):
    """Drop keys that can hold query text, at any depth."""
    if isinstance(value, dict):
        return {k: _strip_text(v) for k, v in value.items() if not _TEXT_KEY.search(k)}
    if isinstance(value, list):
        return [_strip_text(v) for v in value]
    return value


def _diagnostics(path: Path) -> bytes:
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            lines.append(json.dumps(_strip_text(json.loads(line))))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _run_window(path: Path) -> bytes:
    info = json.loads(path.read_text(encoding="utf-8"))
    url = info.pop("xmla_endpoint", "")
    if url:
        parts = urlsplit(url)
        info["xmla_host"] = f"{parts.scheme}://{parts.netloc}"
    return json.dumps(info, indent=2).encode("utf-8")


def _run_entries(run_dir: Path, prefix: str) -> list[tuple[str, bytes]]:
    entries = []
    for name in RUN_FILES:
        path = run_dir / name
        if not path.is_file():
            continue
        if name == "query-diagnostics.jsonl":
            data = _diagnostics(path)
        elif name == "run-window.json":
            data = _run_window(path)
        else:
            data = path.read_bytes()
        entries.append((f"{prefix}/{name}", data))
    return entries


def _names_to_hide(sets: list[_paths.QuerySet]) -> list[tuple[str, str]]:
    """(name, replacement) for every catalog and model name, longest first."""
    mapping: dict[str, str] = {}
    n = 0
    for qs in sets:
        for t in lt_sets.set_info(qs).get("targets") or []:
            n += 1
            for key, kind in (("catalog", "catalog"), ("model", "model")):
                if t.get(key) and t[key] not in mapping:
                    mapping[t[key]] = f"{kind} of target {n}"
    return sorted(mapping.items(), key=lambda kv: -len(kv[0]))


def _anonymize(entries: list[tuple[str, bytes]], names: list[tuple[str, str]]) -> list[tuple[str, bytes]]:
    out = []
    for arcname, data in entries:
        if Path(arcname).suffix in TEXT_SUFFIXES:
            text = data.decode("utf-8", errors="replace")
            for name, replacement in names:
                text = text.replace(name, replacement)
            data = text.encode("utf-8")
        out.append((arcname, data))
    return out


def _scan(entries: list[tuple[str, bytes]]) -> None:
    secrets = [s.encode("utf-8") for s in secret_values()]
    for arcname, data in entries:
        if any(secret in data for secret in secrets):
            raise UserError(f"{arcname} contains a secret value from config/.env (a token or password). "
                            "Nothing was written. Remove that run from results-archive/, or ask your AtScale contact.")


def share(qs_list: list[_paths.QuerySet], anonymize: bool, label: str) -> Path:
    entries: list[tuple[str, bytes]] = []
    for qs in qs_list:
        runs = lt_sets.runs_of(qs.name)
        if (qs.extracted / "set.json").is_file():
            entries.append((f"{qs.name}/set.json", (qs.extracted / "set.json").read_bytes()))
        for run_dir in runs:
            entries += _run_entries(run_dir, f"{qs.name}/{run_dir.name}")
        say(f"Set {qs.name}: {len(runs)} run(s)")
    if not any("/run-info.json" in a for a, _ in entries):
        raise UserError("No runs to share yet. Run a stage first: loadtest run <stage>")
    if anonymize:
        entries = _anonymize(entries, _names_to_hide(qs_list))
    _scan(entries)
    SHARE_DIR.mkdir(exist_ok=True)
    out = SHARE_DIR / f"{label}-{datetime.now().strftime('%Y%m%d-%H%M')}.zip"
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            zf.writestr(arcname, data)
    say("\nThe bundle contains:")
    for arcname, _data in entries:
        say(f"  {arcname}")
    say("\nLeft out: plans, exports, review.csv and config/.env; diagnostics without query text."
        f"{' Catalog and model names replaced.' if anonymize else ''}")
    say(f"Send this file to your AtScale contact: {rel(out)}")
    return out
