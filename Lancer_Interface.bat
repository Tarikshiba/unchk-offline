@echo off
chcp 65001 >nul
title unchk-offline : Interface Graphique Locale
cd /d "%~dp0"

where python >nul 2>&1
if %errorlevel%==0 (
    python unchk_offline.py --gui
    goto :end
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 unchk_offline.py --gui
    goto :end
)

echo.
echo [ERREUR] Python 3 n'est pas encore installe sur cet ordinateur.
echo.
echo 1. Telecharge Python sur : https://www.python.org/downloads/
echo 2. Coche bien la case "Add python.exe to PATH" avant d'installer.
echo 3. Relance ensuite ce fichier !
echo.
echo (Ou telecharge directement la version .exe sans Python dans GitHub Releases.)
echo.
pause

:end
