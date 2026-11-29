# -ProfilePlusBackend

FastAPI + SQLAlchemy Async + ARQ backend for **ProfilePulse**.

## Run Locally

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
alembic upgrade head
python -m app.core.seed
uvicorn app.main:app --reload --port 8000
```

## Background Worker

```powershell
arq app.workers.monitoring_worker.WorkerSettings
```
