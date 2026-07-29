@echo off
REM Double-click this to open the LCSC BOM Pricer window.
REM Uses pythonw (no console) if available, otherwise falls back to python.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "lcsc_bom_gui.py"
) else (
    python "lcsc_bom_gui.py"
)
