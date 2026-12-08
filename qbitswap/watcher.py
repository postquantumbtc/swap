import logging
import threading
import time
from collections import defaultdict
from functools import cache

from .catalog import catalog, network, one_way, timestamp
from .chains import agree, fresh_block, readers
from .db import connect, lock_network, verify
from .rpc import RateLimited, RPCError, Unavailable


class ReconciliationRequired(Unavailable):
    pass


ACTIVE_STATES = ("awaiting", "verified", "confirming")
ACTIVE_SECONDS = 15
ARCHIVE_SECONDS = 900


def canonical_point(chain, pair, height):
    def canonical(r):
        try:
            return r.point(height)
        except RPCError as exc:
            if chain == "solana" and exc.code == -32007:
                return None
            raise

    return agree(pair, canonical)


def common_ancestor(chain, pair, checkpoints):
    for checkpoint in checkpoints:
        point = canonical_point(chain, pair, checkpoint["height"])
        if point and point.hash == checkpoint["hash"]:
            return point
    return None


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


def rewind_order(db, chain, order_id, point):
    changed = db.execute(
        "UPDATE deposits SET canonical=false WHERE order_id=%s AND height>%s AND canonical RETURNING id",
        (order_id, point.height),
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
        reconcile(db, order_id)
        if exposed:
            db.execute(
                "UPDATE orders SET state='review' WHERE id=ANY(%s)", ([e["order_id"] for e in exposed],)
            )
    db.execute("DELETE FROM order_checkpoints WHERE order_id=%s AND height>%s", (order_id, point.height))
    db.execute("UPDATE orders SET scan_height=%s,scan_hash=%s,next_scan=0 WHERE id=%s", (point.height, point.hash, order_id))
    db.execute("UPDATE route_checks SET valid_until=0 WHERE chain=%s", (chain,))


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


def finalized_head(pair):
    for source in pair:
        source.check()
    return min(source.head() for source in pair)


def recover_order(db, chain, row, pair):
    checkpoints = db.execute(
        "SELECT height,hash FROM order_checkpoints WHERE order_id=%s AND height<%s ORDER BY height DESC",
        (row["id"], row["scan_height"]),
    )
    ancestor = common_ancestor(chain, pair, checkpoints)
    if ancestor:
        rewind_order(db, chain, row["id"], ancestor)
        return
    # All known ancestors were lost. Keep the reservation and signed history for reconciliation.
    db.execute("UPDATE networks SET incident=true,observed=0 WHERE chain=%s", (chain,))
    db.execute("UPDATE route_checks SET valid_until=0 WHERE chain=%s", (chain,))


def save_positions(db, ids, point):
    db.execute(
        "INSERT INTO order_checkpoints(order_id,height,hash) SELECT unnest(%s::uuid[]),%s,%s ON CONFLICT DO NOTHING",
        (ids, point.height, point.hash),
    )


def scan_group(db, chain, pair, rows, head, now):
    """Scan only addresses with the same last covered block. Advance them with their deposits."""
    height, block_hash = rows[0]["scan_height"], rows[0]["scan_hash"]
    if height is None:
        # Legacy ledger without a covered checkpoint. Never start an issued address at today's tip.
        height = 0
    if head < height:
        raise Unavailable("A provider is behind the order checkpoint.")
    previous = canonical_point(chain, pair, height)
    if previous is None or (block_hash is not None and previous.hash != block_hash):
        for row in rows:
            recover_order(db, chain, row, pair)
        return True
    targets = {row["address"]: row["id"] for row in rows}
    ids = list(targets.values())
    save_positions(db, ids, previous)
    end = min(head, height + pair[0].step)
    if chain == "solana" and end < head:
        slots = agree(
            pair, lambda r: r.endpoint.rpc("getBlocks", height + 1, end, {"commitment": "finalized"})
        )
        end = slots[-1] if slots else head
    point = previous
    if end > height:
        point = agree(pair, lambda r: r.point(end))
        events = agree(pair, lambda r: sorted(r.scan(height + 1, end, targets)))
        if agree(pair, lambda r: r.point(end)) != point:
            raise Unavailable("Source chain changed during scanning.")
        record(db, chain, targets, events)
        save_positions(db, ids, point)
    if any(row["state"] == "awaiting" for row in rows):
        cutoff = min(now, agree(pair, lambda r: r.expiry_watermark(point)))
        db.execute(
            "UPDATE orders o SET state='expired',reserved=0 FROM quotes q WHERE o.id=q.id "
            "AND o.id=ANY(%s) AND o.state='awaiting' AND q.deadline<%s",
            (ids, cutoff),
        )
    db.execute(
        "UPDATE orders SET scan_height=%s,scan_hash=%s,next_scan=CASE WHEN %s THEN %s "
        "WHEN state=ANY(%s) THEN %s ELSE %s END WHERE id=ANY(%s)",
        (
            end,
            point.hash,
            end < head,
            now,
            list(ACTIVE_STATES),
            now + ACTIVE_SECONDS,
            now + ARCHIVE_SECONDS,
            ids,
        ),
    )
    return end < head


def scan_due(chain, get_pair, *, archived=False):
    """One bounded batch, with no external reads until there is due work."""
    with connect() as db:
        verify(db)
        now = timestamp()
        due = (
            "SELECT o.* FROM orders o JOIN networks n ON o.chain=n.chain WHERE o.chain=%s AND NOT n.incident "
            "AND (o.state=ANY(%s))=%s AND o.next_scan<=%s ORDER BY o.next_scan,o.created,o.id"
        )
        args = (chain, list(ACTIVE_STATES), not archived, now)
        if not db.execute(due + " LIMIT 1", args).fetchone():
            return False
        lock_network(db, chain)
        rows = db.execute(due + " LIMIT 64", args).fetchall()
        if not rows:
            return False
        first = rows[0]
        group = [
            r
            for r in rows
            if (r["scan_height"], r["scan_hash"]) == (first["scan_height"], first["scan_hash"])
        ]
        pair = get_pair()
        scan_group(db, chain, pair, group, finalized_head(pair), now)
        return True


def scan_once(chain, pair):
    """Eager bidirectional scan. Each address keeps its own replay history across mode changes."""
    with connect() as db:
        verify(db)
        lock_network(db, chain)
        head = finalized_head(pair)
        point = agree(pair, lambda r: r.point(head))
        now = timestamp()
        state = db.execute(
            "SELECT height,block_hash,incident FROM networks WHERE chain=%s", (chain,)
        ).fetchone()
        if state["incident"]:
            return False
        if state["height"] is not None:
            if head < state["height"]:
                raise Unavailable("A provider is behind the network checkpoint.")
            previous = point if head == state["height"] else canonical_point(chain, pair, state["height"])
            if previous is None or previous.hash != state["block_hash"]:
                older = db.execute(
                    "SELECT height,hash FROM checkpoints WHERE chain=%s AND height<%s ORDER BY height DESC",
                    (chain, state["height"]),
                )
                ancestor = common_ancestor(chain, pair, older)
                if ancestor is None:
                    db.execute("UPDATE networks SET incident=true,observed=0 WHERE chain=%s", (chain,))
                    return False
                db.execute("DELETE FROM checkpoints WHERE chain=%s AND height>%s", (chain, ancestor.height))
        groups = defaultdict(list)
        for row in db.execute("SELECT * FROM orders WHERE chain=%s", (chain,)):
            groups[(row["scan_height"], row["scan_hash"])].append(row)
        behind = False
        for group in groups.values():
            if scan_group(db, chain, pair, group, head, now):
                behind = True
        db.execute(
            "INSERT INTO checkpoints VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (chain, head, point.hash, point.time),
        )
        db.execute(
            "UPDATE networks SET height=%s,block_hash=%s,block_time=%s,observed=%s WHERE chain=%s",
            (
                head,
                point.hash,
                point.time,
                now if not behind and fresh_block(chain, point, now) else 0,
                chain,
            ),
        )
        return behind


def watch(chain, archived=None):
    @cache
    def sources():
        return readers(chain)

    interval = (
        3
        if archived is not None or network() == "regtest" or chain == "qbit"
        else (75 if chain == "bitcoin" else 30)
    )
    while True:
        delay = interval
        try:
            more = (
                scan_once(chain, sources())
                if archived is None
                else scan_due(chain, sources, archived=archived)
            )
            if more:
                continue
        except Exception as exc:
            if isinstance(exc, RateLimited):
                delay = max(delay, exc.retry_after)
            elif archived:
                delay = 30
            logging.warning("%s scanner paused (%s).", chain, type(exc).__name__)
            try:
                with connect() as db:
                    db.execute(
                        "UPDATE networks SET observed=0,incident=incident OR %s WHERE chain=%s",
                        (isinstance(exc, ReconciliationRequired), chain),
                    )
                    db.execute(
                        "UPDATE route_checks SET valid_until=0 WHERE chain=%s AND height IS NOT NULL",
                        (chain,),
                    )
            except Exception:
                logging.exception("Could not save scanner status.")
        time.sleep(delay)


def run():
    from .readiness import serve_requests

    lanes = (False, True) if one_way() else (None,)
    threads = [
        threading.Thread(target=watch, args=(chain, lane)) for chain in (*catalog(), "qbit") for lane in lanes
    ]
    if one_way():
        threads.append(threading.Thread(target=serve_requests, name="quote-checks"))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
