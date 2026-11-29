import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app import db, service
from app.main import app


def H(k):
    return {"X-API-Key": k}


def tx(**o):
    base = dict(client_ref="c1", type="deposit", amount="100.00",
                currency="USD", effective_date="2025-01-10")
    base.update(o)
    return base


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    db.init()
    keys = dict(a=db.create_key("A", "write", "a-writer"),
                a_read=db.create_key("A", "read", "a-reader"),
                a_support=db.create_key("A", "support", "a-support"),
                b=db.create_key("B", "write", "b-writer"))
    with TestClient(app) as c:
        yield c, keys


def test_tenant_isolation(env):
    c, k = env
    tid = c.post("/transactions", json=tx(), headers=H(k["a"])).json()["transaction"]["id"]
    assert c.get("/clients/c1/balance", headers=H(k["b"])).json()["balances"] == {}
    assert c.get("/clients/c1/transactions", headers=H(k["b"])).json()["transactions"] == []
    assert c.post(f"/transactions/{tid}/reverse", headers=H(k["b"])).status_code == 404
    assert c.get("/audit", headers=H(k["b"])).json()["entries"] == []


def test_same_external_id_is_idempotent_across_firms_independent(env):
    c, k = env
    r1 = c.post("/transactions", json=tx(external_id="X1"), headers=H(k["a"]))
    r2 = c.post("/transactions", json=tx(external_id="X1"), headers=H(k["a"]))
    r3 = c.post("/transactions", json=tx(external_id="X1"), headers=H(k["b"]))
    assert (r1.status_code, r2.status_code, r3.status_code) == (201, 200, 201)
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "100.00"}


def test_external_id_reuse_with_different_payload_rejected(env):
    c, k = env
    c.post("/transactions", json=tx(external_id="X1"), headers=H(k["a"]))
    r = c.post("/transactions", json=tx(external_id="X1", amount="999.00"), headers=H(k["a"]))
    assert r.status_code == 422


def test_bulk_partial_success_and_resend_is_safe(env):
    c, k = env
    rows = [tx(external_id="r0"), tx(amount="-5", external_id="r1"),
            tx(currency="XXX", external_id="r2"), tx(effective_date="2999-01-01", external_id="r3"),
            tx(client_ref="", external_id="r4"), tx(amount="10.00", external_id="r5")]
    first = c.post("/transactions/bulk", json={"rows": rows}, headers=H(k["a"])).json()
    assert first["summary"] == {"created": 2, "duplicate": 0, "rejected": 4}
    again = c.post("/transactions/bulk", json={"rows": rows}, headers=H(k["a"])).json()
    assert again["summary"] == {"created": 0, "duplicate": 2, "rejected": 4}
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "110.00"}


def test_money_precision(env):
    c, k = env
    for i in range(3):
        c.post("/transactions", json=tx(amount="0.10", external_id=f"p{i}"), headers=H(k["a"]))
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "0.30"}
    assert c.post("/transactions", json=tx(amount="1.001"), headers=H(k["a"])).status_code == 422
    assert c.post("/transactions", json=tx(currency="JPY", amount="10.5"),
                  headers=H(k["a"])).status_code == 422


def test_insufficient_funds(env):
    c, k = env
    c.post("/transactions", json=tx(amount="50.00"), headers=H(k["a"]))
    r = c.post("/transactions", json=tx(type="withdrawal", amount="50.01"), headers=H(k["a"]))
    assert r.status_code == 422


def test_concurrent_withdrawals_never_overdraw(env):
    c, k = env
    c.post("/transactions", json=tx(amount="100.00"), headers=H(k["a"]))
    with db.read_conn() as conn:
        fid = conn.execute("SELECT id FROM firms WHERE name='A'").fetchone()[0]
    results = []

    def worker(i):
        try:
            with db.write_tx() as conn:
                service.insert(conn, fid, "t", service.validate(
                    tx(type="withdrawal", amount="10.00", external_id=f"w{i}")))
            results.append(True)
        except service.RowError:
            results.append(False)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(25)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(results) == 10
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "0.00"}


def test_ledger_and_audit_are_append_only(env):
    c, k = env
    c.post("/transactions", json=tx(), headers=H(k["a"]))
    conn = db.connect()
    for sql in ("UPDATE transactions SET amount_minor=1", "DELETE FROM transactions",
                "UPDATE audit_log SET actor='x'", "DELETE FROM audit_log"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)
    conn.close()


def test_reversal_flow(env):
    c, k = env
    tid = c.post("/transactions", json=tx(), headers=H(k["a"])).json()["transaction"]["id"]
    r = c.post(f"/transactions/{tid}/reverse", json={"reason": "typo"}, headers=H(k["a"]))
    assert r.status_code == 201 and r.json()["reverses_id"] == tid
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "0.00"}
    assert c.post(f"/transactions/{tid}/reverse", headers=H(k["a"])).status_code == 409
    assert c.post(f"/transactions/{r.json()['id']}/reverse", headers=H(k["a"])).status_code == 409
    assert len(c.get("/clients/c1/transactions", headers=H(k["a"])).json()["transactions"]) == 2


def test_reversal_allowed_even_if_funds_spent(env):
    c, k = env
    tid = c.post("/transactions", json=tx(amount="100.00"), headers=H(k["a"])).json()["transaction"]["id"]
    c.post("/transactions", json=tx(type="withdrawal", amount="100.00"), headers=H(k["a"]))
    r = c.post(f"/transactions/{tid}/reverse", headers=H(k["a"]))
    assert r.status_code == 201
    assert c.get("/clients/c1/balance", headers=H(k["a"])).json()["balances"] == {"USD": "-100.00"}


def test_as_of_balance(env):
    c, k = env
    c.post("/transactions", json=tx(effective_date="2025-01-10", amount="100.00"), headers=H(k["a"]))
    c.post("/transactions", json=tx(effective_date="2025-04-10", amount="50.00"), headers=H(k["a"]))
    r = c.get("/clients/c1/balance?as_of=2025-03-31", headers=H(k["a"]))
    assert r.json()["balances"] == {"USD": "100.00"}
    assert c.get("/clients/c1/balance?as_of=nope", headers=H(k["a"])).status_code == 422


def test_monthly_summary(env):
    c, k = env
    c.post("/transactions", json=tx(effective_date="2025-01-05", amount="500.00"), headers=H(k["a"]))
    c.post("/transactions", json=tx(type="withdrawal", effective_date="2025-01-20", amount="120.00"),
           headers=H(k["a"]))
    c.post("/transactions", json=tx(type="fee", effective_date="2025-01-25", amount="5.00"),
           headers=H(k["a"]))
    m = c.get("/clients/c1/summary", headers=H(k["a"])).json()["months"][0]
    assert (m["month"], m["inflows"], m["outflows"], m["fees"], m["net_change"]) == \
           ("2025-01", "500.00", "120.00", "5.00", "375.00")


def test_roles(env):
    c, k = env
    c.post("/transactions", json=tx(), headers=H(k["a"]))
    assert c.post("/transactions", json=tx(), headers=H(k["a_read"])).status_code == 403
    assert c.get("/clients/c1/transactions", headers=H(k["a_read"])).status_code == 200
    assert c.get("/clients/c1/balance", headers=H(k["a_support"])).status_code == 200
    assert c.get("/clients/c1/transactions", headers=H(k["a_support"])).status_code == 403
    assert c.get("/clients/c1/balance").status_code == 401


def test_flags(env):
    c, k = env
    r = c.post("/transactions", json=tx(amount="250000.00"), headers=H(k["a"])).json()
    assert "large_amount" in r["transaction"]["flags"]
    c.post("/transactions", json=tx(amount="10.00"), headers=H(k["a"]))
    r = c.post("/transactions", json=tx(amount="10.00"), headers=H(k["a"])).json()
    assert "possible_duplicate" in r["transaction"]["flags"]


def test_audit_records_actor(env):
    c, k = env
    c.post("/transactions", json=tx(), headers=H(k["a"]))
    e = c.get("/audit", headers=H(k["a_read"])).json()["entries"]
    assert e[0]["action"] == "txn.create" and e[0]["actor"] == "a-writer"