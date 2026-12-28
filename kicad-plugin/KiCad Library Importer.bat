@echo off
rem Opens KiCad Library Importer with the Python bundled with KiCad (newest of 7 - 10).
rem Set KICAD_PYTHON to the full path of pythonw.exe if KiCad is installed elsewhere.
setlocal EnableExtensions DisableDelayedExpansion
set "PY="
set "BEST=0"
if defined KICAD_PYTHON if exist "%KICAD_PYTHON%" set "PY=%KICAD_PYTHON%"
if defined PY goto run
call :scan "%ProgramFiles%\KiCad"
call :scan "%LOCALAPPDATA%\Programs\KiCad"
if defined PY goto run
echo KiCad 7 - 10 was not found.
echo Set the KICAD_PYTHON environment variable to pythonw.exe in the "bin" folder of KiCad.
if not defined KLI_PRINT pause
exit /b 1

:run
if defined KLI_PRINT (
  echo "%PY%"
  exit /b 0
)
start "" "%PY%" "%~dp0standalone.py" %*
exit /b 0

:scan
if not exist "%~1\" exit /b 0
for /d %%V in ("%~1\*") do if exist "%%~V\bin\pythonw.exe" call :check "%%~V" "%%~nxV"
exit /b 0

:check
set "MAJOR=0"
for /f "tokens=1 delims=." %%M in ("%~2") do set "MAJOR=%%M"
echo %MAJOR%| findstr /r "^[0-9][0-9]*$" >nul || exit /b 0
rem KiCad 11 and later have no pcbnew Python module.
if %MAJOR% GTR 10 exit /b 0
if %MAJOR% GTR %BEST% (
  set "BEST=%MAJOR%"
  set "PY=%~1\bin\pythonw.exe"
)
exit /b 0
