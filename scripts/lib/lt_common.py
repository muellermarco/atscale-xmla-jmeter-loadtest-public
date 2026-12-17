"""Shared helpers for scripts/loadtest.py: paths, config/.env editing, prompts, sub-steps.

Purpose
    Keep the subcommand modules small. Nothing here talks to AtScale.

Run
    Imported by scripts/loadtest.py and the lt_*.py modules.
"""
from __future__ import annotations

import getpass
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import _env
import _paths

REPO_ROOT = _env.REPO_ROOT
ENV_PATH = REPO_ROOT / "config" / ".env"
ENV_EXAMPLE = REPO_ROOT / "config" / ".env.example"
ARCHIVE_DIR = REPO_ROOT / "results-archive"
SHARE_DIR = REPO_ROOT / "share"
IS_WINDOWS = os.name == "nt"
SECRET_KEYS = ("ATSCALE_API_TOKEN", "ATSCALE_ENGINE_CRED", "SQL_PAT", "XMLA_ENDPOINT")
_KEY = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


class UserError(Exception):
    """A problem the customer can fix; printed without a traceback."""


def say(msg: str = "") -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr, flush=True)


def rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def mask(key: str, value: str) -> str:
    """Value safe to print: secrets show only their length; the XMLA URL hides its token."""
    if not value:
        return ""
    if key == "XMLA_ENDPOINT":
        return _env.mask_xmla(value)
    if key in SECRET_KEYS or any(word in key for word in ("TOKEN", "CRED", "PAT", "PASSWORD", "SECRET")):
        return f"<{len(value)} characters>"
    return value


def secret_values() -> list[str]:
    """Secret values from the environment and config/.env, for the share scan."""
    values = [os.environ.get(k, "") for k in ("ATSCALE_API_TOKEN", "ATSCALE_ENGINE_CRED", "SQL_PAT")]
    xmla = os.environ.get("XMLA_ENDPOINT", "")
    m = re.search(r"/xmla/([^/?#]+)", xmla)
    if m:
        values.append(m.group(1))
    return [v for v in values if len(v) >= 8]


# ------------------------------------------------------------- config/.env

def read_env_file(path: Path | None = None) -> dict[str, str]:
    path = path or ENV_PATH
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _KEY.match(line)
        if m and not line.lstrip().startswith("#"):
            values[m.group(1)] = line.split("=", 1)[1].strip().strip('"').strip("'")
    return values


def update_env_file(updates: dict[str, str], path: Path | None = None) -> None:
    """Set keys in config/.env, keeping comments and order. Missing keys go at the end.
    Starts from config/.env.example when config/.env does not exist yet."""
    path = path or ENV_PATH
    source = path if path.is_file() else ENV_EXAMPLE
    lines = source.read_text(encoding="utf-8").splitlines() if source.is_file() else []
    pending = dict(updates)
    out = []
    for line in lines:
        m = _KEY.match(line)
        if m and not line.lstrip().startswith("#") and m.group(1) in pending:
            out.append(f"{m.group(1)}={pending.pop(m.group(1))}")
        else:
            out.append(line)
    if pending:
        out.append("")
        out.extend(f"{k}={v}" for k, v in pending.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.environ.update(updates)


# ------------------------------------------------------------- prompts

def interactive() -> bool:
    return sys.stdin.isatty()


def ask(prompt: str, default: str = "", secret: bool = False) -> str:
    shown = (" [Enter keeps the current value]" if secret else f" [{default}]") if default else ""
    try:
        value = getpass.getpass(f"{prompt}{shown}: ") if secret else input(f"{prompt}{shown}: ")
    except EOFError as exc:
        raise UserError("no input (run this command in a terminal)") from exc
    return value.strip() or default


def confirm(prompt: str, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    if not interactive():
        raise UserError(f"{prompt} -- needs a yes. Run it in a terminal, or pass --yes.")
    return ask(f"{prompt} (y/N)").lower() in ("y", "yes", "j", "ja")


# ------------------------------------------------------------- query sets

def current_set(explicit: str | None) -> _paths.QuerySet:
    name = explicit or env("QUERY_SET")
    if not name:
        raise UserError("No query set yet. Run 'loadtest export' first, or pick one with 'loadtest use <set>' "
                        f"(existing: {', '.join(_paths.existing_sets()) or 'none'}).")
    try:
        qs = _paths.query_set(name)
    except SystemExit as exc:
        raise UserError(str(exc)) from exc
    if not any(p.is_dir() for p in (qs.extracted, qs.converted, qs.jmeter)):
        raise UserError(f"Query set {name!r} does not exist. 'loadtest sets' lists the sets.")
    return qs


# ------------------------------------------------------------- sub-steps

def python_cmd(script: str, *args: str) -> list[str]:
    """Run a pipeline script with this interpreter (the bundled one on Windows if that started us)."""
    return [sys.executable, str(REPO_ROOT / "scripts" / script), *args]


def run(cmd: list[str] | str, *, extra_env: dict[str, str] | None = None, check: bool = True) -> int:
    """Run one step from the repo root. A str is a ready Windows command line (see lt_run._run_script)."""
    say(f"> {cmd if isinstance(cmd, str) else ' '.join(shlex.quote(c) for c in cmd)}")
    proc_env = {**os.environ, **(extra_env or {})}
    code = subprocess.call(cmd, cwd=REPO_ROOT, env=proc_env)
    if check and code != 0:
        step = cmd if isinstance(cmd, str) else (Path(cmd[1]).name if len(cmd) > 1 else cmd[0])
        raise UserError(f"step failed with exit code {code}: {step}")
    return code
