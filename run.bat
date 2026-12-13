@echo off
REM Windows: run the demo migration and the tests
python -m pip install -r requirements.txt
python scripts\migrate.py --demo out\modern.db
python -m pytest -q
pause
