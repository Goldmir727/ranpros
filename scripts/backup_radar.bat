@echo off
:: RanProS - Backup consistente de radar.db
:: Ejecutar con la aplicacion DETENIDA para evitar corrupcion de SQLite

setlocal

set "DB=data/radar.db"
set "BACKUP_DIR=data/backups"

if not exist "%DB%" (
    echo ERROR: No se encuentra %DB%
    pause
    exit /b 1
)

if not exist "%BACKUP_DIR%" mkdir "%BACKUP_DIR%"

for /f "tokens=2 delims==" %%a in ('wmic os get localdatetime /format:value') do set "ts=%%a"
set "stamp=%ts:~0,8%_%ts:~8,2%%ts:~10,2%%ts:~12,2%"

set "BACKUP_FILE=%BACKUP_DIR%\radar_%stamp%.db"

echo Creando backup consistente de %DB% -> %BACKUP_FILE%...
:: Usamos sqlite3 si esta disponible; si no, copia directa (aplicacion detenida)
where sqlite3 >nul 2>&1
if %errorlevel% equ 0 (
    sqlite3 "%DB%" ".backup %BACKUP_FILE%"
) else (
    copy "%DB%" "%BACKUP_FILE%"
)

if exist "%BACKUP_FILE%" (
    echo Backup OK: %BACKUP_FILE%
) else (
    echo ERROR: No se pudo crear el backup
    pause
    exit /b 1
)

endlocal
