import argparse
import json
import logging
import os
import sys
from pathlib import Path

from psycopg import sql

from .catalog import (
    Problem,
    address,
    amount_units,
    catalog,
    find_asset,
    network,
    timestamp,
)
from .db import connect, initialize, lock_network, verify
from .settlement import protect_asset_reservations, refresh_account


def approve_refund(db, deposit, verified_address=None):
    row = db.execute("SELECT chain FROM deposits WHERE id=%s", (deposit,)).fetchone()
    if not row:
        raise Problem("Unknown deposit.")
    lock_network(db, row["chain"])
    row = db.execute(
        "SELECT d.*,q.refund FROM deposits d JOIN quotes q ON q.id=d.order_id WHERE d.id=%s FOR UPDATE OF d",
        (deposit,),
    ).fetchone()
    existing = db.execute(
        "SELECT id,destination FROM outgoing WHERE deposit_id=%s AND kind='refund'", (deposit,)
    ).fetchone()
    recorded = row["refund"] or row["review_address"]
    supplied = address(row["chain"], verified_address) if verified_address is not None else None
    if supplied and recorded and supplied != recorded:
        raise Problem("The supplied address differs from the recorded refund address.")
    if existing:
        if supplied and supplied != existing["destination"]:
            raise Problem("A refund to another address has already been approved.")
        return existing["id"]
    if row["state"] != "review" or not row["canonical"]:
        raise Problem("This deposit is not eligible for a refund.")
    destination = recorded or supplied
    if not destination:
        raise Problem("Verify the payer and supply their return address with --address.")
    protect_asset_reservations(db, row["chain"], row["symbol"], row["amount"])
    job = db.execute(
        "INSERT INTO outgoing(kind,order_id,deposit_id,chain,symbol,destination,units,created) "
        "VALUES('refund',%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (row["order_id"], deposit, row["chain"], row["symbol"], destination, row["amount"], timestamp()),
    ).fetchone()
    db.execute(
        "UPDATE deposits SET state='refund_approved',review_address=%s WHERE id=%s", (destination, deposit)
    )
    return job["id"]


def treasury_move(db, kind, chain, index, symbol, amount):
    asset = find_asset(chain, symbol)
    lock_network(db, chain)
    source = db.execute("SELECT address FROM addresses WHERE chain=%s AND idx=%s", (chain, index)).fetchone()
    treasury = db.execute("SELECT address FROM treasuries WHERE chain=%s", (chain,)).fetchone()
    if not source or not treasury or (kind == "gas" and (chain == "bitcoin" or asset.contract)):
        raise Problem("Unknown address index or unsupported gas asset.")
    destination = source if kind == "gas" else treasury
    units = amount_units(amount, asset.decimals)
    protect_asset_reservations(
        db,
        chain,
        symbol if kind == "gas" else catalog()[chain].assets[0].symbol,
        units if kind == "gas" else 1,
    )
    return db.execute(
        "INSERT INTO outgoing(kind,chain,symbol,source_idx,destination,units,created) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            kind,
            chain,
            symbol,
            0 if kind == "gas" else index,
            destination["address"],
            units,
            timestamp(),
        ),
    ).fetchone()["id"]


def export_rehearsals(db):
    if network() != "aden":
        raise Problem("Export public rehearsal evidence from Aden.")
    routes = []
    for chain, c in catalog().items():
        for a in c.assets:
            ids = {}
            for direction, kind, key in (
                ("to_qbit", "payout", "payout"),
                ("to_qbit", "refund", "refund"),
                ("from_qbit", "payout", "reverse_payout"),
                ("from_qbit", "refund", "reverse_refund"),
            ):
                row = db.execute(
                    "SELECT p.txid,d.reference FROM outgoing p JOIN deposits d ON d.id=p.deposit_id JOIN quotes q ON q.id=d.order_id "
                    "WHERE d.canonical AND q.chain=%s AND q.symbol=%s AND q.direction=%s AND p.kind=%s AND p.state='confirmed' "
                    "ORDER BY p.id DESC LIMIT 1",
                    (chain, a.symbol, direction, kind),
                ).fetchone()
                if not row:
                    raise Problem(f"Missing confirmed {key} rehearsal for {chain}/{a.symbol}.")
                ids[key] = row
            routes.append(dict(chain=chain, symbol=a.symbol, **ids))
    return {"network": "aden", "routes": routes}


def import_rehearsals(db, path):
    report = json.loads(Path(path).read_text())
    routes = {(k, a.symbol) for k, c in catalog().items() for a in c.assets}
    if (
        network() != "main"
        or report["network"] != "aden"
        or {(r["chain"], r["symbol"]) for r in report["routes"]} != routes
    ):
        raise Problem("Expected a complete Aden rehearsal report for mainnet activation.")
    for r in report["routes"]:
        if not all(
            r.get(k, {}).get("txid") and r[k].get("reference")
            for k in ("payout", "refund", "reverse_payout", "reverse_refund")
        ):
            raise Problem("Incomplete rehearsal transaction evidence.")
        db.execute(
            "INSERT INTO rehearsals VALUES(%s,%s,%s) ON CONFLICT(chain,symbol) DO UPDATE SET evidence=excluded.evidence",
            (r["chain"], r["symbol"], json.dumps(r)),
        )
        db.execute(
            "INSERT INTO reverse_rehearsals VALUES(%s,%s,%s) ON CONFLICT(chain,symbol) DO UPDATE SET evidence=excluded.evidence",
            (r["chain"], r["symbol"], json.dumps(r)),
        )


def main():
    parser = argparse.ArgumentParser(prog="python -m qbitswap", description="Operate the QBIT swap service.")
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ("init-db", "watch", "signer", "status", "review", "export-rehearsals"):
        sub.add_parser(cmd)
    inventory = sub.add_parser("inventory")
    inventory.add_argument(
        "--refresh", choices=catalog(), metavar="CHAIN", help="Read this account from both source providers."
    )
    inventory.add_argument(
        "--index", type=int, default=0, help="Deposit address index. Zero selects the treasury."
    )
    sub.add_parser("grant-web").add_argument("role")
    refund = sub.add_parser("approve-refund")
    refund.add_argument("deposit", type=int)
    refund.add_argument("--address", help="Verified return address on the deposit network.")
    sub.add_parser("retry-source").add_argument("outgoing", type=int)
    sub.add_parser("import-rehearsals").add_argument("file")
    for cmd in ("sweep", "gas"):
        p = sub.add_parser(cmd)
        p.add_argument("chain", choices=catalog())
        p.add_argument("index", type=int)
        p.add_argument("symbol")
        p.add_argument("amount")
    args = parser.parse_args()
    if args.command == "init-db":
        return initialize()
    if args.command == "watch":
        from .watcher import run

        return run()
    if args.command == "signer":
        from .settlement import run

        return run()
    with connect() as db:
        verify(db)
        if args.command == "status":
            result = {
                "treasury": db.execute("SELECT * FROM deployment").fetchone(),
                "networks": db.execute("SELECT * FROM networks ORDER BY chain").fetchall(),
                "quote_checks": db.execute(
                    "SELECT chain,requested,height,block_time,valid_until FROM route_checks ORDER BY chain"
                ).fetchall(),
                "order_scans": db.execute(
                    "SELECT chain,state,count(*) AS addresses,min(next_scan) AS next_scan FROM orders "
                    "GROUP BY chain,state ORDER BY chain,state"
                ).fetchall(),
                "outgoing": db.execute(
                    "SELECT id,kind,chain,state,txid FROM outgoing WHERE state!='confirmed' ORDER BY id"
                ).fetchall(),
            }
        elif args.command == "review":
            result = db.execute(
                "SELECT id,order_id,chain,symbol,amount,reference FROM deposits "
                "WHERE canonical AND state='review' ORDER BY id"
            ).fetchall()
        elif args.command == "inventory":
            if args.refresh:
                refresh_account(db, args.refresh, args.index)
            elif args.index:
                raise Problem("Choose a network with --refresh to look up an address index.")
            result = {
                "treasuries": db.execute("SELECT * FROM treasuries").fetchall(),
                "balances": db.execute(
                    "SELECT b.*,COALESCE(a.address,t.address) AS address FROM custody_balances b "
                    "LEFT JOIN addresses a USING(chain,idx) JOIN treasuries t ON t.chain=b.chain "
                    "ORDER BY b.chain,b.idx,b.symbol"
                ).fetchall(),
            }
        elif args.command == "approve-refund":
            result = {"outgoing_id": approve_refund(db, args.deposit, args.address)}
        elif args.command == "retry-source":
            from .custody import expired_source, source_receipt
            from .chains import agree, readers

            job = db.execute("SELECT * FROM outgoing WHERE id=%s FOR UPDATE", (args.outgoing,)).fetchone()
            if not job or job["chain"] == "qbit" or job["state"] not in ("failed", "expired"):
                raise Problem("Only a failed or expired source transaction can be replaced.")
            pair = readers(job["chain"])
            for r in pair:
                r.check()
            receipt = agree(pair, lambda r: source_receipt(r, job))
            if receipt != "failed" and not (
                receipt is None and agree(pair, lambda r: expired_source(r, job))
            ):
                raise Problem("The previous source transaction has no verified replacement condition.")
            db.execute(
                "INSERT INTO outgoing_history VALUES(%s,%s,%s,%s)",
                (job["id"], job["txid"], job["raw"], job["state"]),
            )
            db.execute(
                "UPDATE outgoing SET raw=NULL,txid=NULL,state='queued',retry_after=0 WHERE id=%s",
                (job["id"],),
            )
            result = {"outgoing_id": job["id"]}
        elif args.command in ("sweep", "gas"):
            result = {
                "outgoing_id": treasury_move(
                    db, args.command, args.chain, args.index, args.symbol, args.amount
                )
            }
        elif args.command == "export-rehearsals":
            result = export_rehearsals(db)
        elif args.command == "import-rehearsals":
            return import_rehearsals(db, args.file)
        elif args.command == "grant-web":
            role = sql.Identifier(args.role)
            password = os.getenv("SWAP_WEB_DB_PASSWORD")
            if password:
                exists = db.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (args.role,)).fetchone()
                statement = (
                    "ALTER ROLE {} LOGIN PASSWORD {}" if exists else "CREATE ROLE {} LOGIN PASSWORD {}"
                )
                db.execute(sql.SQL(statement).format(role, sql.Literal(password)))
            db.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
            db.execute(
                sql.SQL(
                    "GRANT SELECT ON deployment,networks,addresses,rehearsals,reverse_rehearsals,custody_balances,pending_treasury_transfers,quotes,orders,deposits TO {}"
                ).format(role)
            )
            db.execute(sql.SQL("GRANT INSERT ON quotes,orders TO {}").format(role))
            db.execute(sql.SQL("GRANT SELECT, UPDATE(requested) ON route_checks TO {}").format(role))
            db.execute(sql.SQL("GRANT UPDATE(activated,to_qbit_activated) ON deployment TO {}").format(role))
            db.execute(sql.SQL("GRANT SELECT (id,kind,order_id,state,txid) ON outgoing TO {}").format(role))
            return
        print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        main()
    except Problem as exc:
        sys.exit(str(exc))
