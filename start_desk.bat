@echo off
cd /d "%~dp0"
python -c "import yfinance" 2>/dev/null || python -m pip install -q yfinance
python options_panel.py --desk
pause
