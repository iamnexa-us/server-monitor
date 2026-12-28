@echo off
rem server-monitor — shim padrao Max: chamavel de qualquer terminal pelo nome.
rem Instalado em %LOCALAPPDATA%\server-monitor\bin (no PATH do usuario);
rem tambem funciona direto da pasta do repo (dev).
if exist "%~dp0server-monitor-win.py" (
  python "%~dp0server-monitor-win.py" %*
) else (
  python "%~dp0..\server-monitor-win.py" %*
)
exit /b %ERRORLEVEL%
