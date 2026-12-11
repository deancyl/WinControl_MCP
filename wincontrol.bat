@echo off
setlocal
"%~dp0.venv\Scripts\python.exe" "%~dp0delegate_cli.py" %*
exit /b %ERRORLEVEL%
