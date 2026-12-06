import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .catalog import catalog, network, timestamp
from .chains import reader
from .db import connect, lock_network, verify
from .rpc import RateLimited, RPCError, Unavailable, providers


def agree(pair, fn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(fn, pair)
    if left != right:
        raise Unavailable("Independent providers disagree.")
    return left


def readers(chain):
    return tuple(reader(chain, e) for e in providers(chain))


class ReconciliationRequired(Unavailable):
    pass


def common_checkpoint(db, chain, pair, height, block_hash):
    while height is not None:

        def canonical(r):
            try:
                return r.point(height)
            except RPCError as exc:
                if chain == "solana" and exc.code == -32007:
                    return None
                raise

        point = agree(pair, canonical)
        if point and point.hash == block_hash:
            return point
        older = db.execute(
            "SELECT height,hash FROM checkpoints WHERE chain=%s AND height<%s ORDER BY height DESC LIMIT 1",
            (chain, height),
        ).fetchone()
        if not older:
            return None
        height, block_hash = older["height"], older["hash"]


def reconcile(db, order_id):
    order = db.execute(
        "SELECT o.*,q.units,q.symbol,q.net,q.deadline,q.recipient,q.direction,q.chain AS asset_chain FROM orders o JOIN quotes q USING(id) "
        "WHERE o.id=%s FOR UPDATE OF o",
        (order_id,),
    ).fetchone()
    deposits = db.execute(
        "SELECT * FROM deposits WHERE order_id=%s AND canonical ORDER BY id", (order_id,)
    ).fetchall()
    payout = db.execute(
        "SELECT * FROM outgoing WHERE order_id=%s AND kind='payout' FOR UPDATE", (order_id,)
    ).fetchone()
    if payout and payout["raw"]:
        db.execute(
            "UPDATE deposits SET state='review' WHERE order_id=%s AND id!=%s AND canonical AND state='observed'",
            (order_id, payout["deposit_id"]),
        )
        return
    if payout:
        db.execute("DELETE FROM outgoing WHERE id=%s", (payout["id"],))
    if not deposits:
        db.execute(
            "UPDATE orders SET state=CASE WHEN reserved>0 THEN 'awaiting' ELSE 'expired' END WHERE id=%s",
            (order_id,),
        )
        return
    item = deposits[0]
    matches = (
        len(deposits) == 1
        and item["symbol"] == ("QBIT" if order["direction"] == "from_qbit" else order["symbol"])
        and item["amount"] == order["units"]
        and item["time"] <= order["deadline"]
        and order["reserved"] > 0
        and item["state"] in ("observed", "matched")
    )
    if matches:
        target_chain, symbol = (
            (order["asset_chain"], order["symbol"]) if order["direction"] == "from_qbit" else ("qbit", "QBIT")
        )
        db.execute(
            "INSERT INTO outgoing(kind,order_id,deposit_id,chain,symbol,destination,units,created) "
            "VALUES('payout',%s,%s,%s,%s,%s,%s,%s)",
            (order_id, item["id"], target_chain, symbol, order["recipient"], order["net"], timestamp()),
        )
        db.execute("UPDATE deposits SET state='matched' WHERE id=%s", (item["id"],))
        db.execute("UPDATE orders SET state='verified' WHERE id=%s", (order_id,))
    else:
        db.execute(
            "UPDATE deposits SET state='review' WHERE order_id=%s AND canonical AND state IN ('observed','matched')",
            (order_id,),
        )
        db.execute("UPDATE orders SET state='review',reserved=0 WHERE id=%s", (order_id,))


def rewind(db, chain, height):
    changed = db.execute(
        "UPDATE deposits SET canonical=false WHERE chain=%s AND height>%s AND canonical RETURNING id,order_id",
        (chain, height),
    ).fetchall()
    ids = [d["id"] for d in changed]
    if ids:
        exposed = db.execute(
            "SELECT order_id FROM outgoing WHERE deposit_id=ANY(%s) AND raw IS NOT NULL", (ids,)
        ).fetchall()
        if exposed:
            db.execute("UPDATE networks SET incident=true WHERE chain=%s", (chain,))
        db.execute("DELETE FROM outgoing WHERE deposit_id=ANY(%s) AND raw IS NULL", (ids,))
        db.execute(
            "UPDATE deposits SET state='observed' WHERE id=ANY(%s) AND NOT EXISTS "
            "(SELECT 1 FROM outgoing p WHERE p.deposit_id=deposits.id AND p.raw IS NOT NULL)",
            (ids,),
        )
        for order in {d["order_id"] for d in changed}:
            reconcile(db, order)
        if exposed:
            db.execute(
                "UPDATE orders SET state='review' WHERE id=ANY(%s)", ([e["order_id"] for e in exposed],)
            )
    db.execute("DELETE FROM checkpoints WHERE chain=%s AND height>%s", (chain, height))


def record(db, chain, targets, events):
    touched = set()
    for e in events:
        if db.execute(
            "SELECT 1 FROM outgoing WHERE chain=%s AND txid=%s AND kind='gas'",
            (chain, e.reference.partition(":")[0]),
        ).fetchone():
            continue
        row = db.execute(
            "INSERT INTO deposits(order_id,chain,reference,symbol,amount,height,hash,time,state) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'observed') ON CONFLICT(chain,reference) DO UPDATE SET "
            "order_id=excluded.order_id,symbol=excluded.symbol,amount=excluded.amount,"
            "height=excluded.height,hash=excluded.hash,time=excluded.time,canonical=true,"
            "state=CASE WHEN deposits.state IN ('observed','matched','review') AND NOT EXISTS "
            "(SELECT 1 FROM outgoing p WHERE p.deposit_id=deposits.id AND p.raw IS NOT NULL) "
            "THEN 'observed' ELSE deposits.state END "
            "WHERE NOT deposits.canonical AND ((deposits.order_id=excluded.order_id AND deposits.symbol=excluded.symbol "
            "AND deposits.amount=excluded.amount) OR NOT EXISTS (SELECT 1 FROM outgoing p WHERE p.deposit_id=deposits.id "
            "AND p.raw IS NOT NULL)) RETURNING order_id",
            (targets[e.address], chain, e.reference, e.symbol, e.amount, e.height, e.hash, e.time),
        ).fetchone()
        if row:
            touched.add(row["order_id"])
        elif not db.execute(
            "SELECT 1 FROM deposits WHERE chain=%s AND reference=%s AND order_id=%s "
            "AND symbol=%s AND amount=%s AND hash=%s AND canonical",
            (chain, e.reference, targets[e.address], e.symbol, e.amount, e.hash),
        ).fetchone():
            raise ReconciliationRequired("A settled transfer changed on the canonical chain.")
    for order in touched:
        reconcile(db, order)


def scan_once(chain, pair):
    now = timestamp()
    for r in pair:
        r.check()
    head = min(r.head() for r in pair)
    with connect() as db:
        verify(db)
        lock_network(db, chain)
        state = db.execute("SELECT * FROM networks WHERE chain=%s FOR UPDATE", (chain,)).fetchone()
        height = state["height"]
        previous = None
        if height is not None and head < height:
            raise Unavailable("A provider is behind the last checkpoint.")
        if height is not None:
            previous = common_checkpoint(db, chain, pair, height, state["block_hash"])
            if previous is None:
                db.execute("UPDATE networks SET incident=true,observed=0 WHERE chain=%s", (chain,))
                return False
            if previous.height != height:
                height = previous.height
                rewind(db, chain, height)
        targets = {
            row["address"]: row["id"]
            for row in db.execute("SELECT id,address FROM orders WHERE chain=%s", (chain,))
        }
        end = head if height is None or not targets else min(head, height + pair[0].step)
        if chain == "solana" and end < head:
            slots = agree(
                pair, lambda r: r.endpoint.rpc("getBlocks", height + 1, end, {"commitment": "finalized"})
            )
            if slots:
                end = slots[-1]
            else:
                end = head
        point = previous if previous and previous.height == end else agree(pair, lambda r: r.point(end))
        if height is not None and end > height and targets:
            events = agree(pair, lambda r: sorted(r.scan(height + 1, end, targets)))
            if agree(pair, lambda r: r.point(end)) != point:
                raise Unavailable("Source chain changed during scanning.")
            record(db, chain, targets, events)
        db.execute(
            "INSERT INTO checkpoints VALUES(%s,%s,%s,%s) ON CONFLICT(chain,height) DO NOTHING",
            (chain, end, point.hash, point.time),
        )
        current = end == head and abs(now - point.time) < (4 * 3600 if chain in ("bitcoin", "qbit") else 3600)
        db.execute(
            "UPDATE networks SET height=%s,block_hash=%s,block_time=%s,observed=%s WHERE chain=%s",
            (end, point.hash, point.time, now if current else 0, chain),
        )
        cutoff = min(now, agree(pair, lambda r: r.expiry_watermark(point))) if targets else 0
        db.execute(
            "UPDATE orders o SET state='expired',reserved=0 FROM quotes q WHERE o.id=q.id AND o.chain=%s "
            "AND o.state='awaiting' AND q.deadline<%s",
            (chain, cutoff),
        )
        return end < head


def watch(chain):
    pair = None
    interval = 3 if network() == "regtest" or chain == "qbit" else 30
    if chain == "bitcoin" and network() != "regtest":
        interval = 75
    while True:
        delay = interval
        try:
            if pair is None:
                pair = readers(chain)
            if scan_once(chain, pair):
                continue
        except Exception as exc:
            if isinstance(exc, RateLimited):
                delay = max(delay, exc.retry_after)
            logging.warning("%s scanner paused (%s).", chain, type(exc).__name__)
            try:
                with connect() as db:
                    db.execute(
                        "UPDATE networks SET observed=0,incident=incident OR %s WHERE chain=%s",
                        (isinstance(exc, ReconciliationRequired), chain),
                    )
            except Exception:
                pass
        time.sleep(delay)


def run():
    threads = [threading.Thread(target=watch, args=(chain,), name=chain) for chain in (*catalog(), "qbit")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
