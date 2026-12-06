"""Real QBIT delivery with controlled source RPC histories for the other 13 routes."""

import base64
import json
import os
import secrets
from decimal import Decimal

import pytest
from eth_utils import keccak
from qbitswap.__main__ import approve_refund
from qbitswap.catalog import CHAINS, catalog, timestamp
from qbitswap.chains import Point, Transfer, reader
from qbitswap.custody import Keys
from qbitswap.db import connect
from qbitswap.rpc import Core
from qbitswap.settlement import monitor_core, process, replenish, replenish_qbit
from qbitswap.watcher import scan_once
from qbitswap.web import app
from solders.transaction import Transaction
from test_regtest import node, wait
from test_routes import FixtureRPC
from tronpy.proto import calculate_txid_from_raw_data


class LedgerEndpoint(FixtureRPC):
    def __init__(self, chain, keys):
        super().__init__(chain, catalog()[chain].assets[0], keys.address(chain, 0), 0)
        self.blocks = {1: Point(1, "first", timestamp())}
        self.transfers = []
        self.confirmed = {}
        self.published = set()
        self.endpoint = self
        self.step = 16

    def check(self):
        pass

    def point(self, height):
        return self.blocks[height]

    def expiry_watermark(self, point):
        return point.time

    def head(self):
        return max(self.blocks)

    def scan(self, start, end, targets):
        return [e for e in self.transfers if start <= e.height <= end and e.address in targets]

    def add(self, event):
        self.blocks[event.height] = Point(event.height, event.hash, event.time)
        self.transfers.append(event)
        self.confirmed[event.reference.partition(":")[0]] = event.height

    def rpc(self, method, *args):
        if method == "eth_sendRawTransaction":
            txid = "0x" + keccak(bytes.fromhex(args[0][2:])).hex()
        elif method == "sendTransaction":
            txid = str(Transaction.from_bytes(base64.b64decode(args[0])).signatures[0])
        elif method == "getSignatureStatuses":
            h = self.confirmed.get(args[0][0])
            return {"value": [{"confirmationStatus": "finalized", "slot": h, "err": None} if h else None]}
        elif method == "eth_getTransactionReceipt":
            h = self.confirmed.get(args[0])
            return {"blockNumber": hex(h), "blockHash": self.point(h).hash, "status": "0x1"} if h else None
        elif method == "isBlockhashValid":
            return {"value": True}
        else:
            return super().rpc(method, *args)
        self.published.add(txid)
        return txid

    def post(self, path, data):
        if path.endswith("/broadcasttransaction"):
            txid = calculate_txid_from_raw_data(data["raw_data"])
            self.published.add(txid)
            return {"result": True, "txid": txid}
        if path.endswith("/gettransactioninfobyid"):
            h = self.confirmed.get(data["value"])
            return {"id": data["value"], "blockNumber": h} if h else {}
        return super().post(path, data)


def test_source_routes_through_orders_payouts_and_refunds(database, monkeypatch, tmp_path):
    binary = os.getenv("QBITD")
    if not binary:
        pytest.skip("Set QBITD for the multi-network settlement rehearsal.")
    monkeypatch.setenv("SWAP_NETWORK", "regtest")
    seed = tmp_path / "seed"
    seed.write_text(secrets.token_bytes(64).hex())
    monkeypatch.setenv("SWAP_SEED_FILE", str(seed))
    keys = Keys()
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                k: {
                    "identity": str(i + 21000),
                    "tokens": {
                        a.symbol: keys.address(k, 200 + j) for j, a in enumerate(c.assets) if a.contract
                    },
                }
                for i, (k, c) in enumerate(CHAINS.items())
            }
        )
    )
    monkeypatch.setenv("SWAP_TEST_REGISTRY", str(path))
    for k, v in {
        "QBIT_WALLET": "treasury",
        "SWAP_OPEN": "1",
        "SWAP_ORDER_LIMIT_SAT": "5000000000",
        "SWAP_DAILY_LIMIT_SAT": "100000000000",
        "SWAP_FEE_RESERVE_SAT": "50000",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("qbitswap.web.cross_rate", lambda a, now: (Decimal("0.00001"), now))
    database()
    pairs = {k: [LedgerEndpoint(k, keys), LedgerEndpoint(k, keys)] for k in catalog()}
    monkeypatch.setattr("qbitswap.settlement.readers", lambda k: pairs[k])

    def add_block(pair, addr, symbol, amount, txid):
        h = pair[0].head() + 1
        event = Transfer(txid + ":0", addr, symbol, amount, h, f"block-{h}", timestamp())
        for endpoint in pair:
            endpoint.add(event)

    with (
        node(binary, tmp_path / "multi-qbit") as (ep, _, password),
        node(binary, tmp_path / "observer") as (observer, port, _),
    ):
        ep.rpc("addnode", f"127.0.0.1:{port}", "add")
        pairs["qbit"] = [reader("qbit", endpoint) for endpoint in (ep, observer)]
        monkeypatch.setenv("QBIT_RPC_URL", ep.url)
        monkeypatch.setenv("QBIT_RPC_USER", "test")
        monkeypatch.setenv("QBIT_RPC_PASSWORD", password)
        ep.rpc("createwallet", "treasury")
        ep.rpc("createwallet", "recipients")
        core = Core()
        mine_to = core.wallet("getnewaddress")
        for count in (20, 20, 20, 20, 20, 13):
            core.rpc("generatetoaddress", count, mine_to)
        replenish(keys)
        replenish_qbit(core, 32)
        wait(lambda: observer.rpc("getbestblockhash") == ep.rpc("getbestblockhash"))
        monitor_core(core)
        for chain, pair in pairs.items():
            scan_once(chain, pair)
        client = app.test_client()
        for chain, config in catalog().items():
            if chain == "bitcoin":
                continue
            pair = pairs[chain]
            for asset in config.assets:
                recipient = ep.rpc("getnewaddress", path="/wallet/recipients")
                refund = keys.address(chain, 450)
                for exact in (True, False):
                    scan_once(chain, pair)
                    monitor_core(core)
                    q = client.post(
                        "/api/v1/quotes",
                        json={
                            "chain": chain,
                            "asset": asset.symbol,
                            "amount": "1",
                            "recipient": recipient,
                            "refund_address": refund,
                        },
                    )
                    assert q.status_code == 201, q.json
                    key = {"Authorization": "Bearer " + q.json["tracking_key"]}
                    o = client.post("/api/v1/orders", json={"quote_id": q.json["id"]}, headers=key)
                    assert o.status_code == 201, o.json
                    units = 10**asset.decimals if exact else 10**asset.decimals // 2
                    add_block(pair, o.json["deposit_address"], asset.symbol, units, secrets.token_hex(32))
                    scan_once(chain, pair)

                    def tracking():
                        return client.get("/api/v1/orders/" + o.json["id"], headers=key).json

                    if exact:
                        assert process("qbit", core, keys)
                        assert process("qbit", core, keys)
                        core.rpc("generatetoaddress", 1, mine_to)
                        assert process("qbit", core, keys)
                        assert tracking()["state"] == "paid"
                        assert ep.rpc(
                            "getreceivedbyaddress", recipient, path="/wallet/recipients"
                        ) == Decimal("0.999")
                        monitor_core(core)
                    else:
                        assert tracking()["state"] == "review"
                        with connect() as db:
                            dep = db.execute(
                                "SELECT id FROM deposits WHERE order_id=%s", (o.json["id"],)
                            ).fetchone()
                            approve_refund(db, dep["id"])
                        assert process(chain, core, keys)
                        assert process(chain, core, keys)
                        txid = tracking()["payments"][0]["txid"]
                        assert txid in pair[0].published
                        add_block(pair, refund, asset.symbol, units, txid)
                        assert process(chain, core, keys)
                        assert tracking()["state"] == "refunded"
                for exact in (True, False):
                    scan_once(chain, pair)
                    scan_once("qbit", pairs["qbit"])
                    with connect() as db:
                        for coin in config.assets:
                            db.execute(
                                "INSERT INTO custody_balances VALUES(%s,0,%s,%s,%s) ON CONFLICT(chain,idx,symbol) "
                                "DO UPDATE SET units=excluded.units,observed=excluded.observed",
                                (chain, coin.symbol, 10 ** (coin.decimals + 4), timestamp()),
                            )
                    destination = keys.address(chain, 470)
                    q = client.post(
                        "/api/v1/quotes",
                        json=dict(
                            chain=chain,
                            asset=asset.symbol,
                            amount="0.1",
                            direction="from_qbit",
                            recipient=destination,
                            refund_address=recipient,
                        ),
                    )
                    assert q.status_code == 201 and q.json["net_amount"] == "0.0999", q.json
                    key = {"Authorization": "Bearer " + q.json["tracking_key"]}
                    o = client.post("/api/v1/orders", json={"quote_id": q.json["id"]}, headers=key)
                    assert o.status_code == 201, o.json
                    ep.rpc(
                        "sendtoaddress",
                        o.json["deposit_address"],
                        "0.1" if exact else "0.05",
                        path="/wallet/recipients",
                    )
                    tip = core.rpc("generatetoaddress", 6, mine_to)[-1]
                    wait(lambda: observer.rpc("getbestblockhash") == tip)
                    scan_once("qbit", pairs["qbit"])
                    if exact:
                        assert tracking()["state"] == "verified"
                        assert process(chain, core, keys) and process(chain, core, keys)
                        txid = tracking()["payments"][0]["txid"]
                        assert txid in pair[0].published
                        add_block(pair, destination, asset.symbol, 999 * 10**asset.decimals // 10000, txid)
                        assert process(chain, core, keys) and tracking()["state"] == "paid"
                    else:
                        assert tracking()["state"] == "review"
                        with connect() as db:
                            dep = db.execute(
                                "SELECT id FROM deposits WHERE order_id=%s", (o.json["id"],)
                            ).fetchone()
                            approve_refund(db, dep["id"])
                        assert process("qbit", core, keys) and process("qbit", core, keys)
                        core.rpc("generatetoaddress", 1, mine_to)
                        assert process("qbit", core, keys) and tracking()["state"] == "refunded"
                    monitor_core(core)
