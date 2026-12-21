# Data Logger (backend workspace)

Folder layout
- `logger.py`      1 s acquisition -> SQLite (runs on the Pi; `--simulate` works anywhere)
- `config.py`      all settings, read from `.env`
- `api.py`         FastAPI backend (starter)
- `alarms.py`, `exports.py`, `maintenance.py`, `chatbot.py`   added next
- `tools/`         helper scripts (fake-data generator etc.)
- `tests/`         automatic tests (`pytest`)
- `data/`          databases (not saved to Git)   `reports/`  generated exports

Quick start (Windows PowerShell, inside this folder)
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    pip install -r requirements.txt
    copy .env.example .env
    pytest
    uvicorn api:app --reload        # then open http://127.0.0.1:8000/docs

