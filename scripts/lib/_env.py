"""Tiny .env loader shared by the pipeline scripts (no python-dotenv dependency).

Values need no quotes, even with spaces (ATSCALE_SCHEMA=Sales Insights - SF).
A variable already set in the environment wins over config/.env.

The shell scripts load config/.env through this module, because the shell
itself cannot read an unquoted value with spaces:
    eval "$(python3 scripts/lib/_env.py --shell)"
They read the one model to pass as -JModelName with:
    python3 scripts/lib/_env.py --single-model
"""
import os
import shlex
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]  # scripts/lib/_env.py -> repo root


def load_env(env_path: Path | None = None) -> None:
    path = env_path or (REPO_ROOT / "config" / ".env")
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def shell_exports(env_path: Path | None = None) -> str:
    """`export KEY='value'` lines for every key in config/.env, quoted for sh/bash."""
    path = env_path or (REPO_ROOT / "config" / ".env")
    if not path.exists():
        return ""
    load_env(path)
    keys = []
    for line in path.read_text().splitlines():
        key, sep, _value = line.strip().partition("=")
        key = key.strip()
        if sep and key and not key.startswith("#") and key.replace("_", "").isalnum() and key not in keys:
            keys.append(key)
    return "".join(f"export {k}={shlex.quote(os.environ[k])}\n" for k in keys)


def single_model(value: str | None) -> str:
    """The model name of an ATSCALE_TABLE value that names one model:
    'm' -> 'm', 'catalog/m' -> 'm'. '' for a comma list or an empty value,
    because several models have no single -JModelName."""
    entries = [e.strip() for e in (value or "").split(",") if e.strip()]
    if len(entries) != 1:
        return ""
    _catalog, sep, model = entries[0].partition("/")
    return (model if sep else entries[0]).strip()


def require(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"Missing required env var {name} (set it in config/.env)")
    return value


def mask_xmla(url: str) -> str:
    """XMLA URL with the access token in its path replaced by <token>, safe to print or store."""
    import re
    return re.sub(r"/xmla/[^/?#]+", "/xmla/<token>", url or "")


def auth_header() -> dict:
    """Authorization header for the AtScale Container API.

    Confirmed against a live AtScale demo instance response (2026-09-18):
    `Authorization: Bearer <token>` is correct there -- a missing/bare-token
    scheme gets a 401 "Invalid token format". ATSCALE_AUTH_SCHEME still
    defaults to "Bearer" so it's overridable, but treat that default as
    validated against at least one real deployment now, not a guess. If you
    point this at a different AtScale instance, a quick `curl -v` against
    GET {ATSCALE_API_BASE}/v1/query is still worth it before trusting it.
    """
    scheme = os.environ.get("ATSCALE_AUTH_SCHEME", "Bearer")
    token = require("ATSCALE_API_TOKEN")
    return {"Authorization": f"{scheme} {token}".strip()}


if __name__ == "__main__":
    if sys.argv[1:] == ["--shell"]:
        sys.stdout.write(shell_exports())
    elif sys.argv[1:] == ["--single-model"]:
        load_env()
        print(single_model(os.environ.get("ATSCALE_TABLE", "")))
    else:
        sys.exit("usage: python3 scripts/lib/_env.py --shell | --single-model")
