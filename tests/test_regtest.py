"""Real Bitcoin and Qbitcoin nodes, independent Bitcoin peers and PostgreSQL."""

import base64
import json
import os
import secrets
import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager

import pytest
from qbitswap.__main__ import approve_refund
from qbitswap.catalog import Problem
from qbitswap.custody import Keys
from qbitswap.db import connect
from qbitswap.rpc import Core, Endpoint
from qbitswap.settlement import monitor_core, process, replenish
from qbitswap.watcher import readers, scan_due, scan_once
from qbitswap.web import app


def wait(fn):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            if fn():
                return
        except (ConnectionError, OSError, RuntimeError):
            pass
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for a local node.")


def mine_blocks(node, count, address):
    for offset in range(0, count, 4):
        tip = node.rpc("generatetoaddress", min(4, count - offset), address)[-1]
    return tip


@contextmanager
def node(binary, path):
    from qbitswap.rpc import Unavailable

    path.mkdir()
    with socket.socket() as a, socket.socket() as b:
        for sock in (a, b):
            sock.bind(("127.0.0.1", 0))
        rpc_port, peer_port = a.getsockname()[1], b.getsockname()[1]
    password = secrets.token_hex(20)
    url = f"http://127.0.0.1:{rpc_port}"
    ep = Endpoint(url, auth=("test", password))
    proc = subprocess.Popen(
        [
            binary,
            "-regtest",
            f"-datadir={path}",
            f"-rpcport={rpc_port}",
            f"-port={peer_port}",
            "-rpcuser=test",
            "-rpcpassword=" + password,
            "-fallbackfee=0.0001",
            "-txindex=1",
            "-dnsseed=0",
            f"-bind=127.0.0.1:{peer_port}",
            "-listenonion=0",
            "-listen=1",
            "-connect=0",
            "-server=1",
            "-printtoconsole=0",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:

        def started():
            if proc.poll() is not None:
                raise AssertionError(proc.stderr.read().decode())
            try:
                return ep.rpc("getblockcount") == 0
            except Unavailable:
                return False

        wait(started)
        yield ep, peer_port, password
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=30)
        proc.stderr.close()


def test_bitcoin_to_qbit_and_full_refund(database, monkeypatch, tmp_path, quote_worker):
    btc_bin, qbit_bin = os.getenv("BITCOIND"), os.getenv("QBITD")
    if not btc_bin or not qbit_bin:
        pytest.skip("Set BITCOIND and QBITD for the dual-chain rehearsal.")
    monkeypatch.setenv("SWAP_NETWORK", "regtest")
    for key, value in {
        "SWAP_OPEN": "1",
        "SWAP_ORDER_LIMIT_SAT": "30000000000",
        "SWAP_DAILY_LIMIT_SAT": "100000000000",
        "SWAP_FEE_RESERVE_SAT": "50000",
        "QBIT_WALLET": "treasury",
    }.items():
        monkeypatch.setenv(key, value)
    seed = tmp_path / "signer"
    seed.write_text(secrets.token_bytes(64).hex())
    monkeypatch.setenv("SWAP_SEED_FILE", str(seed))
    database()
    with ExitStack() as stack:
        first, p1, pass1 = stack.enter_context(node(btc_bin, tmp_path / "btc-a"))
        second, p2, pass2 = stack.enter_context(node(btc_bin, tmp_path / "btc-b"))
        qbit, _, qpass = stack.enter_context(node(qbit_bin, tmp_path / "qbit"))
        observer, qport, opass = stack.enter_context(node(qbit_bin, tmp_path / "qbit-observer"))
        qbit.rpc("addnode", f"127.0.0.1:{qport}", "add")
        for side, ep, password in (("A", qbit, qpass), ("B", observer, opass)):
            monkeypatch.setenv("SWAP_QBIT_RPC_" + side, ep.url)
            auth = base64.b64encode(("test:" + password).encode()).decode()
            monkeypatch.setenv(
                "SWAP_QBIT_RPC_HEADERS_" + side, json.dumps({"Authorization": "Basic " + auth})
            )
        first.rpc("addnode", f"127.0.0.1:{p2}", "add")
        wait(lambda: bool(second.rpc("getpeerinfo")))
        for side, ep, password in (("A", first, pass1), ("B", second, pass2)):
            monkeypatch.setenv("SWAP_BITCOIN_RPC_" + side, ep.url)
            auth = base64.b64encode(("test:" + password).encode()).decode()
            monkeypatch.setenv(
                "SWAP_BITCOIN_RPC_HEADERS_" + side, json.dumps({"Authorization": "Basic " + auth})
            )
        for key, val in {
            "QBIT_RPC_URL": qbit.url,
            "QBIT_RPC_USER": "test",
            "QBIT_RPC_PASSWORD": qpass,
        }.items():
            monkeypatch.setenv(key, val)
        qbit.rpc("createwallet", "treasury")
        qbit.rpc("createwallet", "recipient")
        first.rpc("createwallet", "customer")

        def customer(method, *args):
            return first.rpc(method, *args, path="/wallet/customer")

        core, keys = Core(), Keys()
        miner = core.wallet("getnewaddress")
        recipient = qbit.rpc("getnewaddress", path="/wallet/recipient")
        mine_blocks(core, 110, miner)
        btc_miner = customer("getnewaddress")

        def mine(n):
            tip = mine_blocks(first, n, btc_miner)
            wait(lambda: second.rpc("getbestblockhash") == tip)

        mine(105)
        customer("sendtoaddress", keys.address("bitcoin", 0), "1.0")
        mine(6)
        replenish(keys)
        monitor_core(core)
        pair = readers("bitcoin")
        monkeypatch.setenv("SWAP_MODE", "to_qbit")
        quote_worker()
        def active_pass():
            with connect() as db:
                db.execute("UPDATE orders SET next_scan=0 WHERE chain='bitcoin'")
            while scan_due("bitcoin", lambda: pair):
                pass

        client = app.test_client()
        assert client.get("/api/v1/assets").json["trading_open"]

        def order():
            payload = {
                "chain": "bitcoin",
                "asset": "BTC",
                "amount": "0.001",
                "recipient": recipient,
            }
            resp = client.post("/api/v1/quotes", json=payload)
            assert resp.status_code == 201, resp.json
            q = resp.json
            assert (q["gross_qbit"], q["fee_qbit"], q["net_qbit"]) == ("100", "0.1", "99.9")
            headers = {"Authorization": "Bearer " + q["tracking_key"]}
            result = client.post("/api/v1/orders", json={"quote_id": q["id"]}, headers=headers)
            assert result.status_code == 201, result.json
            assert (
                client.post("/api/v1/orders", json={"quote_id": q["id"]}, headers=headers).json[
                    "deposit_address"
                ]
                == result.json["deposit_address"]
            )
            assert client.get("/api/v1/orders/" + q["id"]).status_code == 401
            return result.json, lambda: client.get("/api/v1/orders/" + q["id"], headers=headers).json

        o, track = order()
        customer("sendtoaddress", o["deposit_address"], "0.001")
        mine(1)
        active_pass()
        assert track()["state"] == "awaiting"
        mine(5)
        active_pass()
        assert track()["state"] == "verified"
        # A previously matched deposit and a valid quote cannot authorize a signature on one RPC's word.
        with monkeypatch.context() as patch:
            patch.setattr("qbitswap.settlement.readers", lambda chain: pair)
            patch.setattr(pair[1], "scan", lambda start, end, targets: [])
            assert not process("qbit", core, keys)
        with connect() as db:
            assert db.execute("SELECT state,raw,txid FROM outgoing").fetchone() == {"state":"queued", "raw":None, "txid":None}
            db.execute("UPDATE outgoing SET retry_after=0")
        assert process("qbit", core, keys)
        prepared = track()["payments"][0]["txid"]
        # Lose finality on the other provider after signing. The recorded bytes stay off the network.
        with monkeypatch.context() as patch:
            patch.setattr("qbitswap.settlement.readers", lambda chain: pair)
            patch.setattr(pair[0], "head", lambda: 0)
            assert not process("qbit", core, keys)
        assert core.rpc("getrawmempool") == [] and track()["payments"][0]["state"] == "prepared"
        with connect() as db:
            db.execute("UPDATE outgoing SET retry_after=0")
        original = core.rpc

        def lose_reply(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "sendrawtransaction":
                raise RuntimeError("Simulated lost broadcast response.")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(core, "rpc", lose_reply)
            with pytest.raises(RuntimeError, match="lost broadcast"):
                process("qbit", core, keys)
        assert track()["payments"][0]["state"] == "prepared"
        restarted = Core()
        process("qbit", restarted, keys)
        assert restarted.rpc("getrawmempool") == [prepared]
        restarted.rpc("generatetoaddress", 1, miner)
        process("qbit", restarted, keys)
        assert track()["state"] == "paid"
        assert qbit.rpc("getreceivedbyaddress", recipient, path="/wallet/recipient") == __import__(
            "decimal"
        ).Decimal("99.9")
        monitor_core(core)
        bad, check = order()
        customer("sendtoaddress", bad["deposit_address"], "0.0008")
        mine(6)
        active_pass()
        assert check()["state"] == "review"
        return_address = customer("getnewaddress")
        with connect() as db:
            dep = db.execute("SELECT id FROM deposits WHERE order_id=%s", (bad["id"],)).fetchone()
            with pytest.raises(Problem, match="Verify the payer"):
                approve_refund(db, dep["id"])
            with pytest.raises(Problem, match="valid"):
                approve_refund(db, dep["id"], recipient)
            assert approve_refund(db, dep["id"], return_address) == approve_refund(db, dep["id"])
            with pytest.raises(Problem, match="recorded refund address"):
                approve_refund(db, dep["id"], customer("getnewaddress"))
        process("bitcoin", core, keys)
        process("bitcoin", core, keys)
        mine(6)
        process("bitcoin", core, keys)
        assert check()["state"] == "refunded"
        assert customer("getreceivedbyaddress", return_address) == __import__("decimal").Decimal("0.0008")
        from decimal import Decimal

        from qbitswap.settlement import inventory, replenish_qbit

        replenish_qbit(core)
        wait(lambda: observer.rpc("getbestblockhash") == qbit.rpc("getbestblockhash"))
        qpair = readers("qbit")
        monkeypatch.setenv("SWAP_MODE", "both")
        scan_once("bitcoin", pair)
        scan_once("qbit", qpair)
        inventory("bitcoin", keys, pair)
        monitor_core(core)
        destination = customer("getnewaddress")
        quoted = client.post(
            "/api/v1/quotes",
            json=dict(
                chain="bitcoin", asset="BTC", direction="from_qbit", amount="10", recipient=destination
            ),
        )
        assert quoted.status_code == 201, quoted.json
        assert quoted.json["net_amount"] == "0.0000999"
        headers = {"Authorization": "Bearer " + quoted.json["tracking_key"]}
        order = client.post("/api/v1/orders", json={"quote_id": quoted.json["id"]}, headers=headers)
        assert order.status_code == 201 and order.json["deposit_address"].startswith("qbcrt1z")

        def status():
            return client.get("/api/v1/orders/" + quoted.json["id"], headers=headers).json

        qbit.rpc("sendtoaddress", order.json["deposit_address"], "10", path="/wallet/recipient")
        for count, expected in ((1, "awaiting"), (5, "verified")):
            tip = core.rpc("generatetoaddress", count, miner)[-1]
            wait(lambda: observer.rpc("getbestblockhash") == tip)
            scan_once("qbit", qpair)
            assert status()["state"] == expected
        assert process("bitcoin", core, keys)
        saved = status()["payments"][0]["txid"]
        assert process("bitcoin", core, keys)
        assert first.rpc("getrawmempool") == [saved]
        mine(6)
        assert process("bitcoin", Core(), keys)
        assert status()["state"] == "paid" and len(status()["payments"]) == 1
        assert customer("getreceivedbyaddress", destination) == Decimal("0.0000999")
