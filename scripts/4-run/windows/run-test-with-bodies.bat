@echo off
setlocal
rem Same as run-test.bat, but also saves full request/response bodies to
rem results\results-with-bodies.jtl -- for debugging a failing run (e.g. to
rem see the actual SOAP Fault / HTTP error body), not for normal load runs
rem (the saved bodies make the .jtl much larger).
rem
rem Usage: scripts\4-run\windows\run-test-with-bodies.bat [path\to\plan.jmx]
rem Run this .bat directly (double-click, or `scripts\4-run\windows\run-test-with-bodies.bat`
rem from cmd OR PowerShell -- .bat files always run under cmd.exe internally,
rem so this works the same regardless of which shell launches it).

cd /d "%~dp0..\..\.."

for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('XMLA_ENDPOINT',''))"') do set "XMLA_ENDPOINT=%%i"

if "%XMLA_ENDPOINT%"=="" (
  echo Set XMLA_ENDPOINT in config\.env
  exit /b 1
)

for /f "delims=" %%i in ('python -c "import sys; sys.path.insert(0,'scripts/lib'); import _env; _env.load_env(); print(_env.os.environ.get('QUERY_SET',''))"') do set "QUERY_SET=%%i"
set "JMX=%~1"
if "%JMX%"=="" set "JMX=queries\3-ready\jmeter\%QUERY_SET%\smoketest.jmx"
if not exist "%JMX%" (
  echo No test plan at %JMX% -- run scripts\3-generate\generate-jmx.py first.
  exit /b 1
)

set "JMETER_CMD=%~dp0..\..\..\vendor\apache-jmeter-5.6.3\bin\jmeter.bat"
if not exist "%JMETER_CMD%" (
  echo Bundled JMeter not found at %JMETER_CMD%
  exit /b 1
)
set "JAVA_HOME=%~dp0..\..\..\vendor\jre-windows-x64"
set "PATH=%JAVA_HOME%\bin;%PATH%"

if not exist results mkdir results
if exist results\results-with-bodies.jtl del /q results\results-with-bodies.jtl

call "%JMETER_CMD%" -n -t "%JMX%" -JXMLA_ENDPOINT="%XMLA_ENDPOINT%" ^
  -Jjmeter.save.saveservice.response_data=true ^
  -Jjmeter.save.saveservice.output_format=xml ^
  -l results\results-with-bodies.jtl

echo Done: results\results-with-bodies.jtl
