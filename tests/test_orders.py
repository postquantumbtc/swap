from concurrent.futures import ThreadPoolExecutor

import pytest
from embit import bech32
from qbitswap.__main__ import approve_refund
from qbitswap.catalog import Problem, timestamp
from qbitswap.chains import Point, Transfer
from qbitswap.custody import Keys
from qbitswap.db import connect
from qbitswap.rpc import Unavailable
from qbitswap.settlement import replenish
from qbitswap.watcher import scan_once
from qbitswap.web import app


class Source:
    step = 16

    def __init__(self, now):
        self.blocks = {10: Point(10, "start", now)}
        self.events = []

    def check(self):
        pass

    def point(self, height):
        return self.blocks[height]

    def expiry_watermark(self, point):
        return point.time

    def head(self):
        return max(self.blocks)

    def scan(self, start, end, targets):
        return [e for e in self.events if start <= e.height <= end and e.address in targets]


@pytest.fixture
def market(database, monkeypatch, tmp_path):
    monkeypatch.setenv("SWAP_NETWORK", "regtest")
    database()
    for key, val in {
        "SWAP_OPEN": "1",
        "SWAP_ORDER_LIMIT_SAT": "20000000000",
        "SWAP_DAILY_LIMIT_SAT": "40000000000",
        "SWAP_FEE_RESERVE_SAT": "50000",
    }.items():
        monkeypatch.setenv(key, val)
    seed = tmp_path / "seed"
    seed.write_text(bytes(range(64)).hex())
    monkeypatch.setenv("SWAP_SEED_FILE", str(seed))
    keys = Keys()
    replenish(keys)
    now = timestamp()
    pair = [Source(now), Source(now)]
    scan_once("bitcoin", pair)
    with connect() as db:
        db.execute("UPDATE deployment SET spendable=10000000000,healthy=true,observed=%s", (now,))
    payload = {
        "asset": "BTC",
        "chain": "bitcoin",
        "amount": "0.001",
        "refund_address": keys.address("bitcoin", 9),
        "recipient": bech32.encode("qbcrt", 2, bytes(range(32))),
    }
    return app.test_client(), payload, pair


def submit(client, q):
    headers = {"Authorization": "Bearer " + q["tracking_key"]}
    return client.post("/api/v1/orders", json={"quote_id": q["id"]}, headers=headers)


def test_reverse_reservations_and_fee_capacity(market, monkeypatch):
    client, original, _ = market
    now = timestamp()
    source = bech32.encode("qbcrt", 2, bytes(range(32)))
    with connect() as db:
        db.execute("INSERT INTO addresses VALUES('qbit',1,%s)", (source,))
        db.execute("INSERT INTO addresses VALUES('qbit',2,%s)", (bech32.encode("qbcrt", 2, b"2" * 32),))
        db.execute("UPDATE networks SET observed=%s WHERE chain='qbit'", (now,))
        db.execute("INSERT INTO custody_balances VALUES('bitcoin',0,'BTC',199900,%s)", (now,))
    fields = dict(chain="bitcoin", asset="BTC", amount="100", direction="from_qbit")
    assert client.post("/api/v1/quotes", json={**fields, "recipient": source}).status_code == 400
    payload = {**fields, "recipient": original["refund_address"]}
    quotes = [client.post("/api/v1/quotes", json=payload).json for _ in range(2)]
    assert quotes[0]["net_amount"] == "0.000999" and quotes[0]["receive_asset"] == "BTC"
    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = list(pool.map(lambda q: submit(app.test_client(), q), quotes))
    assert sorted(a.status_code for a in accepted) == [201, 409]
    order = next(a for a in accepted if a.status_code == 201).json
    assert order["deposit_address"] == source
    with connect() as db:
        held = db.execute("SELECT reserved,gas_reserved FROM orders").fetchone()
        assert held["reserved"] == 100 * 10**8 and held["gas_reserved"] == 100000
    assert client.post("/api/v1/quotes?preview=1", json=fields).json["limit_message"]

    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    with connect() as db:
        db.execute("UPDATE custody_balances SET units=10000000000")
    assert not client.get("/api/v1/assets").json["networks"][0]["assets"][0]["from_qbit_available"]
    for path, body in (("/api/v1/quotes?preview=1", fields), ("/api/v1/quotes", payload)):
        response = client.post(path, json=body)
        assert response.status_code == 503 and response.json["error"] == "Swaps from QBIT are currently disabled."
    for q in quotes:
        retry = submit(client, q)
        if q["id"] == order["id"]:
            assert retry.status_code == 200 and retry.json["deposit_address"] == source
        else:
            assert retry.status_code == 503 and retry.json["error"] == "Swaps from QBIT are currently disabled."


def test_estimate_without_reservation_and_quote_without_refund_address(market):
    client, payload, _ = market
    fields = {k: payload[k] for k in ("chain", "asset", "amount")}
    preview = client.post("/api/v1/quotes?preview=1", json=fields)
    assert preview.status_code == 200
    assert preview.json["net_qbit"] == "99.9" and "id" not in preview.json
    with connect() as db:
        assert not db.execute("SELECT 1 FROM quotes").fetchone()
    assert client.post("/api/v1/quotes", json=fields).status_code == 400
    quoted = client.post("/api/v1/quotes", json={**fields, "recipient": payload["recipient"]})
    assert quoted.status_code == 201 and "refund_address" not in quoted.json
    assert quoted.json["net_qbit"] == preview.json["net_qbit"]
    assert submit(client, quoted.json).status_code == 201


def test_concurrent_reservations_and_private_tracking(market):
    client, payload, _ = market
    quotes = [client.post("/api/v1/quotes", json=payload).json for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda q: submit(app.test_client(), q), quotes))
    assert sorted(r.status_code for r in responses) == [201, 409]
    success = next(r.json for r in responses if r.status_code == 201)
    key = next(q["tracking_key"] for q in quotes if q["id"] == success["id"])
    assert (
        client.get(
            "/api/v1/orders/" + success["id"], headers={"Authorization": "Bearer " + "X" * 43}
        ).status_code
        == 404
    )
    assert (
        submit(client, {"id": success["id"], "tracking_key": key}).json["deposit_address"]
        == success["deposit_address"]
    )
    with connect() as db:
        assert db.execute("SELECT sum(reserved) AS n FROM orders").fetchone()["n"] == 9990050000


def test_large_btc_orders_and_exact_available_maximum(market, monkeypatch):
    client, payload, _ = market
    monkeypatch.setenv("SWAP_ORDER_LIMIT_SAT", str(1998 * 10**8))
    monkeypatch.setenv("SWAP_DAILY_LIMIT_SAT", str(2997 * 10**8))
    with connect() as db:
        db.execute("UPDATE deployment SET spendable=%s", (10_000 * 10**8,))
    preview = {"chain": "bitcoin", "asset": "BTC"}
    for amount, expected in (("0.01", "999"), ("0.02", "1998")):
        result = client.post("/api/v1/quotes?preview=1", json={**preview, "amount": amount})
        assert result.json["net_qbit"] == expected and result.json["limit_message"] is None
    result = client.post("/api/v1/quotes?preview=1", json={**preview, "amount": "0.02000001"})
    assert result.status_code == 200 and result.json["net_qbit"] == "1998.000999"
    assert "0.02 BTC" in result.json["limit_message"]
    assert client.post("/api/v1/quotes", json={**payload, "amount": "0.02000001"}).status_code == 422
    quotes = [client.post("/api/v1/quotes", json={**payload, "amount": "0.02"}).json for _ in range(2)]
    assert submit(client, quotes[0]).status_code == 201
    restricted = submit(client, quotes[1])
    assert restricted.status_code == 409 and "0.01 BTC" in restricted.json["error"]
    with connect() as db:
        held = db.execute("SELECT sum(reserved) AS held FROM orders").fetchone()["held"]
        db.execute("UPDATE deployment SET spendable=%s", (held + 999 * 10**8 + 50000 - 1,))
    limited = client.post("/api/v1/quotes", json={**payload, "amount": "0.01"})
    assert limited.status_code == 409 and "0.00999999 BTC" in limited.json["error"]


def test_rpc_disagreement_and_source_reorg(market):
    client, payload, pair = market
    q = client.post("/api/v1/quotes", json=payload).json
    o = submit(client, q).json
    now = timestamp()
    for r in pair:
        r.blocks[11] = Point(11, "agreed", now)
        r.events = [Transfer("abc:0", o["deposit_address"], "BTC", 100000, 11, "agreed", now)]
    pair[1].blocks[11] = Point(11, "other", now)
    with pytest.raises(Unavailable):
        scan_once("bitcoin", pair)
    with connect() as db:
        assert not db.execute("SELECT 1 FROM outgoing").fetchone()
    pair[1].blocks[11] = pair[0].blocks[11]
    scan_once("bitcoin", pair)
    scan_once("bitcoin", pair)
    with connect() as db:
        assert db.execute("SELECT count(*) AS n FROM outgoing").fetchone()["n"] == 1
    for r in pair:
        r.blocks[11] = Point(11, "replacement", now)
        r.events = []
    scan_once("bitcoin", pair)
    with connect() as db:
        assert not db.execute("SELECT 1 FROM outgoing").fetchone()
        assert db.execute("SELECT state FROM orders").fetchone()["state"] == "awaiting"
        assert not db.execute("SELECT canonical FROM deposits").fetchone()["canonical"]


def test_late_deposit_after_expiry_and_network_validation(market, monkeypatch):
    client, payload, pair = market
    assert (
        client.post(
            "/api/v1/quotes", json={**payload, "recipient": bech32.encode("qbc", 2, bytes(range(32)))}
        ).status_code
        == 400
    )
    assert client.post("/api/v1/quotes", json={**payload, "asset": "USDT"}).status_code == 400
    q = client.post("/api/v1/quotes", json=payload).json
    o = submit(client, q).json
    monkeypatch.setattr("qbitswap.watcher.timestamp", lambda: q["deadline"] + 10)
    for r in pair:
        r.blocks[11] = Point(11, "expiry", q["deadline"] + 1)
    scan_once("bitcoin", pair)
    with connect() as db:
        assert db.execute("SELECT state,reserved FROM orders").fetchone() == {
            "state": "expired",
            "reserved": 0,
        }
    for r in pair:
        r.blocks[12] = Point(12, "late", q["deadline"] + 2)
        r.events = [Transfer("late:0", o["deposit_address"], "BTC", 100000, 12, "late", q["deadline"] + 2)]
    scan_once("bitcoin", pair)
    with connect() as db:
        assert db.execute("SELECT state FROM deposits").fetchone()["state"] == "review"
        assert not db.execute("SELECT 1 FROM outgoing").fetchone()
        deposit = db.execute("SELECT id FROM deposits").fetchone()["id"]
        with pytest.raises(Problem, match="recorded refund address"):
            approve_refund(db, deposit, o["deposit_address"])
        assert approve_refund(db, deposit) == approve_refund(db, deposit, payload["refund_address"])


def test_browser_order_and_private_link(market, tmp_path, monkeypatch):
    import os
    import threading

    from werkzeug.serving import make_server

    chrome = os.getenv("SWAP_TEST_CHROME")
    if not chrome:
        pytest.skip("Set SWAP_TEST_CHROME for the browser rehearsal.")
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    _, payload, _ = market
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with playwright.sync_playwright() as browser_engine:
            browser = browser_engine.chromium.launch(executable_path=chrome)
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.goto(f"http://127.0.0.1:{server.server_port}")
            page.get_by_text("1 QBIT = 1,000 Satoshi", exact=True).wait_for()
            page.get_by_role("button", name="Choose paying token and network").click()
            assert page.locator("#direction").is_disabled()
            page.get_by_role("dialog").get_by_role("button", name="BTC Bitcoin").click()
            page.get_by_label("Amount to send").fill(payload["amount"])
            page.get_by_text("99.9", exact=True).wait_for()
            page.get_by_label("QBIT receiving address").fill(payload["recipient"])
            assert not page.get_by_label("Refund address", exact=False).count()
            page.get_by_role("button", name="Review swap").click()
            page.get_by_text("99.9 QBIT", exact=True).wait_for()
            page.get_by_role("button", name="Accept quote").click()
            page.locator("#qr").wait_for()
            page.wait_for_function("document.querySelector('#qr').naturalWidth > 0")
            addr = page.get_by_label("Deposit address", exact=True).input_value()
            assert "#order=" in page.url and addr.startswith("bcrt1")
            page.reload()
            page.get_by_label("Deposit address", exact=True).wait_for()
            assert page.get_by_label("Deposit address", exact=True).input_value() == addr
            page.set_viewport_size({"width": 375, "height": 812})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not failures
            browser.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_mainnet_qbit_only_opening_and_later_bidirectional_gate(database, monkeypatch):
    from qbitswap.catalog import catalog

    monkeypatch.setenv("SWAP_NETWORK", "main")
    monkeypatch.setenv("SWAP_OPEN", "1")
    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    monkeypatch.setenv("SWAP_ORDER_LIMIT_SAT", str(20000 * 10**8))
    monkeypatch.setenv("SWAP_DAILY_LIMIT_SAT", str(100000 * 10**8))
    monkeypatch.setenv("SWAP_FEE_RESERVE_SAT", "150000")
    database()
    now = timestamp()
    with connect() as db:
        db.execute("UPDATE deployment SET healthy=true, observed=%s, spendable=150000", (now,))
        db.execute("UPDATE networks SET observed=%s WHERE chain!='qbit'", (now,))
        for chain in catalog():
            db.execute("INSERT INTO addresses VALUES(%s,1,'deposit-one'),(%s,2,'deposit-two')", (chain, chain))
    client = app.test_client()
    assert not client.get("/api/v1/assets").json["trading_open"]
    with connect() as db:
        db.execute("UPDATE deployment SET spendable=%s", (50000 * 10**8,))
        db.execute("UPDATE networks SET observed=0 WHERE chain='solana'")
    assert not client.get("/api/v1/assets").json["trading_open"]
    with connect() as db:
        db.execute("UPDATE networks SET observed=%s WHERE chain='solana'", (now,))
    listing = client.get("/api/v1/assets").json
    assert listing["trading_open"] and all(n["available"] for n in listing["networks"])
    assert not any(a["from_qbit_available"] for n in listing["networks"] for a in n["assets"])
    fields = dict(chain="bitcoin", asset="BTC", amount="0.01", recipient=bech32.encode("qbc", 2, bytes(range(32))))
    quote = client.post("/api/v1/quotes", json=fields)
    assert quote.status_code == 201 and quote.json["net_qbit"] == "999"
    assert submit(client, quote.json).status_code == 201
    with connect() as db:
        assert db.execute("SELECT activated,to_qbit_activated FROM deployment").fetchone() == {
            "activated": False, "to_qbit_activated": True
        }
        db.execute("UPDATE networks SET observed=0 WHERE chain='solana'")
    listing = client.get("/api/v1/assets").json
    assert listing["trading_open"] and {n["id"] for n in listing["networks"] if not n["available"]} == {"solana"}
    monkeypatch.setenv("SWAP_MODE", "both")
    assert not client.get("/api/v1/assets").json["trading_open"]
    monkeypatch.setenv("SWAP_MODE", "unknown")
    assert not client.get("/api/v1/assets").json["trading_open"]


def test_mainnet_requires_all_fourteen_rehearsals_and_funding(database, monkeypatch):
    from qbitswap.catalog import catalog

    monkeypatch.setenv("SWAP_NETWORK", "main")
    for k, v in {
        "SWAP_OPEN": "1",
        "SWAP_ORDER_LIMIT_SAT": "100000000",
        "SWAP_DAILY_LIMIT_SAT": "500000000",
        "SWAP_FEE_RESERVE_SAT": "10000",
    }.items():
        monkeypatch.setenv(k, v)
    database()
    routes = [(k, a.symbol) for k, c in catalog().items() for a in c.assets]
    now = timestamp()
    with connect() as db:
        db.execute("UPDATE networks SET observed=%s", (now,))
        for k in catalog():
            db.execute("INSERT INTO addresses VALUES(%s,1,'test-address')", (k,))
        for chain, symbol in routes[:-1]:
            db.execute("INSERT INTO rehearsals VALUES(%s,%s,'local test only')", (chain, symbol))
        db.execute("UPDATE deployment SET healthy=true,observed=%s,spendable=100000000", (now,))
    client = app.test_client()
    assert client.get("/api/v1/assets").json["trading_open"] is False
    with connect() as db:
        db.execute("INSERT INTO rehearsals VALUES(%s,%s,'local test only')", routes[-1])
        for chain, symbol in routes[:-1]:
            db.execute("INSERT INTO reverse_rehearsals VALUES(%s,%s,'local test only')", (chain, symbol))
            db.execute("INSERT INTO custody_balances VALUES(%s,0,%s,%s,%s)", (chain, symbol, 10**20, now))
    assert client.get("/api/v1/assets").json["trading_open"] is False
    with connect() as db:
        db.execute("INSERT INTO reverse_rehearsals VALUES(%s,%s,'local test only')", routes[-1])
        db.execute("INSERT INTO addresses VALUES('qbit',1,'test-address')")
    assert client.get("/api/v1/assets").json["trading_open"] is False
    with connect() as db:
        db.execute("INSERT INTO custody_balances VALUES(%s,0,%s,%s,%s)", (*routes[-1], 10**20, now))
        db.execute("UPDATE networks SET observed=0 WHERE chain='qbit'")
    assert client.get("/api/v1/assets").json["trading_open"] is False
    with connect() as db:
        db.execute("UPDATE networks SET observed=%s WHERE chain='qbit'", (now,))
    data = client.get("/api/v1/assets").json
    assert data["trading_open"] and all(
        n["available"] and all(a["from_qbit_available"] for a in n["assets"]) for n in data["networks"]
    )
    with connect() as db:
        db.execute("UPDATE networks SET observed=0 WHERE chain='solana'")
    data = client.get("/api/v1/assets").json
    assert data["trading_open"] and {n["id"] for n in data["networks"] if not n["available"]} == {"solana"}
    with connect() as db:
        db.execute("UPDATE deployment SET spendable=0")
    assert client.get("/api/v1/assets").json["trading_open"] is False
