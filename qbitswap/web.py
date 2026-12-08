import base64
import hashlib
import io
import os
import re
import secrets
import uuid
from pathlib import Path

import psycopg
import qrcode
import requests
from embit import bech32
from flask import Flask, jsonify, request, send_from_directory
from qrcode.image.svg import SvgPathImage
from werkzeug.exceptions import HTTPException

from .catalog import (
    CHAINS,
    Problem,
    address,
    amount_units,
    asset_proceeds,
    catalog,
    cross_rate,
    delivery_fee,
    display,
    find_asset,
    max_payment_units,
    network,
    one_way,
    proceeds,
    timestamp,
)
from .db import (
    asset_capacity,
    authorized_quote,
    availability,
    connect,
    limits,
    lock_network,
    lock_treasury,
    order_capacity,
    reverse_capacity,
)
from .readiness import cached_point, request_point

ROOT = Path(__file__).resolve().parents[1]
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 8192


def body(fields, optional=()):
    data = request.get_json()
    if (
        not isinstance(data, dict)
        or not set(fields) <= data.keys() <= set(fields).union(optional)
        or any(not isinstance(v, str) for v in data.values())
    ):
        raise Problem("Invalid request fields.")
    return data


def bearer():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or not 32 <= len(header[7:]) <= 100:
        raise Problem("A private tracking key is required.", 401)
    return header[7:]


def qbit_address(value):
    hrp = {"main": "qbc", "aden": "aden", "regtest": "qbcrt"}[network()]
    if len(value) <= 90:
        version, program = bech32.decode(hrp, value)
        if version == 2 and program is not None and len(program) == 32:
            return value.lower()
    raise Problem("Enter a native QBIT address for this network.")


@app.errorhandler(Problem)
def problem(err):
    return jsonify(error=str(err)), err.status


@app.errorhandler(HTTPException)
def http_error(err):
    return jsonify(error=err.name), err.code


@app.errorhandler(psycopg.Error)
@app.errorhandler(KeyError)
def unavailable(err):
    app.logger.warning("Swap storage or configuration is unavailable (%s).", type(err).__name__)
    return jsonify(error="Swap service temporarily unavailable."), 503


@app.after_request
def headers(response):
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    if "/api/" in request.path or response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def index():
    return send_from_directory(ROOT, "index.html")


@app.get("/aden/")
def aden_index():
    if os.getenv("SWAP_ADEN_BACKEND") or network() == "aden":
        return index()
    raise Problem("The Aden deployment is unavailable.", 503)


@app.before_request
def network_gateway():
    match = re.fullmatch(r"(/aden)?(/api/v1/(?:assets|quotes|orders(?:/[0-9a-fA-F-]{36})?))", request.path)
    if not match:
        return
    target = "aden" if match[1] else "main"
    url = os.getenv("SWAP_" + target.upper() + "_BACKEND")
    if not url:
        if match[1]:
            raise Problem("The Aden deployment is unavailable.", 503)
        return
    if request.method not in ("GET", "POST", "HEAD"):
        raise Problem("Unsupported request method.", 405)
    headers = {k: request.headers[k] for k in ("Content-Type", "Authorization") if k in request.headers}
    try:
        reply = requests.request(
            request.method,
            url.rstrip("/") + match[2],
            params=request.args,
            data=request.get_data(),
            headers=headers,
            timeout=(3, 45),
            allow_redirects=False,
        )
        if reply.headers.get("Content-Type", "").split(";")[0] != "application/json":
            raise Problem("The selected swap deployment is unavailable.", 503)
        return app.response_class(reply.content, status=reply.status_code, mimetype="application/json")
    except requests.RequestException as e:
        raise Problem("The selected swap deployment is unavailable.", 503) from e


@app.get("/<path:path>")
def asset_file(path):
    return send_from_directory(ROOT / "public", path)


@app.get("/healthz")
def health():
    return jsonify(status="ok")


@app.get("/api/v1/assets")
def assets():
    opened = False
    ready = set()
    reverse = set()
    configured = catalog()
    if os.getenv("SWAP_OPEN") == "1":
        try:
            with connect() as db:
                now = timestamp()
                status = availability(db, now)
                ready = status["ready_chains"]
                if status["reverse_enabled"] and status["qbit_ready"]:
                    for k in ready & configured.keys():
                        for a in configured[k].assets:
                            if asset_capacity(db, k, a, now) > 0:
                                reverse.add((k, a.symbol))
            opened = True
        except (Problem, psycopg.Error, KeyError):
            pass
    chains = [
        {
            "id": k,
            "name": c.name,
            "available": k in ready,
            "assets": [
                {
                    "symbol": a.symbol,
                    "decimals": a.decimals,
                    "contract": (a.contract or None) if configured else None,
                    "from_qbit_available": (k, a.symbol) in reverse,
                }
                for a in c.assets
            ],
        }
        for k, c in (configured or CHAINS).items()
    ]
    return jsonify(
        network=network(), trading_open=opened, networks=chains, btc_sats_per_qbit=1000, fee_bps=10
    )


def quote_view(row):
    asset = find_asset(row["chain"], row["symbol"])
    reverse = row["direction"] == "from_qbit"
    amounts = quote_amounts(reverse, asset, row["gross"], row["net"])
    return dict(
        id=str(row["id"]),
        chain=row["chain"],
        asset=asset.symbol,
        direction=row["direction"],
        amount=display(row["units"], 8 if reverse else asset.decimals),
        recipient=row["recipient"],
        **amounts,
        btc_rate=str(row["rate"]),
        price_time=row["priced_at"],
        deadline=row["deadline"],
        **({"refund_address": row["refund"]} if row["refund"] else {}),
    )


def quote_amounts(reverse, asset, gross, net):
    symbol, decimals = (asset.symbol, asset.decimals) if reverse else ("QBIT", 8)
    result = dict(
        receive_asset=symbol,
        pay_asset="QBIT" if reverse else asset.symbol,
        gross_amount=display(gross, decimals),
        fee_amount=display(gross - net, decimals),
        net_amount=display(net, decimals),
    )
    if not reverse:
        result.update(
            gross_qbit=result["gross_amount"], fee_qbit=result["fee_amount"], net_qbit=result["net_amount"]
        )
    return result


def reverse_notice(capacity):
    if capacity <= 0:
        return "The receiving treasury currently has no available balance for this route."
    return f"The current maximum for a swap is {display(capacity)} QBIT."


def size_notice(capacity, asset, rate):
    maximum = max_payment_units(capacity, asset, rate)
    if (
        capacity < int(os.getenv("SWAP_MIN_PAYOUT_SAT", "5673"))
        or maximum < 1
        or (asset.symbol == "BTC" and maximum < 294)
    ):
        return "There is currently no capacity for another swap."
    return f"The current maximum for a swap is {display(maximum, asset.decimals)} {asset.symbol}."


@app.post("/api/v1/quotes")
def make_quote():
    preview = request.args.get("preview") == "1"
    fields = ("chain", "asset", "amount")
    data = (
        body(fields, optional=("direction",))
        if preview
        else body((*fields, "recipient"), optional=("refund_address", "direction"))
    )
    direction = data.get("direction", "to_qbit")
    if direction not in ("to_qbit", "from_qbit"):
        raise Problem("Choose a supported swap direction.")
    reverse = direction == "from_qbit"
    chain = data["chain"]
    if chain not in catalog():
        raise Problem("Choose a configured network for this deployment.", 503 if not catalog() else 400)
    asset = find_asset(chain, data["asset"])
    units = amount_units(data["amount"], 8 if reverse else asset.decimals)
    dest = (
        None
        if preview
        else (address(chain, data["recipient"]) if reverse else qbit_address(data["recipient"]))
    )
    refund = (
        address("qbit" if reverse else chain, data["refund_address"]) if "refund_address" in data else None
    )
    if os.getenv("SWAP_OPEN") != "1":
        raise Problem("Trading is closed.", 503)
    if one_way():
        with connect() as db:
            availability(db, timestamp(), chain, reverse=reverse, activate=False)
        request_point(chain)
    with connect() as db:
        now = timestamp()
        status = availability(db, now, chain, reverse=reverse)
        if reverse and not status["qbit_ready"]:
            raise Problem("QBIT deposits are currently unavailable for this route.", 503)
        rate, updated = cross_rate(asset, now)
        gross, net = (asset_proceeds if reverse else proceeds)(units, asset, rate)
        # Core's default ML-DSA dust threshold is 1,891 vB at 3 sat/vB.
        if (units if reverse else net) < int(os.getenv("SWAP_MIN_PAYOUT_SAT", "5673")) or (
            chain == "bitcoin" and (net < 546 if reverse else units < 294)
        ):
            raise Problem("The amount is below the network's minimum transferable output.", 422)
        if reverse:
            capacity = reverse_capacity(db, chain, asset, rate, now)
            notice = reverse_notice(capacity) if units > capacity else None
        else:
            capacity, _ = order_capacity(db, status["spendable"], now)
            notice = size_notice(capacity, asset, rate) if net > capacity else None
        if preview:
            return jsonify(
                **quote_amounts(reverse, asset, gross, net),
                price_time=updated,
                limit_message=notice,
            )
        if notice:
            raise Problem(notice, 422 if (units if reverse else net) > limits()[0] else 409)
        key = secrets.token_urlsafe(32)
        row = db.execute(
            "INSERT INTO quotes(id,secret,chain,symbol,units,gross,net,rate,priced_at,created,deadline,recipient,refund,direction) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (
                uuid.uuid4(),
                hashlib.sha256(key.encode()).digest(),
                chain,
                asset.symbol,
                units,
                gross,
                net,
                rate,
                updated,
                now,
                now + (3600 if reverse or chain == "bitcoin" else 900),
                dest,
                refund,
                direction,
            ),
        ).fetchone()
    return jsonify(**quote_view(row), tracking_key=key), 201


def order_view(db, row):
    order = db.execute("SELECT * FROM orders WHERE id=%s", (row["id"],)).fetchone()
    if not order:
        raise Problem("Order not found.", 404)
    image = qrcode.make(order["address"], image_factory=SvgPathImage)
    buf = io.BytesIO()
    image.save(buf)
    payments = db.execute(
        "SELECT kind,state,txid FROM outgoing WHERE order_id=%s AND kind!='sweep' ORDER BY id", (row["id"],)
    ).fetchall()
    for p in payments:
        if not p["txid"] or network() == "regtest":
            continue
        if (p["kind"] == "payout") == (row["direction"] == "to_qbit"):
            base = "https://explorer.postquantumbtc.org/" + ("aden/" if network() == "aden" else "")
            p["explorer"] = base + "tx/" + p["txid"]
        elif network() == "main":
            base = {
                "bitcoin": "https://mempool.space/tx/",
                "ethereum": "https://etherscan.io/tx/",
                "bsc": "https://bscscan.com/tx/",
                "base": "https://basescan.org/tx/",
                "arbitrum": "https://arbiscan.io/tx/",
                "solana": "https://explorer.solana.com/tx/",
                "tron": "https://tronscan.org/#/transaction/",
            }[row["chain"]]
            p["explorer"] = base + p["txid"]
    deposits = []
    for d in db.execute(
        "SELECT symbol,amount,reference,state FROM deposits WHERE order_id=%s AND canonical ORDER BY id",
        (row["id"],),
    ):
        deposits.append(
            {**d, "amount": display(d["amount"], find_asset(order["chain"], d["symbol"]).decimals)}
        )
    return dict(
        **quote_view(row),
        state=order["state"],
        deposit_address=order["address"],
        qr="data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode(),
        payments=payments,
        deposits=deposits,
    )


@app.post("/api/v1/orders")
def accept():
    data = body(("quote_id",))
    try:
        order_id = uuid.UUID(data["quote_id"])
    except ValueError:
        raise Problem("Invalid quote ID.")
    key = bearer()
    with connect() as db:
        row = authorized_quote(db, order_id, key, lock=True)
        if db.execute("SELECT 1 FROM orders WHERE id=%s", (order_id,)).fetchone():
            return jsonify(order_view(db, row))
        reverse = row["direction"] == "from_qbit"
        deposit_chain = "qbit" if reverse else row["chain"]
        if one_way():
            now = timestamp()
            availability(db, now, row["chain"], reverse=reverse, activate=False)
            if now >= row["deadline"] or (row["symbol"] != "BTC" and now - row["priced_at"] > 120):
                raise Problem("This quote expired. Request a new quote.", 409)
            request_point(deposit_chain)
        for name in sorted({row["chain"], deposit_chain}):
            lock_network(db, name)
        lock_treasury(db)
        now = timestamp()
        status = availability(db, now, row["chain"], reverse=reverse)
        if now >= row["deadline"] or (row["symbol"] != "BTC" and now - row["priced_at"] > 120):
            raise Problem("This quote expired. Request a new quote.", 409)
        asset = find_asset(row["chain"], row["symbol"])
        gas = 0
        if reverse:
            if not status["qbit_ready"]:
                raise Problem("QBIT deposits are currently unavailable for this route.", 503)
            capacity = reverse_capacity(db, row["chain"], asset, row["rate"], now)
            reserve = row["units"]
            gas = delivery_fee(row["chain"])
            if reserve > capacity:
                raise Problem(reverse_notice(capacity), 409)
        else:
            capacity, fee = order_capacity(db, status["spendable"], now)
            reserve = row["net"] + fee
            if row["net"] > capacity:
                raise Problem(size_notice(capacity, asset, row["rate"]), 409)
        addr = db.execute(
            "SELECT a.address FROM addresses a WHERE a.chain=%s AND NOT EXISTS "
            "(SELECT 1 FROM orders o WHERE o.chain=a.chain AND o.address=a.address) ORDER BY idx LIMIT 1",
            (deposit_chain,),
        ).fetchone()
        if not addr:
            raise Problem("Deposit address pool is replenishing.", 503)
        if one_way():
            point = cached_point(db, deposit_chain)
            if point is None:
                raise Problem("The deposit network check expired. Retry the order.", 503)
            height, block_hash = point.height, point.hash
        else:
            checkpoint = db.execute(
                "SELECT height,block_hash FROM networks WHERE chain=%s", (deposit_chain,)
            ).fetchone()
            height, block_hash = checkpoint["height"], checkpoint["block_hash"]
        db.execute(
            "INSERT INTO orders(id,chain,address,created,reserved,state,gas_reserved,start_height,start_hash,scan_height,scan_hash) "
            "VALUES(%s,%s,%s,%s,%s,'awaiting',%s,%s,%s,%s,%s)",
            (order_id, deposit_chain, addr["address"], now, reserve, gas, height, block_hash, height, block_hash),
        )
        return jsonify(order_view(db, row)), 201


@app.get("/api/v1/orders/<uuid:order_id>")
def track(order_id):
    key = bearer()
    with connect() as db:
        return jsonify(order_view(db, authorized_quote(db, order_id, key)))
