#!/usr/bin/env bash
# Open a test plan in the JMeter GUI with the same properties run-test.sh
# passes headless: XMLA_ENDPOINT, CatalogName (ATSCALE_SCHEMA) and ModelName
# (ATSCALE_TABLE) from config/.env. A plan opened from a bare `jmeter` has no
# endpoint and the placeholder catalog until typed into User Defined Variables.
#
# Inspect / single-thread walk-through only: don't load-test from the GUI
# (run-test.sh) and don't save from it -- the plans are generate-jmx.py
# output and a GUI save rewrites the file.
#
# Usage: scripts/4-run/mac/open-in-gui.sh [path/to/plan.jmx]
set -euo pipefail
cd "$(dirname "$0")/../../.."   # scripts/4-run/mac -> repo root

if [ -f config/.env ]; then
  set -a
  . config/.env
  set +a
fi
: "${XMLA_ENDPOINT:?Set XMLA_ENDPOINT in config/.env}"

JMX="${1:-queries/3-ready/jmeter/${QUERY_SET:-<QUERY_SET>}/loadtest-10u-allqueries.jmx}"
[ -f "$JMX" ] || { echo "No test plan at $JMX -- pass the plan path or set QUERY_SET in config/.env" >&2; exit 1; }
command -v jmeter >/dev/null 2>&1 || { echo "jmeter not found on PATH" >&2; exit 1; }

EXTRA=()
[ -n "${ATSCALE_SCHEMA:-}" ] && EXTRA+=(-JCatalogName="$ATSCALE_SCHEMA")
[ -n "${ATSCALE_TABLE:-}" ] && EXTRA+=(-JModelName="$ATSCALE_TABLE")

echo "Opening $JMX in the JMeter GUI with CatalogName=${ATSCALE_SCHEMA:-<plan default>} ModelName=${ATSCALE_TABLE:-<plan default>} (from config/.env)"
echo "Inspect / single-thread only. Do not save the plan from the GUI."
exec jmeter -t "$JMX" -JXMLA_ENDPOINT="$XMLA_ENDPOINT" ${EXTRA[@]+"${EXTRA[@]}"} -Jsample_variables=atscale_query_id
