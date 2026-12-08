import base64
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
import requests
from eth_account import Account
from qbitswap.catalog import (
    CHAINS,
    Problem,
    address,
    amount_units,
    cross_rate,
    display,
    proceeds,
)
from qbitswap.chains import TRANSFER, ata, finalized_state, reader
from qbitswap.custody import Keys, btc_coins, prepare_source
from qbitswap.rpc import Endpoint, LogRangeError, RateLimited, RPCError, Unavailable
from qbitswap.watcher import agree
from solders.hash import Hash
from solders.transaction import Transaction
from tronpy.keys import Signature, to_hex_address
from tronpy.proto import calculate_txid_from_raw_data


@pytest.mark.parametrize(("header", "wait"), [(None, 60), ("90", 90), ("Thu, 01 Jan 1970 00:02:00 GMT", 100)])
def test_rpc_rate_limit_carries_provider_retry_delay(monkeypatch, header, wait):
    endpoint = Endpoint("https://example.invalid")
    response = requests.Response()
    response.status_code = 429
    if header:
        response.headers["Retry-After"] = header
    monkeypatch.setattr(endpoint.http, "post", lambda *args, **kwargs: response)
    monkeypatch.setattr("qbitswap.rpc.time.time", lambda: 20)
    with pytest.raises(RateLimited) as problem:
        endpoint.rpc("getblockcount")
    assert problem.value.retry_after == wait


def test_paced_reads_share_provider_quota_and_propagate_cooldown(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("qbitswap.rpc.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("qbitswap.rpc.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr("qbitswap.rpc._provider_pacers", {})
    a = Endpoint("https://first.gateway.tatum.io", interval=0.5)
    b = Endpoint("https://second.gateway.tatum.io", interval=0.5)
    calls = []

    def ok(url, json, **kwargs):
        calls.append((json["method"], clock[0]))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"id":1,"result":"0x1"}'
        return response

    monkeypatch.setattr(a.http, "post", ok)
    monkeypatch.setattr(b.http, "post", ok)
    assert a.batch([("first", []), ("second", [])]) == ["0x1", "0x1"]
    assert b.rpc("third") == "0x1"
    assert calls == [("first", 100.0), ("second", 100.5), ("third", 101.0)]
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "10"
    monkeypatch.setattr(a.http, "post", lambda *args, **kwargs: limited)
    with pytest.raises(RateLimited):
        a.rpc("fourth")
    with pytest.raises(RateLimited) as cooldown:
        b.rpc("fifth")
    assert cooldown.value.retry_after == 10 and len(calls) == 3


@pytest.fixture
def keys(monkeypatch, tmp_path):
    path = tmp_path / "test-key"
    path.write_text(bytes(range(64)).hex())
    monkeypatch.setenv("SWAP_NETWORK", "main")
    monkeypatch.setenv("SWAP_SEED_FILE", str(path))
    return Keys()


class FixtureRPC:
    """Recorded response shapes with a single transfer to the specified account."""

    def __init__(self, chain, asset, dest, units):
        self.chain, self.asset, self.dest, self.units = chain, asset, dest, units
        self.identity = CHAINS[chain].identity
        self.hash = "0x" + "42" * 32
        self.sig = "12" * 32
        self.error = False

    def rpc(self, method, *args):
        a, addr, units = self.asset, self.dest, self.units
        if method == "eth_call" and args[0]["data"] == "0x313ce567":
            return "0x06"
        if method == "getAccountInfo":
            from qbitswap.chains import SPL

            return {
                "value": {"owner": str(SPL), "data": {"parsed": {"type": "mint", "info": {"decimals": 6}}}}
            }
        if method == "getblockhash":
            return self.identity if args[0] == 0 else self.hash
        if method == "getblockcount":
            return 106
        if method == "getblockheader":
            return {"hash": self.hash, "time": 1000, "height": 101}
        if method == "eth_chainId":
            return hex(int(self.identity))
        if method == "eth_getBlockByNumber":
            return {"number": "0x65", "hash": self.hash, "timestamp": "0x3e8", "transactions": [self.sig]}
        if method == "debug_traceBlockByHash":
            root = {
                "type": "CALL",
                "to": "0x" + "10" * 20,
                "calls": [{"type": "CALL", "to": addr, "value": hex(0 if a.contract else units)}],
            }
            if self.error:
                root["error"] = "execution reverted"
            return [{"txHash": self.sig, "result": root}]
        if method == "eth_getLogs":
            if not a.contract or self.error:
                return []
            return [
                {
                    "address": a.contract,
                    "topics": ["0x" + TRANSFER, "0x" + "0" * 64, "0x" + addr[2:].zfill(64)],
                    "blockHash": self.hash,
                    "blockNumber": "0x65",
                    "transactionHash": self.sig,
                    "logIndex": "0x1",
                    "data": hex(units),
                }
            ]
        if method == "eth_estimateGas":
            return "0xc350"
        if method == "eth_gasPrice":
            return "0x3b9aca00"
        if method == "eth_getTransactionCount":
            return "0x1"
        if method == "getBlock" and self.chain == "bitcoin":
            raise AssertionError("Bitcoin Core methods are lowercase.")
        if method == "getblock":
            return {
                "hash": self.hash,
                "time": 1000,
                "tx": [
                    {
                        "txid": self.sig,
                        "vin": [{"txid": "0" * 64}],
                        "vout": [
                            {"n": 2, "value": Decimal(units) / 10**8, "scriptPubKey": {"address": addr}}
                        ],
                    }
                ],
            }
        if method == "getGenesisHash":
            return self.identity
        if method == "getSlot":
            return 101
        if method == "getBlock":
            return {"blockhash": self.hash, "blockTime": 1000}
        if method == "getSignaturesForAddress":
            return (
                [{"signature": self.sig, "slot": 101, "err": None}]
                if args[0] == (ata(addr, a.contract) if a.contract else addr)
                else []
            )
        if method == "getTransaction":
            pub = ata(addr, a.contract) if a.contract else addr
            token = (
                [
                    {
                        "mint": a.contract,
                        "owner": addr,
                        "accountIndex": 0,
                        "uiTokenAmount": {"amount": str(units)},
                    }
                ]
                if a.contract
                else []
            )
            return {
                "slot": 101,
                "transaction": {"signatures": [self.sig], "message": {"accountKeys": [{"pubkey": pub}]}},
                "meta": {
                    "err": "failed" if self.error else None,
                    "preBalances": [10],
                    "postBalances": [10 if token else 10 + units],
                    "preTokenBalances": [],
                    "postTokenBalances": token,
                },
            }
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": str(Hash.from_bytes(bytes(range(32))))}}
        raise AssertionError(method)

    def post(self, path, data):
        a, addr, units = self.asset, self.dest, self.units
        if path.endswith("/triggerconstantcontract") and data["function_selector"] == "decimals()":
            return {"constant_result": ["06"]}
        if path.endswith("/getnowblock"):
            return {"blockID": "11" * 32, "block_header": {"raw_data": {"number": 101}}}
        if path.endswith("/getblockbynum"):
            if data["num"] == 0:
                return {"blockID": self.identity}
            contract = {
                "type": "TriggerSmartContract" if a.contract else "TransferContract",
                "parameter": {"value": {"to_address": to_hex_address(addr), "amount": units}},
            }
            return {
                "blockID": self.hash,
                "block_header": {"raw_data": {"timestamp": 1000000}},
                "transactions": [
                    {
                        "txID": self.sig,
                        "ret": [{"contractRet": "REVERT" if self.error else "SUCCESS"}],
                        "raw_data": {"contract": [contract]},
                    }
                ],
            }
        if path.endswith("/gettransactioninfobyblocknum"):
            log = (
                {
                    "address": to_hex_address(a.contract)[2:],
                    "topics": [TRANSFER, "0" * 64, to_hex_address(addr)[2:].zfill(64)],
                    "data": hex(units)[2:],
                }
                if a.contract
                else None
            )
            return [{"id": self.sig, "log": [log] if log else []}]
        raise AssertionError(path)


ROUTES = [(c, a) for c, chain in CHAINS.items() for a in chain.assets]


@pytest.mark.parametrize("chain,asset", ROUTES, ids=[c + "-" + a.symbol for c, a in ROUTES])
def test_dual_provider_transfers_and_refund_signatures(keys, chain, asset):
    dest = keys.address(chain, 1)
    assert address(chain, dest) == dest
    units = 12 * 10**asset.decimals
    endpoints = [FixtureRPC(chain, asset, dest, units) for _ in range(2)]
    pair = [reader(chain, p) for p in endpoints]
    for r in pair:
        r.check()
        assert r.head() == 101
    events = agree(pair, lambda r: list(r.scan(101, 101, {dest})))
    assert len(events) == 1 and (events[0].address, events[0].symbol, events[0].amount) == (
        dest,
        asset.symbol,
        units,
    )
    endpoints[1].units += 1
    with pytest.raises(Unavailable, match="disagree"):
        agree(pair, lambda r: list(r.scan(101, 101, {dest})))
    if chain == "bitcoin":
        return  # The real-node test exercises Bitcoin signing and broadcasting.
    endpoints[0].error = True
    assert not list(pair[0].scan(101, 101, {dest}))
    job = dict(chain=chain, source_idx=0, destination=dest, units=units, symbol=asset.symbol)
    raw, txid = prepare_source(endpoints[0], keys, job)
    if CHAINS[chain].family == "evm":
        assert Account.recover_transaction(raw).lower() == keys.address(chain, 0)
        assert len(txid) == 66
        from eth_account._utils.legacy_transactions import Transaction as Legacy

        decoded = Legacy.from_bytes(bytes.fromhex(raw[2:]))
        assert (decoded.v - 35) // 2 == int(CHAINS[chain].identity)
        assert decoded.to.hex() == (asset.contract or dest)[2:]
        if asset.contract:
            assert decoded.data.hex() == "a9059cbb" + dest[2:].zfill(64) + f"{units:064x}"
        else:
            assert decoded.value == units
    elif chain == "solana":
        signed = Transaction.from_bytes(base64.b64decode(raw))
        signed.verify()
        assert str(signed.signatures[0]) == txid
        accounts = {str(p) for p in signed.message.account_keys}
        assert (ata(dest, asset.contract) if asset.contract else dest) in accounts
        assert units.to_bytes(8, "little") in signed.message.instructions[-1].data
    else:
        signed = json.loads(raw)
        assert calculate_txid_from_raw_data(signed["raw_data"]) == txid
        signer = Signature(bytes.fromhex(signed["signature"][0])).recover_public_key_from_msg_hash(
            bytes.fromhex(txid)
        )
        assert signer.to_base58check_address() == keys.address(chain, 0)
        value = signed["raw_data"]["contract"][0]["parameter"]["value"]
        assert value.get("amount", units) == units
        if asset.contract:
            assert value["data"] == "a9059cbb" + to_hex_address(dest)[2:].zfill(64) + f"{units:064x}"


def test_transaction_traces_require_a_complete_canonical_block(keys, monkeypatch):
    dest = keys.address("bsc", 1)
    endpoint = FixtureRPC("bsc", CHAINS["bsc"].assets[0], dest, 123)
    r = reader("bsc", endpoint)
    expected = list(r.scan(101, 101, {dest}))
    rpc = endpoint.rpc
    block = rpc("eth_getBlockByNumber", "0x65", False)
    frame = rpc("debug_traceBlockByHash", block["hash"], {})[0]["result"]
    block_error = -32601
    by_number = False

    def dispatch(method, *args):
        if method == "debug_traceBlockByHash":
            raise RPCError(method, block_error)
        if method == "debug_traceBlockByNumber":
            if by_number:
                return [{"txHash": endpoint.sig, "result": frame}]
            raise RPCError(method, -32601)
        return rpc(method, *args)

    def batch(calls):
        assert calls == [("debug_traceTransaction", [endpoint.sig, {"tracer": "callTracer"}])]
        return [frame]

    monkeypatch.setattr(endpoint, "rpc", dispatch)
    monkeypatch.setattr(endpoint, "batch", batch, raising=False)
    assert list(r.scan(101, 101, {dest})) == expected
    with pytest.raises(Unavailable, match="changed"):
        next(iter(r.block_traces(dict(block, hash="different"))))
    monkeypatch.setattr(endpoint, "batch", lambda calls: [])
    with pytest.raises(Unavailable, match="Incomplete"):
        list(r.scan(101, 101, {dest}))
    by_number = True
    assert list(r.scan(101, 101, {dest})) == expected
    with pytest.raises(Unavailable, match="changed"):
        r.block_traces(dict(block, hash="different"))
    block_error = -32000
    with pytest.raises(RPCError):
        list(r.scan(101, 101, {dest}))


def test_dedicated_trace_provider_must_match_chain_block_and_transactions(keys, monkeypatch):
    dest = keys.address("arbitrum", 1)
    asset = CHAINS["arbitrum"].assets[0]
    primary, trace, peer = [FixtureRPC("arbitrum", asset, dest, 50) for _ in range(3)]
    primary.trace_endpoint = trace
    pair = [reader("arbitrum", endpoint) for endpoint in (primary, peer)]
    normal_rpc, trace_rpc = primary.rpc, trace.rpc

    def read(method, *args):
        assert not method.startswith("debug_")
        return normal_rpc(method, *args)

    def trace_read(method, *args):
        assert method in ("eth_chainId", "eth_getBlockByNumber", "debug_traceBlockByHash")
        return trace_rpc(method, *args)

    monkeypatch.setattr(primary, "rpc", read)
    monkeypatch.setattr(trace, "rpc", trace_read)
    for r in pair:
        r.check()
    rows = agree(pair, lambda r: list(r.scan(101, 101, {dest})))
    assert len(rows) == 1 and rows[0].amount == 50
    trace.units += 1
    with pytest.raises(Unavailable, match="disagree"):
        agree(pair, lambda r: list(r.scan(101, 101, {dest})))
    trace.units -= 1

    trace.identity = "1"
    with pytest.raises(Unavailable, match="identity"):
        pair[0].check()
    trace.identity = primary.identity
    trace.hash = "other"
    with pytest.raises(Unavailable, match="changed"):
        list(pair[0].scan(101, 101, {dest}))
    trace.hash = primary.hash
    trace.sig = "34" * 32
    with pytest.raises(Unavailable):
        list(pair[0].scan(101, 101, {dest}))


def test_bitcoin_index_fallback_verifies_network_and_rechecks_unspent_outputs(monkeypatch):
    monkeypatch.setenv("SWAP_NETWORK", "main")
    monkeypatch.setenv("SWAP_BITCOIN_ESPLORA", "https://primary.example")
    monkeypatch.setenv("SWAP_BITCOIN_ESPLORA_FALLBACK", "https://backup.example")
    addr = "funding-address"
    txid = "12" * 32
    genesis = CHAINS["bitcoin"].identity
    primary_status = 503
    output = {"txid": txid, "vout": 0, "value": 99}
    calls = []

    def get(url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        if url.startswith("https://primary.example/"):
            response.status_code = primary_status
        elif url == "https://backup.example/block-height/0":
            response._content = genesis.encode()
        else:
            assert url == "https://backup.example/address/funding-address/utxo"
            response._content = json.dumps([output, output, dict(output, vout=1)]).encode()
        return response

    def rpc(method, tx, idx, mempool):
        assert (method, tx, mempool) == ("gettxout", txid, True)
        calls.append(idx)
        if idx == 0:
            return {
                "value": Decimal("0.000002"), "confirmations": 6, "coinbase": False,
                "scriptPubKey": {"address": addr},
            }

    ep = Endpoint("https://core.example")
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(ep, "rpc", rpc)
    assert btc_coins(ep, addr) == [(txid, 0, 200)] and calls == [0, 1]
    genesis = "wrong network"
    with pytest.raises(Unavailable, match="identity"):
        btc_coins(ep, addr)
    primary_status = 403
    with pytest.raises(requests.HTTPError):
        btc_coins(ep, addr)


def test_finalized_state_retries_at_the_same_canonical_height(monkeypatch):
    ep = Endpoint("https://example.invalid")
    changed = False
    error = -32602
    calls = []

    def rpc(method, *params):
        calls.append((method, *params))
        if method == "eth_getBalance":
            if params[-1] == "finalized":
                raise RPCError(method, error)
            assert params[-1] == "0x65"
            return "0x12"
        assert method == "eth_getBlockByNumber"
        return {"number": "0x65", "hash": "other" if changed and params[0] == "0x65" else "original"}

    monkeypatch.setattr(ep, "rpc", rpc)
    assert finalized_state(ep, "eth_getBalance", "address") == "0x12"
    changed = True
    with pytest.raises(Unavailable, match="changed"):
        finalized_state(ep, "eth_getBalance", "address")
    error = -16401
    calls.clear()
    with pytest.raises(RPCError):
        finalized_state(ep, "eth_getBalance", "address")
    assert calls == [("eth_getBalance", "address", "finalized")]


def test_restricted_rpc_and_log_ranges(monkeypatch):
    endpoint = Endpoint("https://example.invalid")
    denied = requests.Response()
    denied.status_code = 403
    denied._content = b'{"error":{"code":-32012,"message":"Method unavailable"}}'
    monkeypatch.setattr(endpoint.http, "post", lambda *args, **kwargs: denied)
    with pytest.raises(RPCError) as error:
        endpoint.rpc("debug_traceBlockByHash", "sample", {"tracer": "callTracer"})
    assert error.value.code == -32012
    denied.status_code = 413
    with pytest.raises(LogRangeError):
        endpoint.rpc("eth_getLogs", {})
    with pytest.raises(Unavailable, match="413"):
        endpoint.rpc("eth_getBlockByNumber", "finalized", False)

    covered = []

    def query(path, payload):
        params = payload["params"][0]
        start, end = (int(params[k], 16) for k in ("fromBlock", "toBlock"))
        assert params["topics"][2] == ["recipient"]
        if end - start + 1 > 100:
            return {"error": {"code": 35, "message": "ranges over 100 blocks are not supported"}}
        covered.extend(range(start, end + 1))
        return {"result": [end]}

    monkeypatch.setattr(endpoint, "post", query)
    r = reader("base", endpoint)
    assert list(r.token_logs(1, 256, ["recipient"])) == [64, 128, 192, 256]
    assert covered == list(range(1, 257))
    monkeypatch.setattr(endpoint, "post", lambda *_: {"error": {"code": 35, "message": "block range limit"}})
    with pytest.raises(LogRangeError):
        list(r.token_logs(1, 1, ["recipient"]))


@pytest.mark.parametrize("asset", CHAINS["solana"].assets, ids=lambda a: a.symbol)
def test_solana_v1_deposits(keys, monkeypatch, asset):
    dest = keys.address("solana", 1)
    endpoint = FixtureRPC("solana", asset, dest, 421)
    rpc = endpoint.rpc
    correct_signature = True

    def v1(method, *args):
        result = rpc(method, *args)
        if method in ("getBlock", "getTransaction"):
            assert args[-1]["maxSupportedTransactionVersion"] == 1
        if method == "getTransaction":
            result["version"] = 1
            if not correct_signature:
                result["transaction"]["signatures"] = ["different"]
        return result

    monkeypatch.setattr(endpoint, "rpc", v1)
    r = reader("solana", endpoint)
    events = list(r.scan(101, 101, {dest}))
    assert [(e.address, e.symbol, e.amount) for e in events] == [(dest, asset.symbol, 421)]
    correct_signature = False
    with pytest.raises(Unavailable):
        list(r.scan(101, 101, {dest}))


def test_price_and_input_boundaries(monkeypatch):
    monkeypatch.setattr("qbitswap.catalog._prices", {})
    monkeypatch.setattr("qbitswap.catalog._next_price_request", 0)
    btc = CHAINS["bitcoin"].assets[0]
    assert tuple(display(v) for v in proceeds(amount_units("0.001", 8), btc, 1)) == ("100", "99.9")
    assert cross_rate(btc, 1000) == (1, 1000)
    for bad in ("1e3", "-1", "0", "1.000000001", 1.2, "NaN"):
        with pytest.raises(Problem):
            amount_units(bad, 8)

    class Reply:
        def raise_for_status(self):
            pass

        def json(self, **kwargs):
            return {"ethereum": {"btc": Decimal("0.04"), "last_updated_at": 879}}

    monkeypatch.setattr("qbitswap.catalog.requests.get", lambda *a, **kw: Reply())
    with pytest.raises(Problem, match="fresh"):
        cross_rate(CHAINS["ethereum"].assets[0], 1000)
    assert cross_rate(CHAINS["ethereum"].assets[0], 999) == (Decimal("0.04"), 879)


def test_concurrent_quotes_share_prices_and_expire_during_an_outage(monkeypatch):
    monkeypatch.setattr("qbitswap.catalog._prices", {})
    monkeypatch.setattr("qbitswap.catalog._next_price_request", 0)
    calls = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self, **kwargs):
            return {
                "ethereum": {"btc": "0.04", "last_updated_at": 995},
                "solana": {"btc": "0.002", "last_updated_at": 1000},
                "tether": {"btc": "NaN", "last_updated_at": 1000},
                "usd-coin": {"btc": "0.00001", "last_updated_at": 1200},
            }

    def fetch(url, **kwargs):
        calls.append(set(kwargs["params"]["ids"].split(",")))
        if len(calls) > 1:
            raise requests.HTTPError("429")
        return Reply()

    monkeypatch.setattr("qbitswap.catalog.requests.get", fetch)
    eth, sol = CHAINS["ethereum"].assets[0], CHAINS["solana"].assets[0]
    with ThreadPoolExecutor(4) as pool:
        quotes = list(pool.map(lambda asset: cross_rate(asset, 1000), [eth, sol] * 3))
    assert quotes == [(Decimal("0.04"), 995), (Decimal("0.002"), 1000)] * 3
    assert calls == [{"binancecoin", "ethereum", "solana", "tether", "tron", "usd-coin"}]
    for token in CHAINS["ethereum"].assets[1:]:
        with pytest.raises(Problem, match="fresh"):
            cross_rate(token, 1000)
    monkeypatch.setattr("qbitswap.catalog._next_price_request", 0)
    assert cross_rate(eth, 1115) == (Decimal("0.04"), 995)
    with pytest.raises(Problem, match="fresh"):
        cross_rate(eth, 1116)
    assert cross_rate(sol, 1120) == (Decimal("0.002"), 1000)
    assert len(calls) == 2


@pytest.mark.parametrize("chain", ["ethereum", "solana", "tron"])
def test_wrong_token_is_not_credited(keys, chain, monkeypatch):
    asset = CHAINS[chain].assets[1]
    dest = keys.address(chain, 13)
    rpc = FixtureRPC(chain, asset, dest, 1000000)
    if chain == "tron":
        original = rpc.post

        def fake_contract(path, data):
            result = original(path, data)
            if path.endswith("gettransactioninfobyblocknum"):
                result[0]["log"][0]["address"] = to_hex_address(keys.address(chain, 55))[2:]
            return result

        monkeypatch.setattr(rpc, "post", fake_contract)
    else:
        original = rpc.rpc

        def fake_contract(method, *args):
            result = original(method, *args)
            if method == "eth_getLogs":
                result[0]["address"] = keys.address(chain, 55)
            if method == "getTransaction":
                result["meta"]["postTokenBalances"][0]["mint"] = keys.address(chain, 55)
            return result

        monkeypatch.setattr(rpc, "rpc", fake_contract)
    assert list(reader(chain, rpc).scan(101, 101, {dest})) == []
