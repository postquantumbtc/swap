"""Durable settlement. Preparing and broadcasting always use separate commits."""

import logging
import os
import time
from decimal import Decimal

from .catalog import Problem, asset_proceeds, catalog, display, find_asset, one_way, proceeds, timestamp
from .chains import agree, readers
from .custody import (
    Keys,
    balance,
    broadcast_source,
    expired_source,
    prepare_source,
    source_receipt,
)
from .db import asset_capacity, connect, lock_network, lock_treasury, verify
from .rpc import Core, RateLimited, RPCError, Unavailable


def replenish(keys, count=8):
    for chain in catalog():
        with connect() as db:
            verify(db)
            lock_network(db, chain)
            addr = keys.address(chain, 0)
            db.execute("INSERT INTO treasuries VALUES(%s,%s) ON CONFLICT DO NOTHING", (chain, addr))
            if (
                db.execute("SELECT address FROM treasuries WHERE chain=%s", (chain,)).fetchone()["address"]
                != addr
            ):
                raise Unavailable("Source signing key does not match the address pool.")
            row = db.execute(
                "SELECT COALESCE(max(a.idx),0) AS last, count(*) FILTER(WHERE o.id IS NULL) AS free "
                "FROM addresses a LEFT JOIN orders o USING(chain,address) WHERE a.chain=%s",
                (chain,),
            ).fetchone()
            for i in range(row["last"] + 1, row["last"] + 1 + max(0, count - row["free"])):
                db.execute("INSERT INTO addresses VALUES(%s,%s,%s)", (chain, i, keys.address(chain, i)))


def monitor_core(core):
    with connect() as db:
        verify(db)
        lock_treasury(db)
        info = core.rpc("getblockchaininfo")
        wallet = core.wallet("getwalletinfo")
        funding = os.getenv("QBIT_FUNDING_ADDRESS")
        if funding:
            if not core.wallet("getaddressinfo", funding)["ismine"]:
                raise Unavailable("The configured payment wallet does not own its funding address.")
            db.execute("INSERT INTO treasuries VALUES('qbit',%s) ON CONFLICT DO NOTHING", (funding,))
            if (
                db.execute("SELECT address FROM treasuries WHERE chain='qbit'").fetchone()["address"]
                != funding
            ):
                raise Unavailable("The QBIT treasury differs from the recorded funding address.")
        height = info["blocks"]
        production = False
        if height >= 3 and not info["initialblockdownload"]:
            recent = core.rpc("getblockheader", core.rpc("getblockhash", height - 2))
            production = -7200 <= timestamp() - recent["time"] <= 4 * 3600
        production = (
            production
            and wallet["private_keys_enabled"]
            and not wallet.get("scanning")
            and wallet.get("unlocked_until", timestamp() + 3600) > timestamp() + 30
        )
        coins = core.wallet("listunspent", 1)
        total = sum(
            int(Decimal(c["amount"]) * 10**8)
            for c in coins
            if c.get("spendable", True) and c.get("safe", True)
        )
        db.execute(
            "UPDATE deployment SET spendable=%s,observed=%s,healthy=%s", (total, timestamp(), production)
        )


def replenish_qbit(core, count=8):
    with connect() as db:
        verify(db)
        lock_network(db, "qbit")
        row = db.execute(
            "SELECT COALESCE(max(a.idx),0) AS last,count(*) FILTER(WHERE o.id IS NULL) AS free "
            "FROM addresses a LEFT JOIN orders o USING(chain,address) WHERE a.chain='qbit'"
        ).fetchone()
        prior = db.execute(
            "SELECT address FROM addresses WHERE chain='qbit' ORDER BY idx DESC LIMIT 1"
        ).fetchone()
        if prior and not core.wallet("getaddressinfo", prior["address"])["ismine"]:
            raise Unavailable("The QBIT deposit wallet does not own its address pool.")
        for idx in range(row["last"] + 1, row["last"] + 1 + max(0, count - row["free"])):
            addr = core.wallet("getnewaddress", "swap-deposits")
            db.execute("INSERT INTO addresses VALUES('qbit',%s,%s)", (idx, addr))


def store_balances(db, chain, idx, addr, pair):
    for asset in catalog()[chain].assets:
        amount = agree(pair, lambda r, asset=asset: balance(r.endpoint, chain, addr, asset))
        db.execute(
            "INSERT INTO custody_balances VALUES(%s,%s,%s,%s,%s) ON CONFLICT(chain,idx,symbol) "
            "DO UPDATE SET units=excluded.units,observed=excluded.observed",
            (chain, idx, asset.symbol, amount, timestamp()),
        )


def refresh_account(db, chain, index=0):
    lock_network(db, chain)
    if index == 0:
        account = db.execute("SELECT address FROM treasuries WHERE chain=%s", (chain,)).fetchone()
    else:
        account = db.execute("SELECT address FROM addresses WHERE chain=%s AND idx=%s", (chain, index)).fetchone()
    if not account:
        raise Problem("Unknown treasury or deposit address.")
    pair = readers(chain)
    for source in pair:
        source.check()
    store_balances(db, chain, index, account["address"], pair)


def protect_asset_reservations(db, chain, symbol, amount):
    if chain == "qbit":
        return
    if db.execute(
        "SELECT 1 FROM orders o JOIN quotes q USING(id) WHERE q.direction='from_qbit' "
        "AND q.chain=%s AND o.reserved>0 LIMIT 1",
        (chain,),
    ).fetchone():
        if one_way():
            refresh_account(db, chain)
        if asset_capacity(db, chain, find_asset(chain, symbol), timestamp()) < amount:
            raise Problem("This transfer would consume funds reserved for an open swap.", 409)


def inventory(chain, keys, pair):
    with connect() as db:
        verify(db)
        lock_network(db, chain)
        addrs = [(0, keys.address(chain, 0))]
        addrs.extend(
            (r["idx"], r["address"])
            for r in db.execute(
                "SELECT a.idx,a.address FROM addresses a JOIN orders o USING(chain,address) WHERE a.chain=%s",
                (chain,),
            )
        )
        for idx, addr in addrs:
            store_balances(db, chain, idx, addr, pair)


def confirm_deposit(db, job, pair):
    if not job["deposit_id"]:
        if job["kind"] not in ("gas", "sweep"):
            raise Unavailable("Missing settlement deposit.")
        return
    row = db.execute(
        "SELECT d.*,o.address,q.net,q.units,q.rate,q.recipient,COALESCE(q.refund,d.review_address) AS refund,"
        "q.deadline,q.symbol AS quoted_asset,q.direction,q.chain AS asset_chain "
        "FROM deposits d JOIN orders o ON o.id=d.order_id JOIN quotes q ON q.id=o.id WHERE d.id=%s",
        (job["deposit_id"],),
    ).fetchone()
    if not row or not row["canonical"] or row["order_id"] != job["order_id"] or job["source_idx"] != 0:
        raise Unavailable("Deposit requires reconciliation.")
    if job["kind"] == "refund":
        valid = (
            job["chain"] == row["chain"]
            and row["state"] == "refund_approved"
            and job["units"] == row["amount"]
            and job["destination"] == row["refund"]
            and job["symbol"] == row["symbol"]
        )
    else:
        reverse = row["direction"] == "from_qbit"
        quote = asset_proceeds if reverse else proceeds
        expected = quote(int(row["units"]), find_asset(row["asset_chain"], row["quoted_asset"]), row["rate"])[
            1
        ]
        valid = (
            job["kind"] == "payout"
            and job["chain"] == (row["asset_chain"] if reverse else "qbit")
            and job["symbol"] == (row["quoted_asset"] if reverse else "QBIT")
            and row["chain"] == ("qbit" if reverse else row["asset_chain"])
            and expected == row["net"]
            and (row["quoted_asset"] != "BTC" or row["rate"] == 1)
            and row["state"] == "matched"
            and row["symbol"] == ("QBIT" if reverse else row["quoted_asset"])
            and row["amount"] == row["units"]
            and row["time"] <= row["deadline"]
            and job["destination"] == row["recipient"]
            and job["units"] == row["net"]
        )
    if not valid:
        raise Unavailable("Settlement does not match its deposit.")
    for r in pair:
        r.check()
        if r.head() < row["height"] or r.point(row["height"]).hash != row["hash"]:
            raise Unavailable("Deposit lost source-chain finality.")
    events = agree(pair, lambda r: sorted(r.scan(row["height"], row["height"], {row["address"]})))
    if not any(
        e.reference == row["reference"]
        and e.address == row["address"]
        and e.height == row["height"]
        and e.time == row["time"]
        and e.amount == row["amount"]
        and e.symbol == row["symbol"]
        and e.hash == row["hash"]
        for e in events
    ):
        raise Unavailable("Deposit could not be verified.")
    if agree(pair, lambda r: r.point(row["height"])).hash != row["hash"]:
        raise Unavailable("Deposit block changed during verification.")


def prepare_qbit(db, core, job, reserve):
    amount = int(job["units"])
    claimed = {(r["prev_txid"], r["vout"]) for r in db.execute("SELECT prev_txid,vout FROM payout_inputs")}
    coins = sorted(core.wallet("listunspent", 1), key=lambda coin: coin["amount"], reverse=True)
    inputs, available = [], 0
    for coin in coins:
        if (
            (coin["txid"], coin["vout"]) in claimed
            or not coin.get("safe", True)
            or not coin.get("spendable", True)
        ):
            continue
        inputs.append({"txid": coin["txid"], "vout": coin["vout"]})
        available += int(Decimal(coin["amount"]) * 10**8)
        if available >= reserve:
            break
    if available < reserve:
        raise Unavailable("Waiting for uncommitted QBIT inputs.")
    funded = core.wallet(
        "walletcreatefundedpsbt",
        inputs,
        [{job["destination"]: display(amount)}],
        0,
        {"fee_rate": os.getenv("SWAP_QBIT_FEE_SAT_VB", "1"), "minconf": 1, "add_inputs": False},
    )
    if int(Decimal(funded["fee"]) * 10**8) > reserve - amount:
        raise Unavailable("QBIT fee exceeds the order's reservation.")
    signed = core.wallet("walletprocesspsbt", funded["psbt"])
    finalized = core.rpc("finalizepsbt", signed["psbt"])
    if not finalized["complete"]:
        raise Unavailable("QBIT signing is incomplete.")
    raw = finalized["hex"]
    (check,) = core.rpc("testmempoolaccept", [raw])
    if not check["allowed"]:
        raise Unavailable("QBIT node rejected the prepared payment.")
    for coin in inputs:
        db.execute("INSERT INTO payout_inputs VALUES(%s,%s,%s)", (coin["txid"], coin["vout"], job["id"]))
    return raw, check["txid"]


def finish(db, job):
    now = timestamp()
    db.execute("UPDATE outgoing SET state='confirmed',confirmed=%s WHERE id=%s", (now, job["id"]))
    if job["chain"] != "qbit":
        # Refresh finalized inventory before releasing the outgoing transfer's reservation.
        db.execute("UPDATE custody_balances SET observed=0 WHERE chain=%s AND idx=0", (job["chain"],))
    if job["chain"] == "qbit":
        lock_treasury(db)
        db.execute("DELETE FROM payout_inputs WHERE outgoing_id=%s", (job["id"],))
    if job["kind"] == "payout":
        if job["chain"] == "qbit":
            db.execute(
                "UPDATE deployment SET spendable=GREATEST(0,spendable-(SELECT reserved FROM orders WHERE id=%s))",
                (job["order_id"],),
            )
        db.execute("UPDATE orders SET state='paid',reserved=0 WHERE id=%s", (job["order_id"],))
        db.execute("UPDATE deposits SET state='paid' WHERE id=%s", (job["deposit_id"],))
    elif job["kind"] == "refund":
        if job["chain"] == "qbit":
            db.execute("UPDATE deployment SET observed=0")
        db.execute("UPDATE deposits SET state='refunded' WHERE id=%s", (job["deposit_id"],))
        db.execute(
            "UPDATE orders SET state='refunded' WHERE id=%s AND state='review' AND NOT EXISTS "
            "(SELECT 1 FROM deposits WHERE order_id=%s AND canonical AND state!='refunded')",
            (job["order_id"], job["order_id"]),
        )


def process(chain, core, keys):
    # Signatures are serialized per spending chain. QBIT inputs remain assigned
    # in the ledger until confirmation, even if the node restarts or drops a tx.
    with connect() as db:
        verify(db)
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("settlement:" + chain,))
        item = db.execute(
            "SELECT p.id,COALESCE(d.chain,p.chain) AS source FROM outgoing p LEFT JOIN deposits d ON d.id=p.deposit_id "
            "WHERE p.chain=%s AND p.state IN ('queued','prepared','broadcast') AND p.retry_after<=%s "
            "AND (p.chain='qbit' OR p.raw IS NOT NULL OR NOT EXISTS (SELECT 1 FROM outgoing busy "
            "WHERE busy.chain=p.chain AND busy.raw IS NOT NULL AND busy.state IN ('prepared','broadcast','review'))) "
            "ORDER BY (p.state='prepared' OR (p.chain!='qbit' AND p.raw IS NOT NULL)) DESC,"
            "p.checked,(p.kind='gas') DESC,(p.kind='sweep') DESC,p.id LIMIT 1",
            (chain, timestamp()),
        ).fetchone()
        if not item:
            return False
        source = item["source"]
        for net in sorted({source, chain}):
            lock_network(db, net)
        job = db.execute("SELECT * FROM outgoing WHERE id=%s FOR UPDATE", (item["id"],)).fetchone()
        if not job:
            return False
        if db.execute(
            "SELECT 1 FROM networks WHERE chain=ANY(%s) AND incident", (list({source, chain}),)
        ).fetchone():
            if chain == "qbit":
                db.execute("UPDATE outgoing SET retry_after=%s WHERE id=%s", (timestamp() + 30, job["id"]))
                return False
            raise Unavailable("Source network is under reconciliation.")
        pair = readers(source)
        payout_pair = readers(chain) if chain != "qbit" and chain != source else pair
        if not job["raw"]:
            try:
                for r in pair:
                    r.check()
                confirm_deposit(db, job, pair)
                if chain == "qbit":
                    order = db.execute(
                        "SELECT reserved FROM orders WHERE id=%s", (job["order_id"],)
                    ).fetchone()
                    if job["kind"] == "refund":
                        lock_treasury(db)
                        treasury = db.execute("SELECT spendable FROM deployment").fetchone()
                        held = db.execute(
                            "SELECT COALESCE(sum(reserved),0) AS n FROM orders WHERE chain!='qbit'"
                        ).fetchone()["n"]
                        fee = int(os.environ["SWAP_FEE_RESERVE_SAT"])
                        if fee <= 0:
                            raise Unavailable("Configure the QBIT refund fee reserve.")
                        reserve = int(job["units"]) + fee
                        if treasury["spendable"] - held < reserve:
                            raise Unavailable("Waiting for QBIT refund funds.")
                    else:
                        reserve = order["reserved"]
                    raw, txid = prepare_qbit(db, core, job, reserve)
                else:
                    if job["kind"] == "sweep" and (
                        job["source_idx"] <= 0 or job["destination"] != keys.address(chain, 0)
                    ):
                        raise Unavailable("Invalid sweep destination.")
                    if job["kind"] == "gas":
                        owner = db.execute(
                            "SELECT idx FROM addresses WHERE chain=%s AND address=%s",
                            (chain, job["destination"]),
                        ).fetchone()
                        if (
                            not owner
                            or job["source_idx"] != 0
                            or job["symbol"] != catalog()[chain].assets[0].symbol
                            or keys.address(chain, owner["idx"]) != job["destination"]
                        ):
                            raise Unavailable("Invalid fee funding destination.")
                    for r in payout_pair:
                        r.check()
                    raw, txid = prepare_source(payout_pair[0].endpoint, keys, job)
            except Unavailable as exc:
                logging.warning("Settlement %s deferred: %s", job["id"], exc)
                db.execute("UPDATE outgoing SET retry_after=%s WHERE id=%s", (timestamp() + 30, job["id"]))
                return False
            db.execute(
                "UPDATE outgoing SET state='prepared',raw=%s,txid=%s WHERE id=%s", (raw, txid, job["id"])
            )
            return True
        if chain == "qbit":
            try:
                tx = core.wallet("gettransaction", job["txid"])
            except RPCError as exc:
                if exc.code != -5:
                    raise
                tx = None
            if tx and tx["confirmations"] >= 1:
                finish(db, job)
                return True
            if tx and tx["confirmations"] < 0:
                db.execute("UPDATE networks SET incident=true WHERE chain=%s", (source,))
                return False
        else:
            for r in payout_pair:
                r.check()
            receipt = agree(payout_pair, lambda r: source_receipt(r, job))
            if receipt == "failed":
                db.execute("UPDATE outgoing SET state='failed' WHERE id=%s", (job["id"],))
                return True
            if receipt == "unverified":
                db.execute("UPDATE outgoing SET state='review' WHERE id=%s", (job["id"],))
                db.execute("UPDATE networks SET incident=true WHERE chain=%s", (source,))
                return False
            if receipt:
                finish(db, job)
                return True
            if agree(payout_pair, lambda r: expired_source(r, job)):
                db.execute("UPDATE outgoing SET state='expired' WHERE id=%s", (job["id"],))
                return True
        try:
            confirm_deposit(db, job, pair)
        except Unavailable:
            if chain != "qbit":
                raise
            db.execute("UPDATE outgoing SET retry_after=%s WHERE id=%s", (timestamp() + 30, job["id"]))
            return False
        if chain == "qbit":
            if core.rpc("sendrawtransaction", job["raw"]) != job["txid"]:
                raise Unavailable("QBIT transaction identity mismatch.")
        else:
            broadcast_source(payout_pair[0].endpoint, job)
        if job["kind"] == "payout":
            db.execute("UPDATE orders SET state='confirming' WHERE id=%s", (job["order_id"],))
        db.execute(
            "UPDATE outgoing SET state='broadcast',checked=clock_timestamp() WHERE id=%s", (job["id"],)
        )
        return job["state"] == "prepared"


def audit_qbit(core):
    with connect() as db:
        for p in db.execute(
            "SELECT p.*,d.chain AS source FROM outgoing p JOIN deposits d ON d.id=p.deposit_id "
            "WHERE p.kind='payout' AND p.chain='qbit' AND p.state='confirmed' AND p.confirmed>%s",
            (timestamp() - 7 * 86400,),
        ).fetchall():
            if core.wallet("gettransaction", p["txid"])["confirmations"] < 1:
                lock_network(db, p["source"])
                db.execute("UPDATE networks SET incident=true WHERE chain=%s", (p["source"],))
                db.execute("UPDATE orders SET state='review' WHERE id=%s", (p["order_id"],))


def audit_asset_payouts(chain, pair=None):
    with connect() as db:
        verify(db)
        lock_network(db, chain)
        for job in db.execute(
            "SELECT * FROM outgoing WHERE kind='payout' AND chain=%s AND state='confirmed' AND confirmed>%s",
            (chain, timestamp() - 7 * 86400),
        ).fetchall():
            if pair is None:
                pair = readers(chain)
                for source in pair:
                    source.check()
            receipt = agree(pair, lambda r: source_receipt(r, job))
            if not receipt or receipt in ("failed", "unverified"):
                db.execute("UPDATE networks SET incident=true WHERE chain=%s", (chain,))
                db.execute("UPDATE orders SET state='review' WHERE id=%s", (job["order_id"],))
                return


def maintain_source(chain, keys):
    if one_way():
        audit_asset_payouts(chain)
    else:
        pair = readers(chain)
        for source in pair:
            source.check()
        inventory(chain, keys, pair)
        audit_asset_payouts(chain, pair)


def run():
    from concurrent.futures import ThreadPoolExecutor

    keys = Keys()

    def private_loop(chain):
        last_inventory = 0
        while True:
            delay = 4
            try:
                core = Core() if chain == "qbit" else None
                if chain == "qbit":
                    monitor_core(core)
                if process(chain, core, keys):
                    continue
                if time.monotonic() - last_inventory > 60:
                    if chain == "qbit":
                        audit_qbit(core)
                        replenish(keys)
                        replenish_qbit(core)
                    else:
                        maintain_source(chain, keys)
                    last_inventory = time.monotonic()
            except Exception as exc:
                if isinstance(exc, RateLimited):
                    delay = exc.retry_after
                logging.warning("%s signer waiting (%s).", chain, type(exc).__name__)
            time.sleep(delay)

    replenish(keys)
    with ThreadPoolExecutor(max_workers=len(catalog()) + 1) as pool:
        list(pool.map(private_loop, ["qbit", *catalog()]))
