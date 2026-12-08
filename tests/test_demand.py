from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from embit import bech32

from qbitswap import readiness, settlement, watcher
from qbitswap.catalog import catalog, timestamp
from qbitswap.chains import Point, Transfer, reader
from qbitswap.custody import Keys
from qbitswap.db import connect, initialize
from qbitswap.web import app
from test_orders import submit
from test_routes import FixtureRPC


class CountingRPC(FixtureRPC):
    def __init__(self, chain, asset, address, identity):
        super().__init__(chain, asset, address, 0)
        self.identity = identity
        self.calls = []
        self.block_time = timestamp()

    def rpc(self, method, *args):
        self.calls.append(method)
        if method == "scantxoutset":
            return {"unspents": []}
        if method == "getBalance":
            return {"value": 0}
        if method == "getAccountInfo" and args[0] not in {a.contract for a in catalog()[self.chain].assets}:
            return {"value": None}
        if method == "eth_getBalance" or (method == "eth_call" and args[0]["data"] != "0x313ce567"):
            return "0x0"
        result = super().rpc(method, *args)
        if method == "getblockheader":
            result.update(time=self.block_time, mediantime=self.block_time)
        if method == "eth_getBlockByNumber":
            result.update(timestamp=hex(self.block_time))
        return result

    def post(self, path, data):
        self.calls.append(path)
        if path.endswith("/getaccount"):
            return {"balance": 0}
        if data.get("function_selector") == "balanceOf(address)":
            return {"constant_result": ["0"]}
        return super().post(path, data)


@pytest.mark.parametrize("net", ["main", "aden"])
def test_idle_rpc_and_per_chain_quote_cache(database, monkeypatch, tmp_path, quote_worker, net):
    monkeypatch.setenv("SWAP_NETWORK", net)
    if net == "aden":
        monkeypatch.setenv(
            "SWAP_TEST_REGISTRY", str(Path(__file__).resolve().parents[1] / "deploy/aden-registry.json")
        )
    for key, value in {
        "SWAP_OPEN": "1",
        "SWAP_ORDER_LIMIT_SAT": "20000000000",
        "SWAP_DAILY_LIMIT_SAT": "40000000000",
        "SWAP_FEE_RESERVE_SAT": "50000",
    }.items():
        monkeypatch.setenv(key, value)
    seed = tmp_path / "test-seed"
    seed.write_text(bytes(range(64)).hex())
    monkeypatch.setenv("SWAP_SEED_FILE", str(seed))
    keys = Keys()
    database()
    settlement.replenish(keys)
    now = timestamp()
    with connect() as db:
        db.execute("UPDATE deployment SET healthy=true,spendable=%s,observed=%s", (200 * 10**8, now))
    endpoints = {
        k: [CountingRPC(k, c.assets[0], keys.address(k, 0), c.identity) for _ in range(2)]
        for k, c in catalog().items()
    }

    def sources(chain):
        return tuple(reader(chain, ep) for ep in endpoints[chain])

    def calls():
        return {k: [len(ep.calls) for ep in sides] for k, sides in endpoints.items()}

    monkeypatch.setattr(settlement, "readers", sources)
    # One eager watcher and inventory cycle, over the same empty ledger and the same 14 transports.
    monkeypatch.setenv("SWAP_MODE", "both")
    for chain in endpoints:
        watcher.scan_once(chain, sources(chain))
        settlement.maintain_source(chain, keys)
    before = sum(sum(v) for v in calls().values())
    assert all(min(v) > 0 for v in calls().values())
    for sides in endpoints.values():
        for ep in sides:
            ep.calls.clear()
    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    quote_worker(sources)
    client = app.test_client()
    for _ in range(3):
        assert client.get("/api/v1/assets").json["trading_open"]
        for chain in endpoints:
            for archived in (False, True):
                assert not watcher.scan_due(chain, lambda: sources(chain), archived=archived)
            settlement.maintain_source(chain, keys)
            assert not settlement.process(chain, None, keys)
    assert sum(sum(v) for v in calls().values()) == 0
    print(f"{net}: eager idle cycle {before} external calls; 3 demand-driven idle cycles 0")

    body = {"chain": "bitcoin", "asset": "BTC", "amount": "0.001"}
    reverse = client.post("/api/v1/quotes?preview=1", json={**body, "direction": "from_qbit"})
    assert reverse.status_code == 503 and sum(sum(v) for v in calls().values()) == 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        previews = list(
            pool.map(lambda _: app.test_client().post("/api/v1/quotes?preview=1", json=body), range(8))
        )
    assert all(p.status_code == 200 and p.json["net_qbit"] == "99.9" for p in previews)
    counts = calls()
    assert counts["bitcoin"] == [4, 4]
    assert all(v == [0, 0] for k, v in counts.items() if k != "bitcoin")
    dest = bech32.encode("qbc" if net == "main" else "aden", 2, bytes(range(32)))
    q = client.post("/api/v1/quotes", json={**body, "recipient": dest}).json
    order = submit(client, q)
    assert order.status_code == 201 and calls() == counts
    with connect() as db:
        saved = db.execute(
            "SELECT start_height,start_hash,scan_height,scan_hash FROM orders WHERE id=%s", (q["id"],)
        ).fetchone()
        assert saved == dict(
            start_height=101,
            start_hash=endpoints["bitcoin"][0].hash,
            scan_height=101,
            scan_hash=endpoints["bitcoin"][0].hash,
        )
    q2 = client.post("/api/v1/quotes", json={**body, "recipient": dest}).json
    monkeypatch.setattr(readiness, "timestamp", lambda: now + readiness.CACHE_SECONDS + 1)
    endpoints["bitcoin"][1].hash = "different block"
    assert submit(client, q2).status_code == 503
    failed = calls()
    assert client.post("/api/v1/quotes?preview=1", json=body).status_code == 503 and calls() == failed
    assert all(v == [0, 0] for k, v in failed.items() if k != "bitcoin")
    assert submit(client, q).json["deposit_address"] == order.json["deposit_address"]
    with connect() as db:
        assert db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 1
    monkeypatch.setattr("qbitswap.web.cross_rate", lambda asset, now: (Decimal("0.001"), now))
    bnb = client.post("/api/v1/quotes?preview=1", json={"chain": "bsc", "asset": "BNB", "amount": "1"})
    assert bnb.status_code == 200 and calls()["bitcoin"] == failed["bitcoin"]
    before_inventory = calls()
    with connect() as db:
        settlement.refresh_account(db, "bsc")
    assert all(new > old for new, old in zip(calls()["bsc"], before_inventory["bsc"]))
    assert all(calls()[k] == before_inventory[k] for k in endpoints if k != "bsc")
    endpoints["bitcoin"][1].hash = endpoints["bitcoin"][0].hash
    monkeypatch.setattr(
        readiness, "timestamp", lambda: now + readiness.CACHE_SECONDS + readiness.FAILURE_SECONDS + 4
    )
    assert submit(client, q2).status_code == 201


def test_hot_and_archived_addresses_keep_independent_replay_positions(market, monkeypatch, quote_worker):
    client, payload, pair = market
    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    quote_worker(lambda chain: pair)
    now = timestamp()

    def order():
        q = client.post("/api/v1/quotes", json={**payload, "amount": "0.00001"}).json
        return submit(client, q).json

    def scan(archived=False):
        return watcher.scan_due("bitcoin", lambda: pair, archived=archived)

    old = order()
    with connect() as db:
        db.execute("UPDATE quotes SET deadline=%s WHERE id=%s", (now - 1, old["id"]))
    for node in pair:
        node.blocks[11] = Point(11, "eleven", now + 1)
    monkeypatch.setattr(watcher, "timestamp", lambda: now + 2)
    assert scan()
    with connect() as db:
        assert (
            db.execute("SELECT state FROM orders WHERE id=%s", (old["id"],)).fetchone()["state"] == "expired"
        )
        db.execute("UPDATE route_checks SET valid_until=0")
    live = order()
    for node in pair:
        node.blocks[12] = Point(12, "twelve", now + 2)
        node.events = [
            Transfer(ref, o["deposit_address"], "BTC", 1000, 12, "twelve", now + 2)
            for ref, o in (("late:0", old), ("on-time:0", live))
        ]
    assert scan() and not scan() and not scan(archived=True)
    with connect() as db:
        assert db.execute("SELECT reference FROM deposits").fetchall() == [{"reference": "on-time:0"}]
        assert (
            db.execute("SELECT scan_height FROM orders WHERE id=%s", (old["id"],)).fetchone()["scan_height"]
            == 11
        )
    monkeypatch.setattr(watcher, "timestamp", lambda: now + 2 + watcher.ARCHIVE_SECONDS)
    assert scan(archived=True)
    with connect() as db:
        assert (
            db.execute("SELECT state FROM deposits WHERE reference='late:0'").fetchone()["state"] == "review"
        )
        assert db.execute("SELECT count(*) AS n FROM outgoing").fetchone()["n"] == 1
        db.execute("UPDATE outgoing SET raw='test-signed-bytes',txid='test-txid',state='confirmed'")
        db.execute("UPDATE orders SET state='paid',reserved=0,next_scan=0 WHERE id=%s", (live["id"],))
    for node in pair:
        node.blocks[12] = Point(12, "replacement", now + 3)
        node.events = []
    assert scan(archived=True)
    with connect() as db:
        assert db.execute("SELECT incident FROM networks WHERE chain='bitcoin'").fetchone()["incident"]
        assert (
            db.execute("SELECT state FROM orders WHERE id=%s", (live["id"],)).fetchone()["state"] == "review"
        )
        assert (
            db.execute("SELECT canonical FROM deposits WHERE reference='on-time:0'").fetchone()["canonical"]
            is False
        )
        assert db.execute("SELECT raw FROM outgoing").fetchone()["raw"] == "test-signed-bytes"


def test_legacy_order_migration_resumes_at_covered_height(market, monkeypatch):
    client, body, pair = market
    q = client.post("/api/v1/quotes", json=body).json
    order = submit(client, q).json
    with connect() as db:
        db.execute("UPDATE orders SET start_height=NULL,start_hash=NULL,scan_height=NULL,scan_hash=NULL")
    initialize()
    with connect() as db:
        assert db.execute("SELECT start_height,scan_height,scan_hash FROM orders").fetchone() == dict(
            start_height=None, scan_height=10, scan_hash="start"
        )
    for node in pair:
        now = timestamp()
        node.blocks[11] = Point(11, "legacy-payment", now)
        node.events = [
            Transfer("legacy:1", order["deposit_address"], "BTC", 100000, 11, "legacy-payment", now)
        ]
    monkeypatch.setenv("SWAP_MODE", "to_qbit")
    assert watcher.scan_due("bitcoin", lambda: pair)
    with connect() as db:
        assert db.execute("SELECT state,scan_height FROM orders").fetchone() == dict(
            state="verified", scan_height=11
        )
