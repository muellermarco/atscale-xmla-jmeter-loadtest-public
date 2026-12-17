@echo off
rem loadtest launcher for Windows: runs scripts\loadtest.py with all arguments.
rem It uses Python 3.10 or newer from PATH (python or py -3). Without one, it
rem unpacks the bundled Python from vendor\ into vendor\python\ once and uses
rem that, so the test needs no installation. See README "Quick start".
rem Usage: loadtest.bat <command> [options]     loadtest.bat --help
setlocal
set "ROOT=%~dp0"
set "PY="
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY call :bundled
if not defined PY exit /b 1
%PY% "%ROOT%scripts\loadtest.py" %*
exit /b %errorlevel%

:bundled
set "BPY=%ROOT%vendor\python"
set "BZIP=%ROOT%vendor\python-3.14.10-embed-amd64.zip"
if exist "%BPY%\python.exe" goto bundled_ready
if not exist "%BZIP%" echo No Python found and no bundled Python in vendor\. Install Python 3.10 or newer.& exit /b 1
echo Unpacking the bundled Python into vendor\python\ (only the first time) ...
if not exist "%BPY%" mkdir "%BPY%"
tar -xf "%BZIP%" -C "%BPY%" >nul 2>&1
if not exist "%BPY%\python.exe" powershell -NoProfile -Command "Expand-Archive -Force -LiteralPath $env:BZIP -DestinationPath $env:BPY"
if not exist "%BPY%\python.exe" echo Could not unpack %BZIP%. Unzip it into vendor\python\ by hand.& exit /b 1
:bundled_ready
set PY="%BPY%\python.exe"
set "PATH=%BPY%;%PATH%"
exit /b 0
