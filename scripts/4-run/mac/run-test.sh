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
set -euo pipefail
cd "$(dirname "$0")/../../.."   # scripts/4-run/mac -> repo root

if [ -f config/.env ]; then
  set -a
  . config/.env
  set +a
fi

: "${XMLA_ENDPOINT:?Set XMLA_ENDPOINT in config/.env}"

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
# CatalogName/ModelName only matter to inline-mode plans (one sampler per
# query with ${CatalogName}/${ModelName} in the envelope); other plans
# ignore them. Empty values are skipped so the plan's own defaults apply.
EXTRA=()
[ -n "${ATSCALE_SCHEMA:-}" ] && EXTRA+=(-JCatalogName="$ATSCALE_SCHEMA")
[ -n "${ATSCALE_TABLE:-}" ] && EXTRA+=(-JModelName="$ATSCALE_TABLE")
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

jmeter -n -t "$JMX" \
  -JXMLA_ENDPOINT="$XMLA_ENDPOINT" ${EXTRA[@]+"${EXTRA[@]}"} \
  -Jsample_variables=atscale_query_id \
  -l results/results.jtl \
  -e -o results/jmeter-dashboard/

END="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# The XMLA URL carries the access token: store it masked, the reports copy it.
python3 -c "
import json, re
endpoint = re.sub(r'/xmla/[^/?#]+', '/xmla/<token>', '$XMLA_ENDPOINT')
with open('results/run-window.json', 'w') as f:
    json.dump({'start': '$START', 'end': '$END', 'xmla_endpoint': endpoint, 'plan': '$JMX'}, f, indent=2)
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
