from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.routes import (
    customers_router,
    ledger_router,
    merchants_router,
    payments_router,
    refunds_router,
    webhooks_router,
)
from app.db.session import get_db

app = FastAPI(title="PayFlow")
app.include_router(merchants_router)
app.include_router(customers_router)
app.include_router(payments_router)
app.include_router(refunds_router)
app.include_router(ledger_router)
app.include_router(webhooks_router)


@app.get("/health")
def health_check():
    return {"status": "ok", "service": "payflow"}


@app.get("/health/db")
def database_health_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "connected"}
