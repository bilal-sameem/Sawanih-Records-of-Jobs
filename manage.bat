@echo off
rem Runs any manage.py command with the right settings. Example:  manage.bat createsuperuser
cd /d "%~dp0"
set SAWANIH_DEBUG=1
call venv\Scripts\activate
python manage.py %*
