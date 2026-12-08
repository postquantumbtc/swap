import hashlib
import hmac
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .catalog import (
    NET_SHARE,
    QBIT_GENESIS,
    Problem,
    catalog,
    delivery_fee,
    find_asset,
    gross_per_unit,
    network,
    registry_id,
    timestamp,
)


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=5)


def initialize():
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(954213)")
        db.execute(Path(__file__).with_name("schema.sql").read_text())
        db.execute("INSERT INTO deployment(registry) VALUES(%s) ON CONFLICT DO NOTHING", (registry_id(),))
        if network() == "aden" and catalog():
            db.execute(
                "UPDATE deployment SET registry=%s WHERE registry=%s AND NOT activated AND NOT to_qbit_activated AND NOT EXISTS "
                "(SELECT 1 FROM quotes) AND NOT EXISTS (SELECT 1 FROM outgoing)",
                (registry_id(), "aden:awaiting-source-registry:" + QBIT_GENESIS["aden"]),
            )
        verify(db)
        for chain in (*catalog(), "qbit"):
            db.execute("INSERT INTO networks(chain) VALUES(%s) ON CONFLICT DO NOTHING", (chain,))


def verify(db):
    row = db.execute("SELECT registry FROM deployment").fetchone()
    if not row or row["registry"] != registry_id():
        raise Problem("The database belongs to another network configuration.", 503)


def lock_network(db, chain):
    db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("qbit-swap:" + chain,))


def lock_treasury(db):
    db.execute("SELECT pg_advisory_xact_lock(954214)")


def limits():
    names = ("SWAP_ORDER_LIMIT_SAT", "SWAP_DAILY_LIMIT_SAT", "SWAP_FEE_RESERVE_SAT")
    try:
        values = tuple(int(os.getenv(k, "0")) for k in names)
    except ValueError as exc:
        raise Problem("Invalid trading limit configuration.", 503) from exc
    if min(values) <= 0 or values[0] > values[1] or max(values) >= 2**62:
        raise Problem("Trading limits and the fee reserve must be configured.", 503)
    return values


def order_capacity(db, spendable, now, reverse=False):
    per_order, daily, fee = limits()
    totals = db.execute(
        "SELECT COALESCE(sum(o.reserved) FILTER (WHERE q.direction='to_qbit'),0) AS held, "
        "COALESCE(sum(CASE WHEN q.direction='from_qbit' THEN q.units ELSE q.net END) FILTER "
        "(WHERE o.created>%s AND (o.reserved>0 OR o.state='paid')),0) AS volume "
        "FROM orders o JOIN quotes q USING(id)",
        (now - 86400,),
    ).fetchone()
    available = min(per_order, daily - totals["volume"])
    if not reverse:
        available = min(available, spendable - totals["held"] - fee)
    return max(0, int(available)), fee


def asset_capacity(db, chain, asset, now):
    native = catalog()[chain].assets[0].symbol
    balances = {
        r["symbol"]: int(r["units"])
        for r in db.execute(
            "SELECT symbol,units FROM custody_balances WHERE idx=0 AND chain=%s AND observed>=%s",
            (chain, now - 120),
        )
    }
    for r in db.execute(
        "SELECT q.symbol,sum(q.net) AS units,sum(o.gas_reserved) AS gas FROM orders o JOIN quotes q USING(id) "
        "WHERE q.direction='from_qbit' AND q.chain=%s AND o.reserved>0 GROUP BY q.symbol",
        (chain,),
    ):
        balances[r["symbol"]] = balances.get(r["symbol"], 0) - int(r["units"])
        balances[native] = balances.get(native, 0) - int(r["gas"])
    fee = delivery_fee(chain)
    for r in db.execute("SELECT * FROM pending_treasury_transfers WHERE chain=%s", (chain,)):
        balances[r["symbol"]] = balances.get(r["symbol"], 0) - int(r["units"])
        balances[native] = balances.get(native, 0) - int(r["jobs"]) * fee
    balances[native] = balances.get(native, 0) - fee
    if balances[native] < 0:
        return 0
    return max(0, balances.get(asset.symbol, 0))


def protect_asset_reservations(db, chain, symbol, amount):
    if chain == "qbit":
        return
    if db.execute(
        "SELECT 1 FROM orders o JOIN quotes q USING(id) WHERE q.direction='from_qbit' "
        "AND q.chain=%s AND o.reserved>0 LIMIT 1",
        (chain,),
    ).fetchone():
        if asset_capacity(db, chain, find_asset(chain, symbol), timestamp()) < amount:
            raise Problem("This transfer would consume funds reserved for an open swap.", 409)


def reverse_capacity(db, chain, asset, rate, now):
    policy, _ = order_capacity(db, 0, now, reverse=True)
    room = asset_capacity(db, chain, asset, now)
    per_unit = NET_SHARE / gross_per_unit(asset, rate)
    return min(policy, ((room + 1) * per_unit.denominator - 1) // per_unit.numerator) if room else 0


def availability(db, now=None, chain=None, *, reverse=False):
    now = timestamp() if now is None else now
    if os.getenv("SWAP_OPEN") != "1":
        raise Problem("Trading is closed.", 503)
    mode = os.getenv("SWAP_MODE", "both")
    if mode not in ("both", "to_qbit"):
        raise Problem("Invalid swap mode.", 503)
    forward_only = mode == "to_qbit"
    if reverse and forward_only:
        raise Problem("Swaps from QBIT are currently disabled.", 503)
    limits()
    verify(db)
    status = db.execute("SELECT * FROM deployment").fetchone()
    if not status["healthy"] or status["observed"] < now - 120 or status["spendable"] <= 0:
        raise Problem("QBIT treasury funding or block production is unavailable.", 503)
    chains = catalog()
    if network() == "main" and not forward_only:
        routes = {(k, a.symbol) for k, c in chains.items() for a in c.assets}
        proved = {
            (r["chain"], r["symbol"])
            for r in db.execute("SELECT chain,symbol FROM rehearsals JOIN reverse_rehearsals USING(chain,symbol)")
        }
        if not routes <= proved:
            raise Problem("Network rehearsals are in progress.", 503)
    ready = {
        r["chain"]
        for r in db.execute(
            "SELECT n.chain FROM networks n WHERE observed >= %s AND NOT incident AND EXISTS "
            "(SELECT 1 FROM addresses a WHERE a.chain=n.chain AND NOT EXISTS "
            "(SELECT 1 FROM orders o WHERE o.chain=a.chain AND o.address=a.address))",
            (now - 120,),
        )
    }
    status["qbit_ready"] = "qbit" in ready
    ready.discard("qbit")
    if not status["activated"] and not (forward_only and status["to_qbit_activated"]):
        if not chains or ready != set(chains):
            raise Problem("Deposit networks are synchronizing.", 503)
        if forward_only or network() == "main":
            capacity, _ = order_capacity(db, status["spendable"], now)
            if capacity < int(os.getenv("SWAP_MIN_PAYOUT_SAT", "5673")):
                raise Problem("The QBIT payment wallet is awaiting funding.", 503)
        if network() == "main" and not forward_only:
            if not status["qbit_ready"]:
                raise Problem("QBIT deposits are synchronizing.", 503)
            if any(
                asset_capacity(db, k, a, now) < (546 if k == "bitcoin" else 1)
                for k, c in chains.items() for a in c.assets
            ):
                raise Problem("Swap treasuries are awaiting funding.", 503)
        if forward_only:
            db.execute("UPDATE deployment SET to_qbit_activated=true WHERE NOT to_qbit_activated")
        else:
            db.execute("UPDATE deployment SET activated=true WHERE NOT activated")
    if not ready or (chain and chain not in ready):
        raise Problem("Deposit networks are synchronizing.", 503)
    status["ready_chains"] = ready
    status["reverse_enabled"] = not forward_only
    return status


def authorized_quote(db, order_id, secret, lock=False):
    verify(db)
    if lock:
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(order_id),))
    row = db.execute("SELECT * FROM quotes WHERE id=%s", (order_id,)).fetchone()
    digest = hashlib.sha256(secret.encode()).digest()
    if not row or not hmac.compare_digest(bytes(row["secret"]), digest):
        raise Problem("Unknown swap or tracking key.", 404)
    return row
