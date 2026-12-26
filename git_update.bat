@echo off
setlocal
title Actualizador de codigo - BotFit
color 0A

cd /d "%~dp0"
if errorlevel 1 (
    echo No se pudo abrir la carpeta del proyecto.
    goto error
)

echo ==========================================
echo Actualizando BotFit en GitHub...
echo ==========================================

git rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 (
    echo Esta carpeta no es un repositorio Git.
    goto error
)

git add -A
if errorlevel 1 (
    echo No se pudieron preparar los cambios.
    goto error
)

git diff --cached --quiet
if errorlevel 1 (
    git commit -m "Actualizacion de BotFit: %date% %time%"
    if errorlevel 1 (
        echo No se pudieron guardar los cambios en un commit.
        goto error
    )
) else (
    echo No hay cambios locales para guardar.
)

git pull --rebase origin main
if errorlevel 1 (
    echo No se pudo sincronizar con origin/main.
    echo Revisa si hay conflictos antes de volver a ejecutar este archivo.
    goto error
)

git push origin main
if errorlevel 1 (
    echo No se pudieron subir los cambios a GitHub.
    goto error
)

echo.
echo BotFit se actualizo correctamente en GitHub.
pause
exit /b 0

:error
echo.
echo La actualizacion no se completo.
pause
exit /b 1
