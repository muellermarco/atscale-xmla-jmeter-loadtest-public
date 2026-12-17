#!/usr/bin/env bash
# Headless JMeter run of the generated test plan, then the whole results
# pipeline in one go: records the exact start/end timestamps to
# results/run-window.json, and hands over to scripts/5-report/process-results.py,
# which pulls AtScale's query diagnostics (when config/.env has the API
# credentials), builds the reports, and copies the finished run to
# results-archive/<timestamp>_<plan>[_<label>]/.
#
# Usage: scripts/4-run/mac/run-test.sh [path/to/plan.jmx] [ramp-seconds] [mode]
# Defaults to the 100-user all-queries plan; pass an alternate .jmx (e.g.
# queries/3-ready/jmeter/smoketest.jmx) to run that instead.
# Arguments after the plan, in any order:
#   a number  -JRampUpSeconds=N, overrides the plan's ramp-up
#   cache     query cache, aggregate cache and aggregates on (default)
#   nocache   no query cache and no aggregate cache; aggregates still used
#   noaggs    nocache, and no aggregates: every query goes to the warehouse
# The mode sets the switches of plans made by
# scripts/3-generate/add-cache-flags.py; plans without them ignore it.
#
# Optional environment:
#   RUN_LABEL="cache warm"        suffix for the archive folder name
#                                 (default: the mode, e.g. "nocache")
#   PROCESS_RESULTS_ARGS="..."    extra flags for process-results.py, e.g.
#                                 "--insecure" or "--skip-diagnostics" or
#                                 "--report-args '--sla-p95-ms 5000'"
#   HEAP="-Xms1g -Xmx4g ..."      JMeter heap (see README, 100 users need 4 GB)
#
# A plan with SQL queries (JDBC samplers) also needs SQL_ENDPOINT, SQL_USER and
# SQL_PAT in config/.env and the PostgreSQL JDBC driver in vendor/jdbc/. They
# go to JMeter in a temporary properties file, not on the command line.
set -euo pipefail
cd "$(dirname "$0")/../../.."   # scripts/4-run/mac -> repo root

# Through the Python loader: the shell cannot read unquoted values with spaces.
if [ -f config/.env ]; then
  _env_exports="$(python3 scripts/lib/_env.py --shell)"
  eval "$_env_exports"
fi

JMX="${1:-queries/3-ready/jmeter/${QUERY_SET:-<QUERY_SET>}/loadtest-100u-allqueries.jmx}"
[ $# -gt 0 ] && shift
RAMP_OVERRIDE=""
CACHE_MODE="cache"
for arg in "$@"; do
  case "$(printf '%s' "$arg" | tr '[:upper:]' '[:lower:]')" in
    cache|nocache|noaggs) CACHE_MODE="$(printf '%s' "$arg" | tr '[:upper:]' '[:lower:]')" ;;
    *[!0-9]*|"") echo "Unknown argument \"$arg\". Use a ramp-up in seconds, cache, nocache or noaggs." >&2; exit 1 ;;
    *) RAMP_OVERRIDE="$arg" ;;
  esac
done
RUN_LABEL="${RUN_LABEL:-$CACHE_MODE}"
if [ ! -f "$JMX" ]; then
  echo "No test plan at $JMX -- pass the plan path, set QUERY_SET in config/.env, or run scripts/3-generate/generate-jmx.py --all-stages first." >&2
  exit 1
fi

# Each endpoint is needed only when the plan has requests for it.
HAS_XMLA=0; HAS_SQL=0
grep -q '<HTTPSamplerProxy ' "$JMX" && HAS_XMLA=1
grep -q '<JDBCSampler ' "$JMX" && HAS_SQL=1
if [ "$HAS_XMLA" = 1 ]; then
  : "${XMLA_ENDPOINT:?Set XMLA_ENDPOINT in config/.env}"
fi

if ! command -v jmeter >/dev/null 2>&1; then
  echo "jmeter not found on PATH. Install JMeter and the bzm Custom Thread Groups" >&2
  echo "plugin (jpgc-casutg) via the Plugins Manager -- see README." >&2
  exit 1
fi

mkdir -p results
rm -f results/results.jtl
rm -rf results/jmeter-dashboard

START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# sample_variables adds atscale_query_id (captured by the Regex Extractor in
# each sampler) as an extra column in results.jtl, so build-report.py can
# join client samples to AtScale's query log by exact id instead of by
# timestamp-bucketing into a stage window.
# CatalogName/ModelName only matter to one-target inline-mode plans (one
# sampler per query with ${CatalogName}/${ModelName} in the envelope); other
# plans ignore them. Multi-target plans use CatalogName_N/ModelName_N with
# defaults from the query set: override those in JMETER_ARGS, e.g.
# JMETER_ARGS="-JCatalogName_2=my_catalog_dev". Empty values are skipped so
# the plan's own defaults apply.
EXTRA=()
[ -n "${XMLA_ENDPOINT:-}" ] && EXTRA+=(-JXMLA_ENDPOINT="$XMLA_ENDPOINT")
SQL_PROPS=""
if [ "$HAS_SQL" = 1 ]; then
  JDBC_JAR="$(ls vendor/jdbc/postgresql-*.jar 2>/dev/null | head -1)"
  [ -n "$JDBC_JAR" ] || { echo "No PostgreSQL JDBC driver in vendor/jdbc/ (see vendor/README.md)." >&2; exit 1; }
  SQL_PROPS="$(mktemp "${TMPDIR:-/tmp}/atscale-sql.XXXXXX")"
  trap 'rm -f "$SQL_PROPS"' EXIT
  python3 scripts/lib/sql_properties.py "$SQL_PROPS"
  EXTRA+=(-Juser.classpath="$PWD/$JDBC_JAR" -q "$SQL_PROPS")
fi
if grep -qF '${CatalogName}' "$JMX"; then
  # The model part of ATSCALE_TABLE ("catalog/model" -> model); empty for a list.
  RUN_MODEL="$(python3 scripts/lib/_env.py --single-model)"
  [ -n "${ATSCALE_SCHEMA:-}" ] && EXTRA+=(-JCatalogName="$ATSCALE_SCHEMA")
  [ -n "$RUN_MODEL" ] && EXTRA+=(-JModelName="$RUN_MODEL")
fi
[ -n "$RAMP_OVERRIDE" ] && EXTRA+=(-JRampUpSeconds="$RAMP_OVERRIDE")
# Optional extra JMeter flags, e.g. JMETER_ARGS="-JNumberOfLoops=2"
if [ -n "${JMETER_ARGS:-}" ]; then
  read -r -a _jmeter_args <<< "$JMETER_ARGS"
  EXTRA+=("${_jmeter_args[@]}")
fi
# The mode goes after JMETER_ARGS, so it wins over a leftover cache flag there.
case "$CACHE_MODE" in
  cache)   EXTRA+=(-JQueryCacheFlag=true -JUseAggregatesFlag=true -JGenerateAggregatesFlag=true) ;;
  nocache) EXTRA+=(-JQueryCacheFlag=false -JUseAggregatesFlag=true -JGenerateAggregatesFlag=true) ;;
  noaggs)  EXTRA+=(-JQueryCacheFlag=false -JUseAggregatesFlag=false -JGenerateAggregatesFlag=false) ;;
esac

# No URL column in results.jtl: the XMLA URL carries the access token.
jmeter -n -t "$JMX" \
  ${EXTRA[@]+"${EXTRA[@]}"} \
  -Jsample_variables=atscale_query_id \
  -Jjmeter.save.saveservice.url=false \
  -l results/results.jtl \
  -e -o results/jmeter-dashboard/

END="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# A failed SQL session setting (set use_local_cache / create_aggregates) is only
# a WARN line in jmeter.log and does not fail the query: say so on the console.
if [ "$HAS_SQL" = 1 ] && [ -f jmeter.log ]; then
  SQL_SET_ERRORS="$(grep -c 'SQL Problem in SQL session' jmeter.log || true)"
  if [ "${SQL_SET_ERRORS:-0}" -gt 0 ]; then
    echo "WARNING: $SQL_SET_ERRORS SQL session settings failed (see jmeter.log). The SQL queries ran," >&2
    echo "         but the cache mode \"$CACHE_MODE\" may not have reached them." >&2
  fi
fi

# The XMLA URL carries the access token: store it masked, the reports copy it.
# The SQL endpoint is stored without its query string (it can hold a password).
START="$START" END="$END" JMX="$JMX" HAS_SQL="$HAS_SQL" python3 -c "
import json, os, re
env = os.environ
info = {'start': env['START'], 'end': env['END'],
        'xmla_endpoint': re.sub(r'/xmla/[^/?#]+', '/xmla/<token>', env.get('XMLA_ENDPOINT', '')),
        'plan': env['JMX']}
if env['HAS_SQL'] == '1':
    info['sql_endpoint'] = env.get('SQL_ENDPOINT', '').split('?')[0]
with open('results/run-window.json', 'w') as f:
    json.dump(info, f, indent=2)
"

echo "Run window: $START -> $END (results/run-window.json)"

# Diagnose -> report -> archive. PROCESS_RESULTS_ARGS is shell-parsed
# (quotes respected) so several flags can be passed in one variable.
# ${ARR[@]+"${ARR[@]}"} because macOS bash 3.2 treats an empty array as
# unbound under set -u and would abort before process-results.py runs.
LABEL_ARGS=()
[ -n "${RUN_LABEL:-}" ] && LABEL_ARGS+=(--label "$RUN_LABEL")
eval "PR_ARGS=(${PROCESS_RESULTS_ARGS:-})"
python3 scripts/5-report/process-results.py --jmx "$JMX" ${LABEL_ARGS[@]+"${LABEL_ARGS[@]}"} ${PR_ARGS[@]+"${PR_ARGS[@]}"}
