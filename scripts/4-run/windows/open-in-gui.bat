@echo off
setlocal
rem Open a test plan in the JMeter GUI with the same properties run-test.bat
rem passes for a headless run: XMLA_ENDPOINT, CatalogName (ATSCALE_SCHEMA) and
rem ModelName (ATSCALE_TABLE) from config\.env. Without these a plan opened
rem from a bare JMeter GUI has no endpoint and the placeholder catalog, so
rem every request fails until they are typed into User Defined Variables.
rem
rem For inspecting a plan or a single-thread walk-through with View Results
rem Tree. Do NOT load-test from the GUI (use run-test.bat) and do NOT save
rem from it -- the plans are generate-jmx.py output and a GUI save rewrites
rem the file (drops defaults, changes prop types, CRLF in the SOAP bodies).
rem
rem A plan with SQL queries also gets the PostgreSQL JDBC driver and SQL_ENDPOINT,
rem SQL_USER and SQL_PAT (in a temporary properties file, deleted when JMeter exits).
rem
rem Usage: scripts\4-run\windows\open-in-gui.bat [path\to\plan.jmx]

cd /d "%~dp0..\..\.."

for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('XMLA_ENDPOINT',''))"') do set "XMLA_ENDPOINT=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('ATSCALE_SCHEMA',''))"') do set "ATSCALE_SCHEMA=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.single_model(_env.os.environ.get('ATSCALE_TABLE','')))"') do set "ATSCALE_TABLE=%%i"
for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('QUERY_SET',''))"') do set "QUERY_SET=%%i"
set "EXTRA="

set "JMX=%~1"
if "%JMX%"=="" set "JMX=queries\3-ready\jmeter\%QUERY_SET%\loadtest-10u-allqueries.jmx"
if not exist "%JMX%" (
  echo No test plan at %JMX%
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

rem Same bundled JRE + JMeter as run-test.bat (see the JMETER_BIN note there).
set "JMETER_CMD=%~dp0..\..\..\vendor\apache-jmeter-5.6.3\bin\jmeter.bat"
if not exist "%JMETER_CMD%" (
  echo Bundled JMeter not found at %JMETER_CMD%
  exit /b 1
)
set "JAVA_HOME=%~dp0..\..\..\vendor\jre-windows-x64"
set "PATH=%JAVA_HOME%\bin;%PATH%"

if not defined TARGET_ARGS (echo Opening %JMX% in the JMeter GUI with the plan's own catalog/model defaults) else (echo Opening %JMX% in the JMeter GUI with CatalogName=%ATSCALE_SCHEMA% ModelName=%ATSCALE_TABLE% ^(from config\.env^))
echo Inspect / single-thread only. Do not save the plan from the GUI.
echo This window stays open while the JMeter GUI runs; close JMeter to get the prompt back.

rem `call`, not `start`: `start "" "x.bat" -Jfoo="bar"` re-parses the quoted
rem .bat path + quoted args through a fresh cmd and fails with "The filename,
rem directory name, or volume label syntax is incorrect" / "Not enough memory
rem resources are available to process this command" (seen 2026-09-22 on
rem Windows). Same invocation shape as run-test.bat, which works.
call "%JMETER_CMD%" -t "%JMX%" -JXMLA_ENDPOINT="%XMLA_ENDPOINT%"%TARGET_ARGS%%EXTRA% -Jsample_variables=atscale_query_id
if not "%SQL_PROPS%"=="" del /q "%SQL_PROPS%"
