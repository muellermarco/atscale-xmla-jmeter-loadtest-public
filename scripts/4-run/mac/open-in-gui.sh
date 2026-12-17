#!/usr/bin/env bash
# Open a test plan in the JMeter GUI with the same properties run-test.sh
# passes headless: XMLA_ENDPOINT, CatalogName (ATSCALE_SCHEMA) and ModelName
# (ATSCALE_TABLE) from config/.env. A plan opened from a bare `jmeter` has no
# endpoint and the placeholder catalog until typed into User Defined Variables.
# A plan with SQL queries also gets the PostgreSQL JDBC driver and SQL_ENDPOINT,
# SQL_USER and SQL_PAT (in a temporary properties file, deleted when JMeter exits).
#
# Inspect / single-thread walk-through only: don't load-test from the GUI
# (run-test.sh) and don't save from it -- the plans are generate-jmx.py
# output and a GUI save rewrites the file.
#
# Usage: scripts/4-run/mac/open-in-gui.sh [path/to/plan.jmx]
set -euo pipefail
cd "$(dirname "$0")/../../.."   # scripts/4-run/mac -> repo root

# Through the Python loader: the shell cannot read unquoted values with spaces.
if [ -f config/.env ]; then
  _env_exports="$(python3 scripts/lib/_env.py --shell)"
  eval "$_env_exports"
fi
JMX="${1:-queries/3-ready/jmeter/${QUERY_SET:-<QUERY_SET>}/loadtest-10u-allqueries.jmx}"
[ -f "$JMX" ] || { echo "No test plan at $JMX -- pass the plan path or set QUERY_SET in config/.env" >&2; exit 1; }
command -v jmeter >/dev/null 2>&1 || { echo "jmeter not found on PATH" >&2; exit 1; }

EXTRA=()
if grep -q '<HTTPSamplerProxy ' "$JMX"; then
  : "${XMLA_ENDPOINT:?Set XMLA_ENDPOINT in config/.env}"
  EXTRA+=(-JXMLA_ENDPOINT="$XMLA_ENDPOINT")
fi
if grep -q '<JDBCSampler ' "$JMX"; then
  JDBC_JAR="$(ls vendor/jdbc/postgresql-*.jar 2>/dev/null | head -1)"
  [ -n "$JDBC_JAR" ] || { echo "No PostgreSQL JDBC driver in vendor/jdbc/ (see vendor/README.md)." >&2; exit 1; }
  SQL_PROPS="$(mktemp "${TMPDIR:-/tmp}/atscale-sql.XXXXXX")"
  trap 'rm -f "$SQL_PROPS"' EXIT
  python3 scripts/lib/sql_properties.py "$SQL_PROPS"
  EXTRA+=(-Juser.classpath="$PWD/$JDBC_JAR" -q "$SQL_PROPS")
fi
# Multi-target plans (CatalogName_N/ModelName_N) keep their own defaults.
TARGET_DESC="the plan's own catalog/model defaults"
if grep -qF '${CatalogName}' "$JMX"; then
  # The model part of ATSCALE_TABLE ("catalog/model" -> model); empty for a list.
  RUN_MODEL="$(python3 scripts/lib/_env.py --single-model)"
  [ -n "${ATSCALE_SCHEMA:-}" ] && EXTRA+=(-JCatalogName="$ATSCALE_SCHEMA")
  [ -n "$RUN_MODEL" ] && EXTRA+=(-JModelName="$RUN_MODEL")
  TARGET_DESC="CatalogName=${ATSCALE_SCHEMA:-<plan default>} ModelName=${RUN_MODEL:-<plan default>} (from config/.env)"
fi

echo "Opening $JMX in the JMeter GUI with $TARGET_DESC"
echo "Inspect / single-thread only. Do not save the plan from the GUI."
# No exec: the EXIT trap must delete the SQL properties file after JMeter closes.
jmeter -t "$JMX" ${EXTRA[@]+"${EXTRA[@]}"} -Jsample_variables=atscale_query_id
