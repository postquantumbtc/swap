import os
import threading
import uuid

import psycopg
import pytest
from embit import bech32
from psycopg import sql
from psycopg.conninfo import make_conninfo

from qbitswap.catalog import timestamp
from qbitswap.chains import Point
from qbitswap.custody import Keys
from qbitswap.db import connect, initialize
from qbitswap.readiness import serve_requests
from qbitswap.settlement import replenish
from qbitswap.watcher import scan_once
from qbitswap.web import app


@pytest.fixture
def database(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to exercise PostgreSQL.")
    schema = "swap_test_" + uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        monkeypatch.setenv("DATABASE_URL", make_conninfo(url, options="-c search_path=" + schema))
        try:
            yield initialize
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def quote_worker(database, monkeypatch):
    stop = threading.Event()
    thread = threading.Thread(target=serve_requests, args=(stop,))

    def start(factory=None):
        if factory is not None:
            monkeypatch.setattr("qbitswap.readiness.readers", factory)
        thread.start()

    yield start
    stop.set()
    if thread.is_alive():
        thread.join(timeout=40)
        assert not thread.is_alive()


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
