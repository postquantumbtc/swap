"""Private source-chain signer. Index zero is the project's fee and refund account."""

import base64
import json
import os
from decimal import Decimal
from pathlib import Path

import requests
from embit import bip32, script, transaction
from eth_account import Account
from eth_utils import to_checksum_address
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction as SolTransaction
from tronpy.keys import PrivateKey, to_hex_address
from tronpy.proto import calculate_txid_from_raw_data

from .catalog import bitcoin_network, catalog, find_asset, network, timestamp
from .chains import (
    ASSOCIATED,
    SOLANA_MAX_TRANSACTION_VERSION,
    SPL,
    ata,
    finalized_state,
)
from .rpc import RPCError, Unavailable


class Keys:
    def __init__(self):
        self.seed = bytes.fromhex(Path(os.environ["SWAP_SEED_FILE"]).read_text().strip())
        if len(self.seed) != 64:
            raise ValueError("Supply a private 64-byte source signer seed.")
        self.root = bip32.HDKey.from_seed(self.seed)

    def key(self, chain, idx):
        if chain == "solana":
            return Keypair.from_seed_and_derivation_path(self.seed, f"m/44'/501'/{idx}'/0'")
        if chain == "bitcoin":
            path = f"m/84'/{0 if network() == 'main' else 1}'/0'/0/{idx}"
        elif chain == "tron":
            path = f"m/44'/195'/0'/0/{idx}"
        else:
            branch = ("ethereum", "bsc", "base", "arbitrum").index(chain)
            path = f"m/44'/60'/{branch}'/0/{idx}"
        return self.root.derive(path).key

    def address(self, chain, idx):
        key = self.key(chain, idx)
        if chain == "solana":
            return str(key.pubkey())
        if chain == "bitcoin":
            return script.p2wpkh(key.get_public_key()).address(bitcoin_network())
        if chain == "tron":
            return PrivateKey(key.secret).public_key.to_base58check_address()
        return Account.from_key(key.secret).address.lower()


def indexed_utxos(primary, addr):
    path = f"/address/{addr}/utxo"
    try:
        response = requests.get(primary.rstrip("/") + path, timeout=20)
        response.raise_for_status()
    except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
        fallback = os.getenv("SWAP_BITCOIN_ESPLORA_FALLBACK", "").rstrip("/")
        if not fallback:
            raise
        if isinstance(exc, requests.HTTPError) and 400 <= exc.response.status_code < 500 and exc.response.status_code != 429:
            raise
        genesis = requests.get(fallback + "/block-height/0", timeout=20)
        genesis.raise_for_status()
        if genesis.text.strip() != catalog()["bitcoin"].identity:
            raise Unavailable("Bitcoin address index network identity mismatch.")
        response = requests.get(fallback + path, timeout=20)
        response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise Unavailable("Incomplete Bitcoin address index response.")
    return rows


def btc_coins(ep, addr):
    endpoint = os.getenv("SWAP_BITCOIN_ESPLORA")
    if endpoint:
        candidates = indexed_utxos(endpoint, addr)
    else:
        candidates = ep.rpc("scantxoutset", "start", [f"addr({addr})"])["unspents"]
    coins = []
    for txid, vout in sorted({(item["txid"], item["vout"]) for item in candidates}):
        coin = ep.rpc("gettxout", txid, vout, True)
        if coin and coin["confirmations"] >= 6 and coin["scriptPubKey"].get("address") == addr:
            if not coin["coinbase"] or coin["confirmations"] >= 100:
                coins.append((txid, vout, int(Decimal(coin["value"]) * 10**8)))
    return coins


def bitcoin_payment(ep, keys, job):
    idx, amount = job["source_idx"], int(job["units"])
    primary = keys.address("bitcoin", idx)
    treasury = keys.address("bitcoin", 0)
    destination = script.address_to_scriptpubkey(job["destination"])
    change_script = script.address_to_scriptpubkey(treasury)
    rate = int(os.getenv("SWAP_BTC_FEE_SAT_VB", "3"))
    if rate < 1:
        raise Unavailable("Invalid Bitcoin fee rate.")
    candidates = [(c, idx) for c in btc_coins(ep, primary)]
    if idx:
        if sum(c[0][2] for c in candidates) < amount:
            raise Unavailable("Insufficient deposit balance to sweep.")
        candidates += [(c, 0) for c in btc_coins(ep, treasury)]
    chosen, total = [], 0
    for coin, owner in candidates:
        chosen.append((coin, owner))
        total += coin[2]
        fee = rate * (11 + 69 * len(chosen) + 18 + len(destination.data) + len(change_script.data))
        if total >= amount + fee:
            break
    else:
        raise Unavailable("Insufficient BTC including the project-paid fee.")
    change = total - amount - fee
    outputs = [transaction.TransactionOutput(amount, destination)]
    if change >= 546:
        outputs.append(transaction.TransactionOutput(change, change_script))
    elif change > 0:
        fee += change
    if fee > int(os.getenv("SWAP_BTC_MAX_FEE_SAT", "100000")):
        raise Unavailable("Bitcoin fee exceeds the configured limit.")
    tx = transaction.Transaction(
        vin=[transaction.TransactionInput(bytes.fromhex(c[0]), c[1]) for c, _ in chosen], vout=outputs
    )
    for i, (coin, owner) in enumerate(chosen):
        key = keys.key("bitcoin", owner)
        pub = key.get_public_key()
        digest = tx.sighash_segwit(i, script.p2pkh(pub), coin[2])
        tx.vin[i].witness = transaction.Witness([key.sign(digest).serialize() + b"\x01", pub.sec()])
    return tx.serialize().hex(), tx.txid().hex()


def evm_payment(ep, keys, job, asset):
    chain, units = job["chain"], int(job["units"])
    owner = to_checksum_address(keys.address(chain, job["source_idx"]))
    dest = to_checksum_address(job["destination"])
    tx = {
        "from": owner,
        "to": to_checksum_address(asset.contract) if asset.contract else dest,
        "value": hex(0 if asset.contract else units),
    }
    if asset.contract:
        tx["data"] = "0xa9059cbb" + dest[2:].lower().zfill(64) + f"{units:064x}"
    gas = int(ep.rpc("eth_estimateGas", tx), 16) * 12 // 10
    price = int(ep.rpc("eth_gasPrice"), 16)
    if price * gas > int(os.getenv(f"SWAP_{chain.upper()}_MAX_FEE_WEI", "10000000000000000")):
        raise Unavailable("EVM fee exceeds the configured limit.")
    tx.pop("from")
    tx.update(
        value=int(tx["value"], 16),
        chainId=int(catalog()[chain].identity),
        gas=gas,
        gasPrice=price,
        nonce=int(ep.rpc("eth_getTransactionCount", owner, "pending"), 16),
    )
    signed = Account.sign_transaction(tx, keys.key(chain, job["source_idx"]).secret)
    return "0x" + signed.raw_transaction.hex().removeprefix("0x"), "0x" + signed.hash.hex().removeprefix("0x")


def sol_payment(ep, keys, job, asset):
    payer, owner = keys.key("solana", 0), keys.key("solana", job["source_idx"])
    dest = Pubkey.from_string(job["destination"])
    units = int(job["units"])
    instructions = []
    if asset.contract:
        mint = Pubkey.from_string(asset.contract)
        source = Pubkey.from_string(ata(str(owner.pubkey()), asset.contract))
        target = Pubkey.from_string(ata(str(dest), asset.contract))
        instructions.append(
            Instruction(
                ASSOCIATED,
                bytes([1]),
                [
                    AccountMeta(payer.pubkey(), True, True),
                    AccountMeta(target, False, True),
                    AccountMeta(dest, False, False),
                    AccountMeta(mint, False, False),
                    AccountMeta(SYSTEM, False, False),
                    AccountMeta(SPL, False, False),
                ],
            )
        )
        instructions.append(
            Instruction(
                SPL,
                bytes([12]) + units.to_bytes(8, "little") + bytes([asset.decimals]),
                [
                    AccountMeta(source, False, True),
                    AccountMeta(mint, False, False),
                    AccountMeta(target, False, True),
                    AccountMeta(owner.pubkey(), True, False),
                ],
            )
        )
    else:
        instructions.append(
            transfer(TransferParams(from_pubkey=owner.pubkey(), to_pubkey=dest, lamports=units))
        )
    latest = ep.rpc("getLatestBlockhash", {"commitment": "finalized"})["value"]
    signers = [payer] if payer.pubkey() == owner.pubkey() else [payer, owner]
    signed = SolTransaction.new_signed_with_payer(
        instructions, payer.pubkey(), signers, Hash.from_string(latest["blockhash"])
    )
    return base64.b64encode(bytes(signed)).decode(), str(signed.signatures[0])


def tron_payment(ep, keys, job, asset):
    owner = keys.address("tron", job["source_idx"])
    dest, units = to_hex_address(job["destination"]), int(job["units"])
    block = ep.post("/walletsolidity/getnowblock", {})["blockID"]
    now = timestamp() * 1000
    params = {"owner_address": to_hex_address(owner)}
    if asset.contract:
        kind = "TriggerSmartContract"
        params.update(
            contract_address=to_hex_address(asset.contract),
            data="a9059cbb" + dest[2:].zfill(64) + f"{units:064x}",
        )
    else:
        kind = "TransferContract"
        params.update(to_address=dest, amount=units)
    raw = {
        "contract": [
            {"type": kind, "parameter": {"type_url": "type.googleapis.com/protocol." + kind, "value": params}}
        ],
        "timestamp": now,
        "expiration": now + 6 * 3600 * 1000,
        "ref_block_bytes": block[12:16],
        "ref_block_hash": block[16:32],
    }
    if asset.contract:
        raw["fee_limit"] = int(os.getenv("SWAP_TRON_FEE_LIMIT_SUN", "100000000"))
    txid = calculate_txid_from_raw_data(raw)
    signature = (
        PrivateKey(keys.key("tron", job["source_idx"]).secret).sign_msg_hash(bytes.fromhex(txid)).hex()
    )
    return json.dumps({"raw_data": raw, "signature": [signature], "txID": txid}, separators=(",", ":")), txid


def prepare_source(ep, keys, job):
    chain = job["chain"]
    if chain == "bitcoin":
        return bitcoin_payment(ep, keys, job)
    asset = find_asset(chain, job["symbol"])
    method = {"evm": evm_payment, "solana": sol_payment, "tron": tron_payment}[catalog()[chain].family]
    return method(ep, keys, job, asset)


def broadcast_source(ep, job):
    chain, raw = job["chain"], job["raw"]
    if chain == "bitcoin":
        result = ep.rpc("sendrawtransaction", raw)
    elif chain == "solana":
        result = ep.rpc("sendTransaction", raw, {"encoding": "base64", "preflightCommitment": "finalized"})
    elif chain == "tron":
        response = ep.post("/wallet/broadcasttransaction", json.loads(raw))
        if response.get("code") == "DUP_TRANSACTION_ERROR":
            return
        if not response.get("result"):
            raise Unavailable("TRON broadcast was not accepted.")
        result = response.get("txid", job["txid"])
    else:
        result = ep.rpc("eth_sendRawTransaction", raw)
    if result != job["txid"]:
        raise Unavailable("Broadcast transaction identity mismatch.")


def receipt_block(r, job):
    ep, txid, chain = r.endpoint, job["txid"], job["chain"]
    if chain == "bitcoin":
        try:
            tx = ep.rpc("getrawtransaction", txid, True)
        except RPCError as exc:
            if exc.code == -5:
                return None
            raise
        if tx.get("confirmations", 0) >= 6:
            return ep.rpc("getblockheader", tx["blockhash"])["height"]
        return None
    if chain == "solana":
        tx = ep.rpc("getSignatureStatuses", [txid], {"searchTransactionHistory": True})["value"][0]
        if tx and tx["confirmationStatus"] == "finalized":
            return "failed" if tx["err"] else tx["slot"]
        return None
    if chain == "tron":
        tx = ep.post("/walletsolidity/gettransactioninfobyid", {"value": txid})
        if tx.get("id") == txid:
            if tx.get("result") == "FAILED" or tx.get("receipt", {}).get("result", "SUCCESS") != "SUCCESS":
                return "failed"
            return tx["blockNumber"]
        return None
    tx = ep.rpc("eth_getTransactionReceipt", txid)
    if (
        tx
        and int(tx["blockNumber"], 16) <= r.head()
        and r.point(int(tx["blockNumber"], 16)).hash == tx["blockHash"]
    ):
        return int(tx["blockNumber"], 16) if int(tx["status"], 16) == 1 else "failed"
    return None


def source_receipt(r, job):
    height = receipt_block(r, job)
    if height is None or height == "failed":
        return height
    point = r.point(height)
    if job["kind"] in ("payout", "refund"):
        transfers = r.scan(height, height, {job["destination"]})
        if not any(
            e.reference.partition(":")[0] == job["txid"]
            and e.hash == point.hash
            and e.symbol == job["symbol"]
            and e.amount == job["units"]
            for e in transfers
        ):
            return "unverified"
    return point.hash


def expired_source(r, job):
    if job["chain"] == "solana":
        signed = SolTransaction.from_bytes(base64.b64decode(job["raw"]))
        blockhash = str(signed.message.recent_blockhash)
        # The signing blockhash came from a finalized block. Require archival
        # absence as well as expiration on two providers before replacing it.
        valid = r.endpoint.rpc("isBlockhashValid", blockhash, {"commitment": "finalized"})["value"]
        return (
            not valid
            and r.endpoint.rpc(
                "getTransaction",
                job["txid"],
                {"commitment": "finalized", "maxSupportedTransactionVersion": SOLANA_MAX_TRANSACTION_VERSION},
            )
            is None
        )
    if job["chain"] == "tron":
        expiration = json.loads(job["raw"])["raw_data"]["expiration"]
        return r.point(r.head()).time * 1000 > expiration and not r.endpoint.post(
            "/walletsolidity/gettransactionbyid", {"value": job["txid"]}
        )
    return False


def balance(ep, chain, addr, asset):
    if chain == "bitcoin":
        return sum(c[2] for c in btc_coins(ep, addr))
    if chain == "solana":
        if not asset.contract:
            return ep.rpc("getBalance", addr, {"commitment": "finalized"})["value"]
        info = ep.rpc(
            "getAccountInfo", ata(addr, asset.contract), {"encoding": "jsonParsed", "commitment": "finalized"}
        )["value"]
        return int(info["data"]["parsed"]["info"]["tokenAmount"]["amount"]) if info else 0
    if chain == "tron":
        if not asset.contract:
            return ep.post("/walletsolidity/getaccount", {"address": addr, "visible": True}).get("balance", 0)
        reply = ep.post(
            "/walletsolidity/triggerconstantcontract",
            {
                "owner_address": addr,
                "contract_address": asset.contract,
                "function_selector": "balanceOf(address)",
                "parameter": to_hex_address(addr)[2:].zfill(64),
                "visible": True,
            },
        )
        return int(reply["constant_result"][0], 16)
    if asset.contract:
        return int(
            finalized_state(ep, "eth_call", {"to": asset.contract, "data": "0x70a08231" + addr[2:].zfill(64)}),
            16,
        )
    return int(finalized_state(ep, "eth_getBalance", addr), 16)
