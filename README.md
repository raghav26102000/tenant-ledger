Python 3.11+ (developed on 3.14). Setup: python -m venv .venv, activate it, then pip install -r requirements.txt
python -m app.seed          # creates ledger.db and prints demo API keys (write, read, support)
uvicorn app.main:app        # interactive docs at http://localhost:8000/docs
pytest -q                   # runs the 15 tests
Auth: send an X-API-Key header. Roles: write, read, support (support sees balances only).