@echo off
REM update.bat - double-click to install this folder's version: copies the files to
REM the folder Claude Desktop runs and to Fusion's add-in folder, keeps a backup of
REM each one, and says what to restart. Only look: update.bat --dry-run
call "%~dp0launch.bat" update %*
pause
