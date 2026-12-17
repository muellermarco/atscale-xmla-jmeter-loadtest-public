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
rem A plan with SQL queries (JDBC samplers) also needs SQL_ENDPOINT, SQL_USER and
rem SQL_PAT in config\.env and the PostgreSQL JDBC driver in vendor\jdbc\. They go
rem to JMeter in a temporary properties file, not on the command line.

cd /d "%~dp0..\..\.."

for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('XMLA_ENDPOINT',''))"') do set "XMLA_ENDPOINT=%%i"

rem CatalogName/ModelName only matter to one-target inline-mode plans
rem (${CatalogName}/${ModelName} in the envelope); other plans ignore them.
rem Skipped if empty so the plan's own defaults apply. See TARGET_ARGS below.
rem Multi-target plans: override CatalogName_N/ModelName_N in JMETER_ARGS,
rem e.g. set JMETER_ARGS=-JCatalogName_2=my_catalog_dev
set "EXTRA="
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('ATSCALE_SCHEMA',''))"') do set "ATSCALE_SCHEMA=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.single_model(_env.os.environ.get('ATSCALE_TABLE','')))"') do set "ATSCALE_TABLE=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('QUERY_SET',''))"') do set "QUERY_SET=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('SQL_ENDPOINT','').split('?')[0])"') do set "SQL_ENDPOINT=%%i"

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

rem One-target plans use ${CatalogName}/${ModelName}: pass ATSCALE_SCHEMA and
rem ATSCALE_TABLE from config\.env. Multi-target plans use CatalogName_N/
rem ModelName_N with defaults from the query set; they get nothing here.
set "TARGET_ARGS="
findstr /l /c:"${CatalogName}" "%JMX%" >nul || goto target_done
if not "%ATSCALE_SCHEMA%"=="" set "TARGET_ARGS= -JCatalogName="%ATSCALE_SCHEMA%""
if not "%ATSCALE_TABLE%"=="" set "TARGET_ARGS=%TARGET_ARGS% -JModelName="%ATSCALE_TABLE%""
:target_done

rem Each endpoint is needed only when the plan has requests for it.
set "HAS_XMLA=0"
set "HAS_SQL=0"
findstr /c:"<HTTPSamplerProxy " "%JMX%" >nul && set "HAS_XMLA=1"
findstr /c:"<JDBCSampler " "%JMX%" >nul && set "HAS_SQL=1"
if "%HAS_XMLA%"=="1" if "%XMLA_ENDPOINT%"=="" echo Set XMLA_ENDPOINT in config\.env& exit /b 1

set "SQL_PROPS="
set "JDBC_JAR="
if "%HAS_SQL%"=="0" goto sql_done
for %%f in (vendor\jdbc\postgresql-*.jar) do set "JDBC_JAR=%CD%\%%f"
if "%JDBC_JAR%"=="" echo No PostgreSQL JDBC driver in vendor\jdbc\ (see vendor\README.md).& exit /b 1
set "SQL_PROPS=%TEMP%\atscale-sql-%RANDOM%%RANDOM%.properties"
python scripts\lib\sql_properties.py "%SQL_PROPS%"
if errorlevel 1 exit /b 1
set "EXTRA=%EXTRA% -Juser.classpath="%JDBC_JAR%" -q "%SQL_PROPS%""
:sql_done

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

rem No URL column in results.jtl: the XMLA URL carries the access token.
call "%JMETER_CMD%" -n -t "%JMX%" -JXMLA_ENDPOINT="%XMLA_ENDPOINT%"%TARGET_ARGS%%EXTRA% -Jsample_variables=atscale_query_id -Jjmeter.save.saveservice.url=false -l results\results.jtl -e -o results\jmeter-dashboard\
if not "%SQL_PROPS%"=="" del /q "%SQL_PROPS%"
rem A failed SQL session setting is only a WARN line in jmeter.log: say so here.
if "%HAS_SQL%"=="1" findstr /c:"SQL Problem in SQL session" jmeter.log >nul 2>&1 && echo WARNING: SQL session settings failed, see jmeter.log. The cache mode "%CACHE_MODE%" may not have reached the SQL queries.

for /f "delims=" %%i in ('python -c "import time; print(time.strftime('%%Y-%%m-%%dT%%H:%%M:%%SZ', time.gmtime()))"') do set "END=%%i"

rem The XMLA token is masked; the SQL endpoint is stored without its query string.
python -c "import json, os, re; e = os.environ; info = {'start': e['START'], 'end': e['END'], 'xmla_endpoint': re.sub(r'/xmla/[^/?#]+', '/xmla/<token>', e.get('XMLA_ENDPOINT', '')), 'plan': e['JMX'].replace(chr(92), '/')}; info.update({'sql_endpoint': e.get('SQL_ENDPOINT', '').split('?')[0]} if e.get('HAS_SQL') == '1' else {}); json.dump(info, open('results/run-window.json', 'w'), indent=2)"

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
