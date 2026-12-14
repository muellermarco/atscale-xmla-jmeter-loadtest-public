#!/usr/bin/env python3
"""Discover AtScale catalog/model names and ids, to fill ATSCALE_SCHEMA /
ATSCALE_CATALOG_ID / ATSCALE_MODEL_ID in config/.env without hand-crafting
XMLA Discover calls or Container API requests yourself.

Two sources, used together:
- XMLA (DBSCHEMA_CATALOGS + MDSCHEMA_CUBES on XMLA_ENDPOINT): gives catalog
  and cube NAMES. Confirmed live (2026-09-19) that this is ALL it gives --
  no GUID field exists in either schema's response. It's also the most
  trustworthy signal for "can I actually replay against this catalog right
  now", since it's the same endpoint scripts/4-run/mac/run-test.sh posts to.
- AtScale Container API (GET /v1/catalogs, ATSCALE_API_BASE +
  ATSCALE_API_TOKEN): gives catalog/model NAMES *and* GUIDs together in one
  call (confirmed live, 2026-09-19 --
  https://documentation.atscale.com/container-api/get-catalogs). This is the
  only source for the ids ATSCALE_CATALOG_ID/ATSCALE_MODEL_ID and
  fetch-query-diagnostics.py need.

Preference order: try XMLA first for the (catalog, model) pairs actually
reachable right now (if XMLA_ENDPOINT is set), then cross-reference the
Container API's listing by name to attach ids to those pairs. If XMLA isn't
configured/reachable, falls back to the API's own listing directly (not
narrowed to what's XMLA-reachable -- flagged as such). If the API isn't
configured either, prints XMLA's name-only list with a note that ids can't
be resolved without it.

Usage:
    scripts/1-setup/discover-target.py            # list everything, mark ATSCALE_SCHEMA/ATSCALE_TABLE match if any
    scripts/1-setup/discover-target.py --catalog "Sales Insights - SF" --model "Internet Sales"
"""
import argparse
import json
import os
import re
import ssl
import sys
import urllib.request

import sys as _sys, pathlib as _pathlib
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[1] / "lib"))
import _env


def _ssl_context(insecure: bool):
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _xmla_discover(xmla_endpoint: str, request_type: str, restrictions: dict, catalog: str | None, insecure: bool) -> str:
    from xml.sax.saxutils import escape

    restriction_xml = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in restrictions.items())
    catalog_prop = f"<Catalog>{escape(catalog)}</Catalog>" if catalog else ""
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>{request_type}</RequestType>
      <Restrictions><RestrictionList>{restriction_xml}</RestrictionList></Restrictions>
      <Properties><PropertyList><Content>Data</Content>{catalog_prop}</PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""
    req = urllib.request.Request(
        xmla_endpoint,
        data=body.encode(),
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": "urn:schemas-microsoft-com:xml-analysis:Discover",
        },
    )
    with urllib.request.urlopen(req, context=_ssl_context(insecure), timeout=20) as resp:
        return resp.read().decode()


def discover_via_xmla(xmla_endpoint: str, insecure: bool) -> list[dict]:
    """[{'catalog_name', 'model_name'}] -- names only, no GUIDs (confirmed live)."""
    catalogs_xml = _xmla_discover(xmla_endpoint, "DBSCHEMA_CATALOGS", {}, None, insecure)
    catalog_names = re.findall(r"<CATALOG_NAME>(.*?)</CATALOG_NAME>", catalogs_xml)

    pairs = []
    for name in catalog_names:
        try:
            cubes_xml = _xmla_discover(xmla_endpoint, "MDSCHEMA_CUBES", {"CATALOG_NAME": name}, name, insecure)
        except Exception as e:
            print(f"  (skip {name}: {e})", file=sys.stderr)
            continue
        for cube in re.findall(r"<CUBE_NAME>(.*?)</CUBE_NAME>", cubes_xml):
            pairs.append({"catalog_name": name, "model_name": cube})
    return pairs


def discover_via_api(api_base: str, headers: dict, insecure: bool) -> list[dict]:
    """[{'catalog_name', 'catalog_id', 'model_name', 'model_id'}] from
    GET /v1/catalogs -- the only source with ids (confirmed live, 2026-09-19)."""
    url = f"{api_base.rstrip('/')}/v1/catalogs"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, context=_ssl_context(insecure), timeout=20) as resp:
        catalogs = json.loads(resp.read())

    rows = []
    for cat in catalogs:
        for model in cat.get("models", []):
            rows.append(
                {
                    "catalog_name": cat["name"],
                    "catalog_id": cat["id"],
                    "model_name": model["name"],
                    "model_id": model["id"],
                }
            )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--insecure", action="store_true", help="Skip TLS verification (self-signed dev/demo certs)")
    parser.add_argument("--catalog", default=None, help="Only mark this catalog name (default: ATSCALE_SCHEMA from config/.env)")
    parser.add_argument("--model", default=None, help="Only mark this model name (default: ATSCALE_TABLE from config/.env)")
    args = parser.parse_args()

    _env.load_env()
    xmla_endpoint = os.environ.get("XMLA_ENDPOINT", "")
    api_base = os.environ.get("ATSCALE_API_BASE", "")
    api_token = os.environ.get("ATSCALE_API_TOKEN", "")
    want_catalog = args.catalog or os.environ.get("ATSCALE_SCHEMA", "")
    want_model = args.model or os.environ.get("ATSCALE_TABLE", "")

    xmla_pairs = []
    if xmla_endpoint:
        print(f"Discovering via XMLA ({_env.mask_xmla(xmla_endpoint)})...")
        try:
            xmla_pairs = discover_via_xmla(xmla_endpoint, args.insecure)
        except Exception as e:
            print(f"  XMLA discovery failed: {e}")
    else:
        print("XMLA_ENDPOINT not set -- skipping XMLA discovery.")

    api_rows = []
    if api_base and api_token:
        print(f"Discovering via Container API ({api_base}/v1/catalogs)...")
        try:
            api_rows = discover_via_api(api_base, _env.auth_header(), args.insecure)
        except Exception as e:
            print(f"  Container API discovery failed: {e}")
    else:
        print("ATSCALE_API_BASE/ATSCALE_API_TOKEN not set -- skipping Container API discovery.")

    if xmla_pairs:
        by_name = {(r["catalog_name"], r["model_name"]): r for r in api_rows}
        rows = []
        for p in xmla_pairs:
            match = by_name.get((p["catalog_name"], p["model_name"]))
            rows.append(
                {
                    "catalog_name": p["catalog_name"],
                    "catalog_id": match["catalog_id"] if match else None,
                    "model_name": p["model_name"],
                    "model_id": match["model_id"] if match else None,
                }
            )
        source_note = "XMLA (reachable now), ids attached from the Container API where a name matched"
    elif api_rows:
        rows = api_rows
        source_note = "Container API only -- XMLA_ENDPOINT not set/reachable, so these names are NOT confirmed replayable"
    else:
        print("Neither source is usable -- check XMLA_ENDPOINT / ATSCALE_API_BASE+ATSCALE_API_TOKEN in config/.env.")
        return

    print(f"\n{len(rows)} (catalog, model) pair(s) found -- source: {source_note}\n")
    matches = []
    for r in rows:
        marker = ""
        if want_catalog and r["catalog_name"] == want_catalog and (not want_model or r["model_name"] == want_model):
            marker = "  <-- matches ATSCALE_SCHEMA/ATSCALE_TABLE"
            matches.append(r)
        ids = f"catalog_id={r['catalog_id'] or '?'} model_id={r['model_id'] or '?'}"
        print(f"  {r['catalog_name']} / {r['model_name']}  ({ids}){marker}")

    if matches:
        m = matches[0]
        print(f"\nSet in config/.env:\nATSCALE_CATALOG_ID={m['catalog_id'] or ''}\nATSCALE_MODEL_ID={m['model_id'] or ''}")
    elif want_catalog:
        print(f"\nNo match for ATSCALE_SCHEMA={want_catalog!r}" + (f", ATSCALE_TABLE={want_model!r}" if want_model else "") + " in the list above.")


if __name__ == "__main__":
    main()
