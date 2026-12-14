"""Tiny .env loader shared by the pipeline scripts (no python-dotenv dependency)."""
import os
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
