@echo off
setlocal
rem Windows equivalent of run-test.sh, for machines that can't install Java or
rem JMeter themselves: uses the bundled JRE + JMeter under vendor/ instead of
rem anything on PATH. NOT tested on an actual Windows machine (this repo was
rem built on macOS) -- if something doesn't work as written, that's why;
rem please report it rather than assume it's confirmed working.
rem
rem Usage: scripts\4-run\windows\run-test.bat [path\to\plan.jmx] [ramp-seconds] [mode]
rem        mode: cache (default), nocache or noaggs, see below

cd /d "%~dp0..\..\.."

for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('XMLA_ENDPOINT',''))"') do set "XMLA_ENDPOINT=%%i"

if "%XMLA_ENDPOINT%"=="" (
  echo Set XMLA_ENDPOINT in config\.env
  exit /b 1
)

rem CatalogName/ModelName only matter to inline-mode plans (${CatalogName}/
rem ${ModelName} in the envelope); other plans ignore them. Skipped if empty
rem so the plan's own defaults apply.
set "EXTRA="
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('ATSCALE_SCHEMA',''))"') do set "ATSCALE_SCHEMA=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('ATSCALE_TABLE',''))"') do set "ATSCALE_TABLE=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('QUERY_SET',''))"') do set "QUERY_SET=%%i"
if not "%ATSCALE_SCHEMA%"=="" set "EXTRA=%EXTRA% -JCatalogName="%ATSCALE_SCHEMA%""
if not "%ATSCALE_TABLE%"=="" set "EXTRA=%EXTRA% -JModelName="%ATSCALE_TABLE%""

rem Arguments after the plan, in any order:
rem   a number  overrides the plan's default ramp-up (1s/user). The
rem             loadtest-* plans read ramp time as
rem             ${__P(RampUpSeconds,${NumberOfThreads})}, so e.g.
rem             `run-test.bat loadtest-100u-allqueries.jmx 8` starts all 100
rem             users in ~8s (a burst arrival) instead of the ~100s trickle.
rem   cache     query cache, aggregate cache and aggregates on (default)
rem   nocache   no query cache and no aggregate cache; aggregates still used
rem   noaggs    nocache, and no aggregates: every query goes to the warehouse
rem The mode sets the switches of plans made by
rem scripts\3-generate\add-cache-flags.py; plans without them ignore it.
rem It also becomes RUN_LABEL (archive folder suffix) unless RUN_LABEL is set.
set "JMX=%~1"
set "RAMP_OVERRIDE="
set "CACHE_MODE=cache"
:parse_args
shift /1
if "%~1"=="" goto args_done
echo %~1| findstr /r "^[0-9][0-9]*$" >nul
if not errorlevel 1 (
  set "RAMP_OVERRIDE=%~1"
  goto parse_args
)
if /i "%~1"=="cache" set "CACHE_MODE=cache"& goto parse_args
if /i "%~1"=="nocache" set "CACHE_MODE=nocache"& goto parse_args
if /i "%~1"=="noaggs" set "CACHE_MODE=noaggs"& goto parse_args
echo Unknown argument "%~1". Use a ramp-up in seconds, cache, nocache or noaggs.
exit /b 1
:args_done

if not "%RAMP_OVERRIDE%"=="" set "EXTRA=%EXTRA% -JRampUpSeconds=%RAMP_OVERRIDE%"

rem Optional extra JMeter flags, e.g. set JMETER_ARGS=-JNumberOfLoops=2
if not "%JMETER_ARGS%"=="" set "EXTRA=%EXTRA% %JMETER_ARGS%"

rem The mode goes after JMETER_ARGS, so it wins over a leftover cache flag there.
if /i "%CACHE_MODE%"=="cache" set "EXTRA=%EXTRA% -JQueryCacheFlag=true -JUseAggregatesFlag=true -JGenerateAggregatesFlag=true"
if /i "%CACHE_MODE%"=="nocache" set "EXTRA=%EXTRA% -JQueryCacheFlag=false -JUseAggregatesFlag=true -JGenerateAggregatesFlag=true"
if /i "%CACHE_MODE%"=="noaggs" set "EXTRA=%EXTRA% -JQueryCacheFlag=false -JUseAggregatesFlag=false -JGenerateAggregatesFlag=false"
if "%RUN_LABEL%"=="" set "RUN_LABEL=%CACHE_MODE%"

if "%JMX%"=="" set "JMX=queries\3-ready\jmeter\%QUERY_SET%\loadtest-100u-allqueries.jmx"
if not exist "%JMX%" (
  echo No test plan at %JMX% -- pass the plan path, set QUERY_SET in config\.env, or run scripts\3-generate\generate-jmx.py --all-stages first.
  exit /b 1
)

rem NOTE: do not name this JMETER_BIN -- jmeter.bat itself reads an env var of
rem that exact name (expected to be its own bin\ directory, trailing slash)
rem to build "%JMETER_BIN%ApacheJMeter.jar". Reusing the name here for the
rem path to jmeter.bat clobbers that and breaks the jar path (observed:
rem "Unable to access jarfile ...\jmeter.batApacheJMeter.jar").
set "JMETER_CMD=%~dp0..\..\..\vendor\apache-jmeter-5.6.3\bin\jmeter.bat"
if not exist "%JMETER_CMD%" (
  echo Bundled JMeter not found at %JMETER_CMD%
  exit /b 1
)
set "JAVA_HOME=%~dp0..\..\..\vendor\jre-windows-x64"
set "PATH=%JAVA_HOME%\bin;%PATH%"

rem jmeter.bat defaults HEAP to -Xms1g -Xmx1g, which is not enough for 100
rem concurrent threads each holding a full XMLA/DAX SOAP response in memory
rem for the Regex Extractor (query-id correlation) -- confirmed live
rem (2026-09-21): a 100-user run OOM'd 46 of 100 threads mid-test
rem (java.lang.OutOfMemoryError: Java heap space in RegexExtractor), killing
rem those threads outright and silently dropping the queries they hadn't
rem gotten to yet (results showed 3422/4000 samples, not a real 100% pass).
if not defined HEAP set "HEAP=-Xms1g -Xmx4g -XX:MaxMetaspaceSize=256m"

if not exist results mkdir results
if exist results\results.jtl del /q results\results.jtl
if exist results\jmeter-dashboard rmdir /s /q results\jmeter-dashboard

for /f "delims=" %%i in ('python -c "import time; print(time.strftime('%%Y-%%m-%%dT%%H:%%M:%%SZ', time.gmtime()))"') do set "START=%%i"

call "%JMETER_CMD%" -n -t "%JMX%" -JXMLA_ENDPOINT="%XMLA_ENDPOINT%"%EXTRA% -Jsample_variables=atscale_query_id -l results\results.jtl -e -o results\jmeter-dashboard\

for /f "delims=" %%i in ('python -c "import time; print(time.strftime('%%Y-%%m-%%dT%%H:%%M:%%SZ', time.gmtime()))"') do set "END=%%i"

python -c "import json, os; json.dump({'start': os.environ['START'], 'end': os.environ['END'], 'xmla_endpoint': __import__('re').sub(r'/xmla/[^/?#]+', '/xmla/<token>', os.environ['XMLA_ENDPOINT']), 'plan': os.environ['JMX'].replace(chr(92), '/')}, open('results/run-window.json', 'w'), indent=2)"

echo Run window: %START% -^> %END% (results\run-window.json)

rem Diagnose -> report -> archive (scripts\5-report\process-results.py): pulls AtScale
rem query diagnostics when config\.env has the API credentials, builds the
rem reports, and copies the run to results-archive\<timestamp>_<plan>[_<label>]\.
rem Optional: set RUN_LABEL=cache warm    (archive folder suffix)
rem           set PROCESS_RESULTS_ARGS=--insecure   (extra flags, see the script)
set "LABEL_ARGS="
if not "%RUN_LABEL%"=="" set "LABEL_ARGS=--label "%RUN_LABEL%""
echo JMeter dashboard: results\jmeter-dashboard\index.html
python scripts\5-report\process-results.py --jmx "%JMX%" %LABEL_ARGS% %PROCESS_RESULTS_ARGS%
