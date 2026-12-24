@echo off
setlocal
cd /d "%~dp0"
if not defined TYPESAFE_API_KEY (
  echo TYPESAFE_API_KEY missing. Starting in local mode.
)
set "TDE_JEV=1"
if not defined TDE_JEV_VISION set "TDE_JEV_VISION=0"
call start-tw.cmd %*
