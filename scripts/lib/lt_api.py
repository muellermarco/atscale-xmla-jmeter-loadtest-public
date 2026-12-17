"""AtScale Container API calls for `loadtest init` and `loadtest check`.

Purpose
    Reuse the HTTP code of scripts/1-setup/export-queries.py (token header,
    /v1/catalogs, Keycloak token exchange) instead of a second copy.

Run
    Imported by scripts/loadtest.py modules.
"""
from __future__ import annotations

import importlib.util
import sys
from functools import lru_cache
from types import SimpleNamespace

import _env

EXPORT_SCRIPT = _env.REPO_ROOT / "scripts" / "1-setup" / "export-queries.py"
CONVERT_SCRIPT = _env.REPO_ROOT / "scripts" / "2-convert" / "convert-queries.py"


def _load(name: str, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def export_module():
    return _load("export_queries", EXPORT_SCRIPT)


@lru_cache(maxsize=1)
def convert_module():
    return _load("convert_queries", CONVERT_SCRIPT)


def api_base() -> str:
    return _env.os.environ.get("ATSCALE_API_BASE", "").rstrip("/")


def ssl_context(insecure: bool):
    return export_module()._ssl_context(insecure)


def catalogs(insecure: bool = False, timeout: float = 60) -> list[dict]:
    """[{name, id, models: [{name, id, label}]}] from GET /v1/catalogs. Raises ApiError."""
    ex = export_module()
    payload = ex.get_json(f"{api_base()}/v1/catalogs", _env.auth_header(), ssl_context(insecure), timeout)
    raw = payload if isinstance(payload, list) else ex._records(payload)
    out = []
    for cat in raw:
        if not isinstance(cat, dict) or not cat.get("name"):
            continue
        models = [{"name": m.get("name"), "id": m.get("id"), "label": m.get("label") or m.get("caption") or ""}
                  for m in cat.get("models") or [] if isinstance(m, dict) and m.get("name")]
        out.append({"name": cat["name"], "id": cat.get("id"), "models": models})
    return out


def exchange_token(insecure: bool = False, timeout: float = 60) -> str:
    """JWT from the Keycloak token exchange (needs ATSCALE_ENGINE_USER and ATSCALE_ENGINE_CRED)."""
    return export_module().exchange_token(api_base(), ssl_context(insecure), SimpleNamespace(timeout=timeout))


def api_error():
    return export_module().ApiError


def summarize_targets(records: list[dict]) -> list[dict]:
    return export_module().summarize_targets(records)


def mdx_envelope(statement: str, catalog: str) -> str:
    return convert_module()._mdx_envelope(statement, catalog)
