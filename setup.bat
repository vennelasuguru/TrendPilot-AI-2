@echo off
cd /d "%~dp0"
echo Setting up TrendPilot AI 2.0...
py -3 -m venv .venv
call .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r backend\requirements.txt
if not exist .env (
  if exist "%USERPROFILE%\Downloads\TrendPilot-AI\K2_Post_Streamlit_Local-press\.env" (
    echo Migrating existing local API credentials and Meta account IDs...
    python migrate_existing.py
  ) else (
    copy .env.example .env
  )
)
if not exist data mkdir data
if not exist outputs mkdir outputs
echo.
echo Setup complete. Review .env locally, then run run.bat.
pause
