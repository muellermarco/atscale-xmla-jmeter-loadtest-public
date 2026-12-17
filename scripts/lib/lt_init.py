"""`loadtest init`: guided setup of config/.env.

Purpose
    Ask for the AtScale host and credentials, list the catalogs and models
    the token can see, let the customer pick the models to test by number,
    and write config/.env after a preview with the secrets masked.

Inputs
    Answers on the terminal; existing config/.env values are the defaults.

Output
    config/.env (mode 600 on macOS/Linux).

Run
    loadtest init
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

import goals
import lt_api
import lt_stages
from lt_common import (ENV_PATH, UserError, ask, confirm, interactive, mask, read_env_file, rel, say,
                       update_env_file)

DEFAULT_USERS = "1,10,30,50,100"
DEFAULT_GOALS = "p95<=5s, errors<=1%"
MAX_ATTEMPTS = 3


def _normalise_host(value: str) -> str:
    value = value.strip().rstrip("/")
    if value and not re.match(r"^https?://", value):
        value = "https://" + value
    return value


def _ask_api(current: dict[str, str], insecure: bool) -> tuple[dict[str, str], list[dict]]:
    """Host and API token, tested against GET /v1/catalogs."""
    for _attempt in range(MAX_ATTEMPTS):
        host = _normalise_host(ask("AtScale host, e.g. https://atscale.example.com", current.get("ATSCALE_API_BASE", "")))
        say("API token: in AtScale, open the profile icon (top right) -> API Token.")
        token = ask("API token", current.get("ATSCALE_API_TOKEN", ""), secret=True)
        os.environ.update({"ATSCALE_API_BASE": host, "ATSCALE_API_TOKEN": token})
        os.environ.setdefault("ATSCALE_AUTH_SCHEME", "Bearer")
        try:
            cats = lt_api.catalogs(insecure)
        except lt_api.api_error() as exc:
            say(f"That did not work: {str(exc)[:200]}\nTry again.")
            current = {**current, "ATSCALE_API_BASE": host, "ATSCALE_API_TOKEN": token}
            continue
        if not any(c["models"] for c in cats):
            raise UserError("The token sees no models. Ask your AtScale administrator for access to the models to test.")
        return {"ATSCALE_API_BASE": host, "ATSCALE_API_TOKEN": token}, cats
    raise UserError("Could not reach the AtScale API. Check the host and the token, then run loadtest init again.")


def _parse_picks(text: str, count: int) -> list[int]:
    picks: list[int] = []
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        lo, sep, hi = part.partition("-")
        if not (lo.isdigit() and (not sep or hi.isdigit())):
            raise ValueError(f"{part!r} is not a number or range")
        for n in range(int(lo), int(hi if sep else lo) + 1):
            if not 1 <= n <= count:
                raise ValueError(f"{n} is not in the list (1 to {count})")
            if n not in picks:
                picks.append(n)
    if not picks:
        raise ValueError("pick at least one model")
    return picks


def _current_picks(choices: list[tuple[dict, dict]], current: dict[str, str]) -> str:
    entries = {e.strip().casefold() for e in current.get("ATSCALE_TABLE", "").split(",") if e.strip()}
    schema = current.get("ATSCALE_SCHEMA", "").casefold()
    nums = [str(i) for i, (c, m) in enumerate(choices, 1)
            if f"{c['name']}/{m['name']}".casefold() in entries or (m["name"].casefold() in entries and c["name"].casefold() == schema)]
    return ",".join(nums)


def _ask_models(cats: list[dict], current: dict[str, str]) -> dict[str, str]:
    choices = [(c, m) for c in sorted(cats, key=lambda c: c["name"].casefold()) for m in c["models"]]
    say("\nModels this token can see:")
    for i, (c, m) in enumerate(choices, 1):
        label = f"  (label: {m['label']})" if m["label"] and m["label"] != m["name"] else ""
        say(f"  {i:>3}  {c['name']} / {m['name']}{label}")
    while True:
        answer = ask("Models to test, by number (e.g. 3 or 3,7 or 2-4)", _current_picks(choices, current))
        try:
            picked = [choices[n - 1] for n in _parse_picks(answer, len(choices))]
            break
        except ValueError as exc:
            say(f"  {exc}")
    if len(picked) == 1:
        c, m = picked[0]
        return {"ATSCALE_SCHEMA": c["name"], "ATSCALE_TABLE": m["name"], "ATSCALE_MODEL_LABEL": "",
                "ATSCALE_CATALOG_ID": c.get("id") or "", "ATSCALE_MODEL_ID": m.get("id") or ""}
    catalogs = {c["name"] for c, _m in picked}
    return {"ATSCALE_SCHEMA": next(iter(catalogs)) if len(catalogs) == 1 else "",
            "ATSCALE_TABLE": ",".join(f"{c['name']}/{m['name']}" for c, m in picked),
            "ATSCALE_MODEL_LABEL": "", "ATSCALE_CATALOG_ID": "", "ATSCALE_MODEL_ID": ""}


def _ask_xmla(current: dict[str, str], host: str) -> dict[str, str]:
    say("\nXMLA URL: in AtScale, open the profile icon -> XMLA (or <host>/connection-portal -> Client Tools).")
    say("It contains an access token, so it is not shown.")
    while True:
        url = ask("XMLA URL", current.get("XMLA_ENDPOINT", ""), secret=True)
        if "/xmla/" in url and url.startswith("http"):
            return {"XMLA_ENDPOINT": url}
        say(f"  That does not look like an XMLA URL (expected {host}/engine/xmla/<token>).")


def _ask_query_text(current: dict[str, str]) -> dict[str, str]:
    say("\nQuery text access: the export reads the MDX/DAX/SQL text through a Keycloak token exchange.")
    say("Your AtScale administrator gives you a user and a client secret. Press Enter to skip for now.")
    user = ask("User for the query text", current.get("ATSCALE_ENGINE_USER", ""))
    secret = ask("Client secret", current.get("ATSCALE_ENGINE_CRED", ""), secret=True) if user else ""
    return {"ATSCALE_ENGINE_USER": user, "ATSCALE_ENGINE_CRED": secret}


def _ask_sql(current: dict[str, str], host: str) -> dict[str, str]:
    uses_sql = bool(current.get("SQL_USER")) or confirm("\nDo the dashboards also send SQL (PostgreSQL protocol, port 15432)?")
    if not uses_sql:
        return {}
    default_url = current.get("SQL_ENDPOINT") or f"jdbc:postgresql://{urlsplit(host).hostname}:15432/atscale_catalogs"
    if "your.atscale.com" in default_url:
        default_url = f"jdbc:postgresql://{urlsplit(host).hostname}:15432/atscale_catalogs"
    url = ask("SQL endpoint", default_url)
    user = ask("SQL user (the AtScale user)", current.get("SQL_USER", ""))
    pat = ask("That user's personal access token", current.get("SQL_PAT", ""), secret=True)
    return {"SQL_ENDPOINT": url, "SQL_USER": user, "SQL_PAT": pat}


def _ask_test_shape(current: dict[str, str]) -> dict[str, str]:
    say("\nStages to prepare: user counts, e.g. 1,10,30,100 (add b for a burst start, e.g. 100b).")
    while True:
        users = ask("Stages", current.get("LOADTEST_USERS") or DEFAULT_USERS)
        try:
            lt_stages.parse_users(users)
            break
        except ValueError as exc:
            say(f"  {exc}")
    say("Result goals, e.g. p95<=5s, p99<=15s, median<=2s, errors<=1%, qpm>=200")
    while True:
        goal_text = ask("Goals", current.get("LOADTEST_GOALS") or DEFAULT_GOALS)
        try:
            goals.parse_goals(goal_text)
            break
        except ValueError as exc:
            say(f"  {exc}")
    return {"LOADTEST_USERS": users, "LOADTEST_GOALS": goal_text}


def run_init(insecure: bool = False) -> None:
    if not interactive():
        raise UserError("loadtest init asks questions: run it in a terminal.")
    current = read_env_file()
    say(f"Setup of {rel(ENV_PATH)}. Press Enter to keep the value in brackets.\n")
    values, cats = _ask_api(current, insecure)
    values["ATSCALE_AUTH_SCHEME"] = current.get("ATSCALE_AUTH_SCHEME") or "Bearer"
    values.update(_ask_models(cats, current))
    values.update(_ask_xmla(current, values["ATSCALE_API_BASE"]))
    values.update(_ask_query_text(current))
    values.update(_ask_sql(current, values["ATSCALE_API_BASE"]))
    values.update(_ask_test_shape(current))
    say("\nconfig/.env will contain:")
    for key, value in values.items():
        say(f"  {key}={mask(key, value)}")
    if not confirm(f"Write {rel(ENV_PATH)}?"):
        say("Nothing written.")
        return
    update_env_file(values)
    say(f"Wrote {rel(ENV_PATH)}.\nNext: loadtest check, then loadtest export")
