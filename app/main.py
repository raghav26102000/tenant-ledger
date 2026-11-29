from contextlib import asynccontextmanager
from datetime import date
from typing import NamedTuple

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Response

from . import db, service
from .service import Conflict, NotFound, RowError


@asynccontextmanager
async def lifespan(app):
    db.init()
    yield


app = FastAPI(title="Tenant Ledger", lifespan=lifespan)


class Principal(NamedTuple):
    firm_id: int
    role: str
    label: str


def principal(x_api_key: str | None = Header(default=None)) -> Principal:
    if not x_api_key:
        raise HTTPException(401, "missing X-API-Key")
    with db.read_conn() as conn:
        row = conn.execute("SELECT firm_id, role, label FROM api_keys WHERE key_hash=?",
                           (db.hash_key(x_api_key),)).fetchone()
    if not row:
        raise HTTPException(401, "invalid API key")
    return Principal(row["firm_id"], row["role"], row["label"])


def require(*roles):
    def dep(p: Principal = Depends(principal)) -> Principal:
        if p.role not in roles:
            raise HTTPException(403, f"role '{p.role}' not allowed here")
        return p
    return dep


def parse_as_of(as_of: str | None):
    if not as_of:
        return None
    try:
        return date.fromisoformat(as_of).isoformat()
    except ValueError:
        raise HTTPException(422, "as_of must be YYYY-MM-DD")


@app.post("/transactions")
def create_transaction(response: Response, body: dict = Body(...),
                       p: Principal = Depends(require("write"))):
    try:
        v = service.validate(body)
        with db.write_tx() as conn:
            status, row = service.insert(conn, p.firm_id, p.label, v)
    except RowError as e:
        raise HTTPException(422, str(e))
    response.status_code = 201 if status == "created" else 200
    return {"status": status, "transaction": service.present(row)}


@app.post("/transactions/bulk")
def bulk(body: dict = Body(...), p: Principal = Depends(require("write"))):
    rows = body.get("rows")
    if not isinstance(rows, list) or not 0 < len(rows) <= 1000:
        raise HTTPException(422, "rows must be a list of 1-1000 items")
    results = []
    with db.write_tx() as conn:           # one lock, one commit, bad rows never touch the DB
        for i, raw in enumerate(rows):
            try:
                status, row = service.insert(conn, p.firm_id, p.label, service.validate(raw))
                results.append({"row": i, "status": status, "id": row["id"],
                                "flags": [f for f in row["flags"].split(",") if f]})
            except RowError as e:
                results.append({"row": i, "status": "rejected", "error": str(e)})
        summary = {s: sum(r["status"] == s for r in results)
                   for s in ("created", "duplicate", "rejected")}
        service.audit(conn, p.firm_id, p.label, "txn.bulk", summary)
    return {"summary": summary, "results": results}


@app.post("/transactions/{txn_id}/reverse", status_code=201)
def reverse(txn_id: int, body: dict = Body(default={}),
            p: Principal = Depends(require("write"))):
    try:
        with db.write_tx() as conn:
            row = service.reverse(conn, p.firm_id, p.label, txn_id, body.get("reason"))
    except NotFound as e:
        raise HTTPException(404, str(e))
    except Conflict as e:
        raise HTTPException(409, str(e))
    except RowError as e:
        raise HTTPException(422, str(e))
    return service.present(row)


@app.get("/clients/{client_ref}/balance")
def get_balance(client_ref: str, as_of: str | None = None,
                p: Principal = Depends(require("write", "read", "support"))):
    with db.read_conn() as conn:
        return {"client_ref": client_ref, "as_of": parse_as_of(as_of),
                "balances": service.balances(conn, p.firm_id, client_ref, parse_as_of(as_of))}


@app.get("/clients/{client_ref}/transactions")
def history(client_ref: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
            p: Principal = Depends(require("write", "read"))):
    with db.read_conn() as conn:
        rows = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND client_ref=? "
                            "ORDER BY id LIMIT ? OFFSET ?",
                            (p.firm_id, client_ref, limit, offset)).fetchall()
    return {"transactions": [service.present(r) for r in rows]}


@app.get("/clients/{client_ref}/summary")
def summary(client_ref: str, currency: str | None = None,
            p: Principal = Depends(require("write", "read"))):
    cur = currency.upper() if currency else None
    with db.read_conn() as conn:
        return {"months": service.monthly_summary(conn, p.firm_id, client_ref, cur)}


@app.get("/audit")
def audit_log(limit: int = Query(100, ge=1, le=500),
              p: Principal = Depends(require("write", "read"))):
    with db.read_conn() as conn:
        rows = conn.execute("SELECT id, actor, action, detail, at FROM audit_log "
                            "WHERE firm_id=? ORDER BY id DESC LIMIT ?",
                            (p.firm_id, limit)).fetchall()
    return {"entries": [dict(r) for r in rows]}