@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "FHD_SCRIPTS=%~dp0..\scripts"

if exist "%FHD_SCRIPTS%\docker-postgres-for-fhd.cmd" (
  call "%FHD_SCRIPTS%\docker-postgres-for-fhd.cmd"
) else (
  echo [WARN] Missing script: %FHD_SCRIPTS%\docker-postgres-for-fhd.cmd
)

if exist "%FHD_SCRIPTS%\fhd-set-database-url.cmd" (
  call "%FHD_SCRIPTS%\fhd-set-database-url.cmd"
) else (
  echo [WARN] Missing script: %FHD_SCRIPTS%\fhd-set-database-url.cmd
)

REM Per-Mod database creation and migration are retired. Preserve existing stores.
echo [INFO] Starting the shared host; database selection follows its explicit configuration.

REM Updated 2026-04-17: FastAPI now runs on unified port 5000 (backend.http_app:8000 deleted)
REM Vite dev server (frontend port 5001) proxies /api to FastAPI port 5000
call "%~dp0xcagi-backend.cmd"
exit /b %errorlevel%
