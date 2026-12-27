@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist cle.txt (
  echo.
  echo Le fichier cle.txt est introuvable dans ce dossier.
  echo Creez-le avec le Bloc-notes : une seule ligne, votre cle Infoclimat, sans guillemets.
  echo.
  pause
  exit /b 1
)
set /p INFOCLIMAT_TOKEN=<cle.txt

where py >nul 2>nul && (set PY=py) || (set PY=python)
%PY% --version >nul 2>nul || (
  echo.
  echo Python n'est pas installe ou n'est pas reconnu.
  echo Installez-le depuis python.org en cochant "Add python.exe to PATH", puis relancez ce fichier.
  echo.
  pause
  exit /b 1
)

echo Preparation ^(premiere fois seulement : installation du module tzdata^)...
%PY% -m pip install --quiet --disable-pip-version-check tzdata

echo.
set JOURS=
set /p JOURS=Nombre de jours a recuperer (Entree = 7) : 
if "%JOURS%"=="" set JOURS=7
echo.
echo Telechargement des observations Infoclimat des %JOURS% derniers jours...
echo.
%PY% archive.py --obs-seulement --jours %JOURS%

echo.
pause
