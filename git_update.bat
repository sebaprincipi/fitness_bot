@echo off
title Actualizador de Codigo - Highlights
color 0A

echo ==========================================
echo 0. Reparando y limpiando referencias de Git...
echo ==========================================
rem Elimina desktop.ini recursivamente dentro de .git y en la carpeta raiz
del /f /q /s /a:h .git\desktop.ini >nul 2>&1
del /f /q /a:h desktop.ini >nul 2>&1

rem Empaqueta y remueve referencias huérfanas
call git pack-refs --all --prune >nul 2>&1

echo.
echo ==========================================
echo 1. Guardando cambios locales...
echo ==========================================
rem Usa -A para rastrear agregados, cambios y eliminaciones
git add -A
git commit -m "Actualizacion de codigo: %date% %time%"

echo.
echo ==========================================
echo 2. Sincronizando con GitHub...
echo ==========================================
git pull origin main --rebase

echo.
echo ==========================================
echo 3. Subiendo a GitHub...
echo ==========================================
git push origin main

echo.
echo ==========================================
echo  Codigo actualizado con exito.
echo ==========================================
pause