import json
from datetime import date
from decimal import Decimal, InvalidOperation

EXP = {"USD": 2, "EUR": 2, "GBP": 2, "INR": 2, "JPY": 0}   # minor-unit exponents
SIGN = {"deposit": 1, "withdrawal": -1, "fee": -1}
LARGE_MAJOR = 100_000        # flag, never block
MAX_MAJOR = 1_000_000_000


class RowError(ValueError):
    """Bad input or a business rule violation. Always raised BEFORE any write."""


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def fmt(minor: int, cur: str) -> str:
    e = EXP[cur]
    return str(Decimal(minor).scaleb(-e).quantize(Decimal(1).scaleb(-e)))


def to_minor(amount, cur: str) -> int:
    if isinstance(amount, bool) or amount is None:
        raise RowError("amount missing or invalid")
    try:
        d = Decimal(str(amount).strip())
    except InvalidOperation:
        raise RowError("amount is not a number")
    if not d.is_finite():
        raise RowError("amount is not a number")
    if d <= 0:
        raise RowError("amount must be positive")
    if d > MAX_MAJOR:
        raise RowError("amount too large")
    scaled = d.scaleb(EXP[cur])
    if scaled != scaled.to_integral_value():
        raise RowError(f"too many decimal places for {cur}")
    return int(scaled)


def validate(row) -> dict:
    if not isinstance(row, dict):
        raise RowError("row must be an object")
    missing = [f for f in ("client_ref", "type", "amount", "currency", "effective_date")
               if row.get(f) in (None, "")]
    if missing:
        raise RowError("missing: " + ", ".join(missing))
    client = str(row["client_ref"]).strip()
    if not client or len(client) > 64:
        raise RowError("client_ref must be 1-64 chars")
    t = row["type"]
    if t not in SIGN:
        raise RowError(f"type must be one of {sorted(SIGN)}")
    cur = str(row["currency"]).upper()
    if cur not in EXP:
        raise RowError(f"unknown currency, supported: {sorted(EXP)}")
    try:
        eff = date.fromisoformat(str(row["effective_date"]))
    except ValueError:
        raise RowError("effective_date must be YYYY-MM-DD")
    if eff > date.today():
        raise RowError("effective_date is in the future")
    ext = row.get("external_id")
    ext = str(ext) if ext not in (None, "") else None
    if ext and len(ext) > 128:
        raise RowError("external_id too long")
    memo = row.get("memo")
    memo = str(memo)[:500] if memo else None
    minor = to_minor(row["amount"], cur)
    return dict(client_ref=client, type=t, amount_minor=minor, signed_minor=SIGN[t] * minor,
                currency=cur, effective_date=eff.isoformat(), external_id=ext, memo=memo)


def audit(conn, firm_id, actor, action, detail) -> None:
    conn.execute("INSERT INTO audit_log(firm_id, actor, action, detail) VALUES (?,?,?,?)",
                 (firm_id, actor, action, json.dumps(detail)))


def balance(conn, firm_id, client_ref, cur, as_of=None) -> int:
    q = ("SELECT COALESCE(SUM(signed_minor),0) FROM transactions "
         "WHERE firm_id=? AND client_ref=? AND currency=?")
    args = [firm_id, client_ref, cur]
    if as_of:
        q += " AND effective_date<=?"
        args.append(as_of)
    return conn.execute(q, args).fetchone()[0]


def balances(conn, firm_id, client_ref, as_of=None) -> dict:
    q = ("SELECT currency, SUM(signed_minor) s FROM transactions "
         "WHERE firm_id=? AND client_ref=?")
    args = [firm_id, client_ref]
    if as_of:
        q += " AND effective_date<=?"
        args.append(as_of)
    q += " GROUP BY currency ORDER BY currency"
    return {r["currency"]: fmt(r["s"], r["currency"]) for r in conn.execute(q, args)}


def insert(conn, firm_id, actor, v, reverses_id=None, allow_overdraft=False):
    """Must run inside write_tx. Returns (status, row). All checks precede the INSERT.
    allow_overdraft is only for reversals: a correction must never be blockable."""
    if v["external_id"]:
        ex = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND external_id=?",
                          (firm_id, v["external_id"])).fetchone()
        if ex:
            same = ((ex["client_ref"], ex["signed_minor"], ex["currency"], ex["effective_date"])
                    == (v["client_ref"], v["signed_minor"], v["currency"], v["effective_date"]))
            if not same:
                raise RowError("external_id already used with a different payload")
            return "duplicate", ex

    if v["signed_minor"] < 0 and not allow_overdraft:
        if balance(conn, firm_id, v["client_ref"], v["currency"]) + v["signed_minor"] < 0:
            raise RowError("insufficient funds")

    flags = []
    if v["amount_minor"] >= LARGE_MAJOR * 10 ** EXP[v["currency"]]:
        flags.append("large_amount")
    if v["type"] != "reversal" and conn.execute(
            "SELECT 1 FROM transactions WHERE firm_id=? AND client_ref=? AND currency=? "
            "AND type=? AND amount_minor=? AND effective_date=? LIMIT 1",
            (firm_id, v["client_ref"], v["currency"], v["type"],
             v["amount_minor"], v["effective_date"])).fetchone():
        flags.append("possible_duplicate")

    cur = conn.execute(
        "INSERT INTO transactions(firm_id, client_ref, type, amount_minor, signed_minor, currency,"
        " effective_date, external_id, memo, reverses_id, flags, created_by) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (firm_id, v["client_ref"], v["type"], v["amount_minor"], v["signed_minor"], v["currency"],
         v["effective_date"], v["external_id"], v["memo"], reverses_id, ",".join(flags), actor))
    row = conn.execute("SELECT * FROM transactions WHERE id=?", (cur.lastrowid,)).fetchone()
    audit(conn, firm_id, actor, "txn.create",
          {"id": row["id"], "client_ref": row["client_ref"], "type": row["type"],
           "signed_minor": row["signed_minor"], "currency": row["currency"], "flags": flags})
    return "created", row


def reverse(conn, firm_id, actor, txn_id, reason):
    orig = conn.execute("SELECT * FROM transactions WHERE id=? AND firm_id=?",
                        (txn_id, firm_id)).fetchone()
    if not orig:
        raise NotFound("transaction not found")
    if orig["type"] == "reversal":
        raise Conflict("a reversal cannot be reversed, post a new entry instead")
    if conn.execute("SELECT 1 FROM transactions WHERE reverses_id=?", (txn_id,)).fetchone():
        raise Conflict("transaction already reversed")
    v = dict(client_ref=orig["client_ref"], type="reversal", amount_minor=orig["amount_minor"],
             signed_minor=-orig["signed_minor"], currency=orig["currency"],
             effective_date=date.today().isoformat(), external_id=None,
             memo=f"reversal of {txn_id}: {reason or 'no reason given'}"[:500])
    _, row = insert(conn, firm_id, actor, v, reverses_id=txn_id, allow_overdraft=True)
    audit(conn, firm_id, actor, "txn.reverse", {"original": txn_id, "reversal": row["id"]})
    return row


def monthly_summary(conn, firm_id, client_ref, cur=None):
    q = ("SELECT strftime('%Y-%m', effective_date) month, currency,"
         " SUM(CASE WHEN type='deposit' THEN amount_minor ELSE 0 END) inflows,"
         " SUM(CASE WHEN type='withdrawal' THEN amount_minor ELSE 0 END) outflows,"
         " SUM(CASE WHEN type='fee' THEN amount_minor ELSE 0 END) fees,"
         " SUM(CASE WHEN type='reversal' THEN signed_minor ELSE 0 END) reversals_net,"
         " SUM(signed_minor) net_change, COUNT(*) entries "
         "FROM transactions WHERE firm_id=? AND client_ref=?")
    args = [firm_id, client_ref]
    if cur:
        q += " AND currency=?"
        args.append(cur)
    q += " GROUP BY month, currency ORDER BY month, currency"
    out = []
    for r in conn.execute(q, args):
        c = r["currency"]
        out.append({"month": r["month"], "currency": c, "entries": r["entries"],
                    **{k: fmt(r[k], c) for k in
                       ("inflows", "outflows", "fees", "reversals_net", "net_change")}})
    return out


def present(row) -> dict:
    return {"id": row["id"], "client_ref": row["client_ref"], "type": row["type"],
            "amount": fmt(row["amount_minor"], row["currency"]), "currency": row["currency"],
            "effective_date": row["effective_date"], "external_id": row["external_id"],
            "memo": row["memo"], "reverses_id": row["reverses_id"],
            "flags": [f for f in row["flags"].split(",") if f],
            "created_by": row["created_by"], "created_at": row["created_at"]}