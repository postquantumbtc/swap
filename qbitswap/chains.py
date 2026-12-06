"""Read canonical transfers from native chain APIs. Each reader has one provider."""

import time
from dataclasses import dataclass
from decimal import Decimal

from solders.pubkey import Pubkey
from tronpy.keys import to_base58check_address

from .catalog import QBIT, QBIT_GENESIS, Chain, catalog, network
from .rpc import Unavailable

TRANSFER = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SPL = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
ASSOCIATED = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")


def ata(owner, mint):
    seeds = [bytes(Pubkey.from_string(owner)), bytes(SPL), bytes(Pubkey.from_string(mint))]
    return str(Pubkey.find_program_address(seeds, ASSOCIATED)[0])


@dataclass(frozen=True)
class Point:
    height: int
    hash: str
    time: int


@dataclass(frozen=True, order=True)
class Transfer:
    reference: str
    address: str
    symbol: str
    amount: int
    height: int
    hash: str
    time: int


class Reader:
    step = 16

    def __init__(self, key, endpoint):
        self.key, self.endpoint = key, endpoint
        self.chain = (
            Chain("Qbitcoin", "bitcoin", QBIT_GENESIS[network()], (QBIT,))
            if key == "qbit"
            else catalog()[key]
        )
        self.native = self.chain.assets[0].symbol
        self.tokens = {a.contract: a.symbol for a in self.chain.assets if a.contract}
        self.assets_checked = 0

    def check(self):
        if self.identity() != self.chain.identity:
            raise Unavailable("Source network identity mismatch.")
        if time.monotonic() >= self.assets_checked:
            for asset in self.chain.assets:
                if asset.contract and self.decimals(asset.contract) != asset.decimals:
                    raise Unavailable("Token precision does not match the network registry.")
            self.assets_checked = time.monotonic() + 3600

    def event(self, point, ref, addr, symbol, units):
        return Transfer(ref, addr, symbol, units, point.height, point.hash, point.time)

    def expiry_watermark(self, point):
        return point.time


class Bitcoin(Reader):
    def expiry_watermark(self, point):
        # Future blocks must exceed median time past. Individual block timestamps can move backwards.
        return self.endpoint.rpc("getblockheader", point.hash)["mediantime"]

    def identity(self):
        return self.endpoint.rpc("getblockhash", 0)

    def head(self):
        return max(0, self.endpoint.rpc("getblockcount") - 5)

    def point(self, height):
        block = self.endpoint.rpc("getblockheader", self.endpoint.rpc("getblockhash", height))
        return Point(height, block["hash"], block["time"])

    def scan(self, start, end, targets):
        for height in range(start, end + 1):
            block = self.endpoint.rpc("getblock", self.endpoint.rpc("getblockhash", height), 2)
            point = Point(height, block["hash"], block["time"])
            for tx in block["tx"]:
                if "coinbase" in tx["vin"][0]:
                    continue
                for out in tx["vout"]:
                    addr = out["scriptPubKey"].get("address")
                    if addr in targets and out["value"] > 0:
                        yield self.event(
                            point,
                            f"{tx['txid']}:{out['n']}",
                            addr,
                            self.native,
                            int(Decimal(out["value"]) * 10**8),
                        )


class EVM(Reader):
    step = 256

    def decimals(self, contract):
        return int(self.endpoint.rpc("eth_call", {"to": contract, "data": "0x313ce567"}, "finalized"), 16)

    def identity(self):
        return str(int(self.endpoint.rpc("eth_chainId"), 16))

    def head(self):
        return int(self.endpoint.rpc("eth_getBlockByNumber", "finalized", False)["number"], 16)

    def point(self, height):
        block = self.endpoint.rpc("eth_getBlockByNumber", hex(height), False)
        return Point(int(block["number"], 16), block["hash"], int(block["timestamp"], 16))

    def calls(self, frame, path="0"):
        if frame.get("error"):
            return
        if frame["type"].upper() in ("CALL", "SELFDESTRUCT") and frame.get("to"):
            yield path, frame["to"].lower(), int(frame.get("value", "0x0"), 16)
        for index, child in enumerate(frame.get("calls", [])):
            yield from self.calls(child, f"{path}.{index}")

    def active_blocks(self, start, end, targets):
        if end - start < 4:
            return range(start, end + 1)

        # Only the signer spends from these EOAs. Equal balances and nonces
        # exclude value movements across the range, including our own sweeps.
        def states(height, addresses):
            calls = [
                (method, [addr, hex(height)])
                for addr in addresses
                for method in ("eth_getBalance", "eth_getTransactionCount")
            ]
            values = self.endpoint.batch(calls)
            return {addr: (values[2 * i], values[2 * i + 1]) for i, addr in enumerate(addresses)}

        def changed(left, right, before, after):
            active = [addr for addr in before if before[addr] != after[addr]]
            if not active:
                return []
            if left == right:
                return [left]
            mid = (left + right) // 2
            middle = states(mid, active)
            return changed(left, mid, {a: before[a] for a in active}, middle) + changed(
                mid + 1, right, middle, after
            )

        return changed(start, end, states(start - 1, targets), states(end, targets))

    def scan(self, start, end, targets):
        rpc = self.endpoint.rpc
        for height in self.active_blocks(start, end, targets):
            block = rpc("eth_getBlockByNumber", hex(height), False)
            point = Point(height, block["hash"], int(block["timestamp"], 16))
            if block["transactions"]:
                traces = rpc("debug_traceBlockByHash", point.hash, {"tracer": "callTracer"})
                if len(traces) != len(block["transactions"]):
                    raise Unavailable("Incomplete native transfer traces.")
                for txid, trace in zip(block["transactions"], traces):
                    if trace.get("error") or trace.get("txHash", txid) != txid:
                        raise Unavailable("Native transfer trace unavailable.")
                    for path, addr, amount in self.calls(trace["result"]):
                        if addr in targets and amount > 0:
                            yield self.event(point, f"{txid}:call:{path}", addr, self.native, amount)
        if not self.tokens:
            return
        topics_to = ["0x" + addr[2:].zfill(64) for addr in targets]
        points = {}
        for offset in range(0, len(topics_to), 64):
            logs = rpc(
                "eth_getLogs",
                {
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                    "address": list(self.tokens),
                    "topics": ["0x" + TRANSFER, None, topics_to[offset : offset + 64]],
                },
            )
            for log in logs:
                topics = log["topics"]
                if (
                    log.get("removed")
                    or len(topics) != 3
                    or topics[0] != "0x" + TRANSFER
                    or log["address"].lower() not in self.tokens
                ):
                    continue
                height = int(log["blockNumber"], 16)
                if height not in points:
                    points[height] = self.point(height)
                point = points[height]
                if not start <= height <= end or point.hash != log["blockHash"]:
                    raise Unavailable("Token log is outside the canonical block range.")
                addr, amount = "0x" + topics[2][-40:].lower(), int(log["data"], 16)
                if addr in targets and amount > 0:
                    ref = f"{log['transactionHash']}:log:{int(log['logIndex'], 16)}"
                    yield self.event(point, ref, addr, self.tokens[log["address"].lower()], amount)


class Solana(Reader):
    step = 10000

    def decimals(self, mint):
        account = self.endpoint.rpc(
            "getAccountInfo", mint, {"encoding": "jsonParsed", "commitment": "finalized"}
        )["value"]
        if not account or account["owner"] != str(SPL) or account["data"]["parsed"]["type"] != "mint":
            raise Unavailable("The configured SPL mint is unavailable.")
        return account["data"]["parsed"]["info"]["decimals"]

    def identity(self):
        return self.endpoint.rpc("getGenesisHash")

    def head(self):
        return self.endpoint.rpc("getSlot", {"commitment": "finalized"})

    def point(self, height):
        block = self.endpoint.rpc(
            "getBlock",
            height,
            {
                "commitment": "finalized",
                "transactionDetails": "none",
                "rewards": False,
                "maxSupportedTransactionVersion": 0,
            },
        )
        if not block or block.get("blockTime") is None:
            raise Unavailable("Finalized Solana block unavailable.")
        return Point(height, block["blockhash"], block["blockTime"])

    def scan(self, start, end, targets):
        rpc = self.endpoint.rpc
        accounts = {addr: addr for addr in targets}
        for addr in targets:
            accounts.update({ata(addr, mint): addr for mint in self.tokens})
        signatures = set()
        for account in accounts:
            options = {"commitment": "finalized", "limit": 100, "minContextSlot": end}
            while True:
                page = rpc("getSignaturesForAddress", account, options)
                signatures.update(
                    row["signature"] for row in page if not row["err"] and start <= row["slot"] <= end
                )
                if len(page) < options["limit"] or page[-1]["slot"] < start:
                    break
                if options.get("before") == page[-1]["signature"]:
                    raise Unavailable("Solana history pagination did not advance.")
                options["before"] = page[-1]["signature"]
        points = {}
        for sig in signatures:
            tx = rpc(
                "getTransaction",
                sig,
                {"commitment": "finalized", "encoding": "jsonParsed", "maxSupportedTransactionVersion": 0},
            )
            if not tx or not start <= tx["slot"] <= end:
                raise Unavailable("Finalized Solana transaction unavailable.")
            meta = tx["meta"]
            if meta["err"]:
                continue
            if tx["slot"] not in points:
                points[tx["slot"]] = self.point(tx["slot"])
            point = points[tx["slot"]]
            keys = [k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"]]
            for index, addr in enumerate(keys):
                amount = meta["postBalances"][index] - meta["preBalances"][index]
                if addr in targets and amount > 0:
                    yield self.event(point, f"{sig}:sol:{index}", addr, "SOL", amount)
            before = {
                (b["accountIndex"], b["mint"]): int(b["uiTokenAmount"]["amount"])
                for b in meta["preTokenBalances"]
            }
            for b in meta["postTokenBalances"]:
                i, mint, addr = b["accountIndex"], b["mint"], b.get("owner")
                if mint not in self.tokens or addr not in targets or keys[i] != ata(addr, mint):
                    continue
                amount = int(b["uiTokenAmount"]["amount"]) - before.get((i, mint), 0)
                if amount > 0:
                    yield self.event(point, f"{sig}:spl:{i}", addr, self.tokens[mint], amount)


def tron_address(raw):
    return to_base58check_address("41" + raw[-40:])


class Tron(Reader):
    def decimals(self, contract):
        response = self.endpoint.post(
            "/walletsolidity/triggerconstantcontract",
            {
                "owner_address": contract,
                "contract_address": contract,
                "function_selector": "decimals()",
                "visible": True,
            },
        )
        return int(response["constant_result"][0], 16)

    def block(self, height):
        return self.endpoint.post("/walletsolidity/getblockbynum", {"num": height})

    def identity(self):
        return self.block(0)["blockID"]

    def head(self):
        return self.endpoint.post("/walletsolidity/getnowblock", {})["block_header"]["raw_data"]["number"]

    def point(self, height):
        block = self.block(height)
        return Point(height, block["blockID"], block["block_header"]["raw_data"].get("timestamp", 0) // 1000)

    def scan(self, start, end, targets):
        for height in range(start, end + 1):
            block = self.block(height)
            point = Point(height, block["blockID"], block["block_header"]["raw_data"]["timestamp"] // 1000)
            txs = block.get("transactions", [])
            if not txs:
                continue
            receipts = self.endpoint.post("/walletsolidity/gettransactioninfobyblocknum", {"num": height})
            indexed = {r["id"]: r for r in receipts}
            for tx in txs:
                txid = tx["txID"]
                info = indexed[txid]
                if tx["ret"][0]["contractRet"] != "SUCCESS" or info.get("result") == "FAILED":
                    continue
                for i, contract in enumerate(tx["raw_data"]["contract"]):
                    value = contract["parameter"]["value"]
                    if contract["type"] == "TransferContract":
                        addr = tron_address(value["to_address"])
                        if addr in targets and value["amount"] > 0:
                            yield self.event(point, f"{txid}:trx:{i}", addr, "TRX", value["amount"])
                for i, call in enumerate(info.get("internal_transactions", [])):
                    if call.get("rejected") or not call.get("transferTo_address"):
                        continue
                    addr = tron_address(call["transferTo_address"])
                    for j, value in enumerate(call.get("callValueInfo", [])):
                        amount = value.get("callValue", 0)
                        if addr in targets and not value.get("tokenId") and amount > 0:
                            yield self.event(point, f"{txid}:internal:{i}:{j}", addr, "TRX", amount)
                for i, log in enumerate(info.get("log", [])):
                    topics = log.get("topics", [])
                    contract = tron_address(log["address"])
                    if len(topics) == 3 and topics[0].lower() == TRANSFER and contract in self.tokens:
                        addr, amount = tron_address(topics[2]), int(log["data"], 16)
                        if addr in targets and amount > 0:
                            yield self.event(point, f"{txid}:log:{i}", addr, self.tokens[contract], amount)


def reader(key, endpoint):
    if key == "qbit":
        return Bitcoin(key, endpoint)
    cls = {"bitcoin": Bitcoin, "evm": EVM, "solana": Solana, "tron": Tron}[catalog()[key].family]
    return cls(key, endpoint)
