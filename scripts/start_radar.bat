@echo off
:: RanProS - Arranque del radar en Windows
:: Ejecutar desde la raiz del proyecto con el entorno virtual activado

setlocal

if not exist "env\Scripts\activate.bat" (
    echo ERROR: No se encuentra el entorno virtual en env\
    echo Ejecuta primero: python -m venv env
    pause
    exit /b 1
)

call env\Scripts\activate.bat

if not exist ".env" (
    echo ADVERTENCIA: No se encuentra .env
    echo Copia .env.example a .env y rellena las credenciales antes de continuar.
    pause
)

echo Iniciando RanProS...
python -u main.py

endlocal
